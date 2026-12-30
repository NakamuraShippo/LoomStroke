"""
Plugin loader for trusted Python packages and explicitly configured developer hosts.
"""

from __future__ import annotations

import ast
import builtins as py_builtins
import importlib.util
import keyword
import logging
import os
import re
import shutil
import sys
import tempfile
import uuid
import zipfile
from contextlib import suppress
from pathlib import Path
from types import ModuleType
from typing import Any

from ...platform.user_dirs import plugin_data_root
from .base import PluginBase
from .package_files import copy_package
from .validator import (
    CompatibilityChecker,
    PluginManifest,
    PluginValidator,
    ValidationResult,
)

logger = logging.getLogger(__name__)
_ZIP_COPY_CHUNK_BYTES = 64 * 1024
_MANAGED_PACKAGE_DIRECTORY = re.compile(
    r"\..+\.(?:backup|install_staging|rollback_staging|remove_staging)\.[0-9a-f]{32}"
)


class PluginLoadError(Exception):
    """Plugin loading error."""

    pass


class PluginLoader:
    """Validate packages before running trusted code inside the host process."""

    def __init__(
        self,
        host_version: str = "1.0.0",
        plugins_dir: Path | None = None,
        trusted_keys: list[str] | None = None,
        *,
        require_signature: bool = False,
    ):
        """
        Initialize plugin loader.

        Args:
            host_version: Current host/engine version
            plugins_dir: Directory containing plugins
            trusted_keys: List of trusted signing keys
            require_signature: Reject unsigned directories in addition to unsigned ZIPs
        """
        self.host_version = host_version
        self.plugins_dir = plugins_dir or plugin_data_root()
        self.plugins_dir.mkdir(parents=True, exist_ok=True)
        self.validator = PluginValidator(host_version, trusted_keys)
        self.compatibility_checker = CompatibilityChecker()
        self.loaded_plugins: dict[str, PluginBase] = {}
        self.plugin_manifests: dict[str, PluginManifest] = {}
        self._require_signature = require_signature
        self._package_sources: dict[str, Path] = {}
        self._runtime_roots: dict[str, Path] = {}
        self._always_blocked_imports = frozenset(
            {
                "ctypes",
                "subprocess",
                "marshal",
                "pickle",
                "ssl",
                "signal",
                "threading",
                "multiprocessing",
            }
        )
        self._network_only_imports = frozenset(
            {
                "socket",
                "http",
                "urllib",
                "requests",
                "aiohttp",
                "websockets",
                "httpx",
                "urllib3",
            }
        )
        self._filesystem_only_imports = frozenset(
            {
                "os",
                "pathlib",
                "tempfile",
                "shutil",
                "glob",
            }
        )
        self._zip_max_members = 4096
        self._zip_max_uncompressed_bytes = 128 * 1024 * 1024
        self._zip_max_member_bytes = 64 * 1024 * 1024
        self._zip_max_compression_ratio = 300

    def list_plugin_backups(self, plugin_id: str) -> list[Path]:
        """
        Return candidate backup directories for a plugin id.

        Args:
            plugin_id: Plugin ID

        Returns:
            Backup directories ordered by newest-first
        """
        if not plugin_id:
            return []
        backup_prefix = f".{plugin_id}.backup."
        if not self.plugins_dir.exists():
            return []

        backups = [
            entry
            for entry in self.plugins_dir.iterdir()
            if entry.is_dir()
            and entry.name.startswith(backup_prefix)
            and _MANAGED_PACKAGE_DIRECTORY.fullmatch(entry.name)
        ]
        backups.sort(key=lambda entry: entry.stat().st_mtime, reverse=True)
        return backups

    def latest_plugin_backup(self, plugin_id: str) -> Path | None:
        """
        Return the latest backup path for a plugin, if present.
        """
        backups = self.list_plugin_backups(plugin_id)
        return backups[0] if backups else None

    def clear_plugin_backups(
        self,
        plugin_id: str,
        *,
        keep: Path | None = None,
    ) -> None:
        """
        Remove stale backup directories for the plugin.

        Args:
            plugin_id: Plugin ID
            keep: Optional backup path to keep
        """
        for backup in self.list_plugin_backups(plugin_id):
            if keep is not None and backup == keep:
                continue
            with suppress(Exception):
                shutil.rmtree(backup, ignore_errors=True)

    def discover_plugins(self) -> list[tuple[Path, PluginManifest]]:
        """
        Discover all plugins in the plugins directory.

        Returns:
            List of (plugin_path, manifest) tuples
        """
        discovered = []

        if not self.plugins_dir.exists():
            logger.warning(f"Plugins directory does not exist: {self.plugins_dir}")
            return discovered

        # Look for plugin directories
        for item in self.plugins_dir.iterdir():
            if not _MANAGED_PACKAGE_DIRECTORY.fullmatch(item.name) and item.is_dir():
                manifest_path = item / "plugin.toml"
                if manifest_path.exists():
                    try:
                        manifest = PluginManifest.from_toml(manifest_path)
                        discovered.append((item, manifest))
                        logger.info(f"Discovered plugin: {manifest.id} v{manifest.version}")
                    except Exception as e:
                        logger.error(f"Failed to load manifest from {item}: {e}")

        return discovered

    def load_from_source(
        self,
        source: Path | str,
        *,
        expected_manifest: PluginManifest | None = None,
        refuse_replacement: bool = False,
    ) -> tuple[Path, PluginManifest]:
        """
        Prepare a plugin package from a file-system source.

        Supports directory plugins with ``plugin.toml`` and zip archives.

        Returns:
            Tuple of (installed_plugin_path, manifest)
        """
        source_path = Path(source).expanduser()

        if source_path.is_dir():
            if not (source_path / "plugin.toml").exists():
                raise PluginLoadError(f"Missing plugin.toml in directory: {source_path}")
            manifest = PluginManifest.from_toml(source_path / "plugin.toml")
            self._check_expected_manifest(manifest, expected_manifest)
            return source_path, manifest

        if source_path.is_file():
            if source_path.suffix.lower() != ".zip":
                raise PluginLoadError(f"Unsupported plugin source type: {source_path}")
            installed, manifest, _ = self.install_from_source(
                source_path,
                expected_manifest=expected_manifest,
                refuse_replacement=refuse_replacement,
            )
            return installed, manifest

        raise PluginLoadError(f"Plugin source not found: {source_path}")

    def inspect_source(
        self, source: Path | str
    ) -> tuple[PluginManifest, ValidationResult, str | None]:
        """
        Inspect a plugin source and return manifest with validation result.

        This validates plugin metadata before importing or installing.

        Args:
            source: Plugin source path

        Returns:
            Tuple of (manifest, validation_result, message)
        """
        source_path = Path(source).expanduser()

        if source_path.is_dir():
            manifest_path = source_path / "plugin.toml"
            if not manifest_path.exists():
                raise PluginLoadError(f"Missing plugin.toml in directory: {source_path}")
            manifest = PluginManifest.from_toml(manifest_path)
            result, msg = self.validate_plugin(source_path)
            return manifest, result, msg

        if source_path.is_file():
            if source_path.suffix.lower() != ".zip":
                raise PluginLoadError(f"Unsupported plugin source type: {source_path}")
            staging_root = Path(
                tempfile.mkdtemp(prefix="loomstroke_plugin_inspect_", dir=str(self.plugins_dir))
            )
            try:
                extracted_root = self._extract_zip(source_path, staging_root)
                manifest_path = self._find_plugin_manifest(extracted_root)
                manifest = PluginManifest.from_toml(manifest_path)
                result, msg = self.validate_plugin(manifest_path.parent, require_signature=True)
                return manifest, result, msg
            finally:
                shutil.rmtree(staging_root, ignore_errors=True)

        raise PluginLoadError(f"Plugin source not found: {source_path}")

    def install_from_source(
        self,
        source: Path | str,
        *,
        keep_backup: bool = False,
        expected_manifest: PluginManifest | None = None,
        refuse_replacement: bool = False,
    ) -> tuple[Path, PluginManifest, Path | None]:
        source_path = Path(source).expanduser()
        if source_path.is_dir():
            manifest_path = source_path / "plugin.toml"
            if not manifest_path.exists():
                raise PluginLoadError(f"Missing plugin.toml in directory: {source_path}")
            manifest = PluginManifest.from_toml(manifest_path)
            self._check_expected_manifest(manifest, expected_manifest)
            result, msg = self.validate_plugin(source_path)
            if result != ValidationResult.VALID:
                raise PluginLoadError(f"Plugin validation failed: {msg}")
            if self._require_signature and keep_backup:
                with tempfile.TemporaryDirectory(
                    prefix=".loomstroke-plugin-install-", dir=self.plugins_dir.parent
                ) as directory:
                    staging = Path(directory)
                    if staging.is_relative_to(source_path.resolve()):
                        raise PluginLoadError("The plugin folder cannot contain its staging copy")
                    copy_package(source_path, staging)
                    self._check_expected_manifest(
                        PluginManifest.from_toml(staging / "plugin.toml"), manifest
                    )
                    result, msg = self.validate_plugin(staging)
                    if result != ValidationResult.VALID:
                        raise PluginLoadError(f"Plugin staging copy failed validation: {msg}")
                    installed_path, backup_path = self._install_plugin_path(
                        staging,
                        manifest.id,
                        keep_backup=True,
                        refuse_replacement=refuse_replacement,
                    )
                    return installed_path, manifest, backup_path
            return source_path, manifest, None

        if source_path.is_file():
            if source_path.suffix.lower() != ".zip":
                raise PluginLoadError(f"Unsupported plugin source type: {source_path}")
            staging_root = Path(
                tempfile.mkdtemp(prefix="loomstroke_plugin_zip_staging_", dir=str(self.plugins_dir))
            )
            try:
                extracted_root = self._extract_zip(source_path, staging_root)
                manifest_path = self._find_plugin_manifest(extracted_root)
                manifest = PluginManifest.from_toml(manifest_path)
                plugin_path = manifest_path.parent
                self._check_expected_manifest(manifest, expected_manifest)
                result, msg = self.validate_plugin(plugin_path, require_signature=True)
                if result != ValidationResult.VALID:
                    raise PluginLoadError(f"Plugin validation failed: {msg}")
                installed_path, backup_path = self._install_plugin_path(
                    plugin_path,
                    manifest.id,
                    keep_backup=keep_backup,
                    refuse_replacement=refuse_replacement,
                )
                return installed_path, manifest, backup_path
            finally:
                shutil.rmtree(staging_root, ignore_errors=True)

        raise PluginLoadError(f"Plugin source not found: {source_path}")

    @staticmethod
    def _check_expected_manifest(manifest: PluginManifest, expected: PluginManifest | None) -> None:
        # The signature also commits to the approved package's file bytes.
        if expected is not None and expected != manifest:
            raise PluginLoadError("Plugin package changed after approval. Select it again.")

    def _extract_zip(self, zip_path: Path, extract_root: Path) -> Path:
        from ...io.bounded_zip import BoundedZipExtractor, validate_zip_entry  # noqa: PLC0415

        if not zipfile.is_zipfile(zip_path):
            raise PluginLoadError(f"Invalid zip file: {zip_path}")

        try:
            with BoundedZipExtractor(
                zip_path,
                max_read_bytes=self._zip_max_uncompressed_bytes,
                max_member_bytes=self._zip_max_member_bytes,
            ) as zf:
                entries = zf.infolist()
                if len(entries) > self._zip_max_members:
                    raise PluginLoadError(
                        f"Zip has too many entries: {len(entries)} (max {self._zip_max_members})"
                    )

                total_size = 0
                seen_members: set[str] = set()
                members: list[tuple[zipfile.ZipInfo, str]] = []
                for info in entries:
                    member = info.filename
                    normalized_member = member.replace("\\", "/")
                    if not normalized_member.strip():
                        raise PluginLoadError(f"Zip contains unsafe path: {member}")
                    if (
                        os.path.splitdrive(member)[0]
                        or os.path.isabs(member)
                        or normalized_member.startswith(("/", "\\"))
                    ):
                        raise PluginLoadError(f"Zip contains unsafe path: {member}")

                    normalized_parts = [part for part in normalized_member.split("/") if part]
                    if ".." in normalized_parts:
                        raise PluginLoadError(f"Zip contains unsafe path: {member}")
                    safe_member = "/".join(normalized_parts)
                    # Windows and macOS file systems are case-insensitive: two
                    # names differing only by case would overwrite each other.
                    member_key = safe_member.casefold()
                    if member_key in seen_members:
                        raise PluginLoadError(f"Zip contains duplicate entry: {member}")
                    seen_members.add(member_key)

                    if info.file_size > self._zip_max_member_bytes:
                        raise PluginLoadError(
                            f"Zip entry too large: {member} ({info.file_size} bytes)"
                        )
                    if info.compress_size > 0:
                        ratio = info.file_size / max(info.compress_size, 1)
                        if ratio > self._zip_max_compression_ratio and info.file_size > 1024 * 1024:
                            raise PluginLoadError(
                                f"Zip entry compression ratio too high: {member} ({ratio:.1f}x)"
                            )
                    total_size += info.file_size
                    if total_size > self._zip_max_uncompressed_bytes:
                        raise PluginLoadError(
                            f"Zip uncompressed size too large: {total_size} bytes "
                            f"(max {self._zip_max_uncompressed_bytes})"
                        )

                    validate_zip_entry(info)
                    members.append((info, safe_member))

                for info, safe_member in members:
                    self._extract_zip_member(zf, info, extract_root / safe_member)
        except Exception as e:
            raise PluginLoadError(f"Failed to extract zip: {e}") from e

        return extract_root

    def _extract_zip_member(self, zf: zipfile.ZipFile, info: zipfile.ZipInfo, target: Path) -> None:
        """Stream one member, counting the bytes actually decompressed.

        The declared sizes in the zip headers can be forged, so the limit is
        enforced on the real payload instead of trusting ``extractall``.
        """
        if info.is_dir():
            target.mkdir(parents=True, exist_ok=True)
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        written = 0
        try:
            with zf.open(info) as source, target.open("wb") as sink:
                while chunk := source.read(_ZIP_COPY_CHUNK_BYTES):
                    written += len(chunk)
                    if written > self._zip_max_member_bytes:
                        raise PluginLoadError(
                            f"Zip entry too large: {info.filename} "
                            f"(max {self._zip_max_member_bytes} bytes)"
                        )
                    sink.write(chunk)
        except ValueError as exc:
            # Raised by the bounded reader when the payload exceeds the
            # declared size or the archive-wide read budget.
            raise PluginLoadError(
                f"Zip entry too large or malformed: {info.filename} ({exc})"
            ) from exc

    def _find_plugin_manifest(self, root: Path) -> Path:
        direct = root / "plugin.toml"
        if direct.exists():
            return direct

        candidates = list(root.rglob("plugin.toml"))
        if not candidates:
            raise PluginLoadError(f"plugin.toml not found under {root}")
        candidates.sort(key=lambda candidate: len(candidate.relative_to(root).parts))
        return candidates[0]

    def _install_plugin_path(
        self,
        source_root: Path,
        plugin_id: str,
        *,
        keep_backup: bool = False,
        refuse_replacement: bool = False,
    ) -> tuple[Path, Path | None]:
        target = self.plugins_dir / plugin_id
        source_root = source_root.resolve()
        staging = target.parent / f".{plugin_id}.install_staging.{uuid.uuid4().hex}"
        backup = target.parent / f".{plugin_id}.backup.{uuid.uuid4().hex}"
        preserved_backup: Path | None = None

        if refuse_replacement and (target.exists() or target.is_symlink()):
            raise PluginLoadError(f"Plugin '{plugin_id}' is installed; use Update to replace it")

        try:
            # ZIP extraction and both destinations are on the same volume.
            # A failed rename must not fall back to copying and deleting the old tree.
            source_root.rename(staging)
            if target.exists():
                target.rename(backup)
                preserved_backup = backup
            staging.rename(target)
        except OSError as exc:
            if preserved_backup is not None:
                try:
                    preserved_backup.rename(target)
                except OSError as restore_error:
                    raise PluginLoadError(
                        f"Plugin installation failed: {plugin_id}. "
                        f"Could not restore installed package from {preserved_backup.name}"
                    ) from restore_error
            raise PluginLoadError(f"Plugin installation failed: {plugin_id}") from exc
        finally:
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)

        if preserved_backup is not None and not keep_backup:
            shutil.rmtree(preserved_backup, ignore_errors=True)
            preserved_backup = None
        return target, preserved_backup

    def validate_plugin(
        self,
        plugin_path: Path,
        check_signature: bool = True,
        require_signature: bool = False,
    ) -> tuple[ValidationResult, str | None]:
        """
        Validate a plugin.

        Args:
            plugin_path: Path to plugin directory
            check_signature: Whether to verify signature
            require_signature: Whether an absent signature is invalid

        Returns:
            Tuple of (result, error_message)
        """
        try:
            return self.validator.validate_plugin(
                plugin_path,
                check_signature=check_signature,
                require_signature=require_signature or self._require_signature,
            )
        except (OSError, TypeError, ValueError, AttributeError) as exc:
            return ValidationResult.INVALID_MANIFEST, str(exc)

    def load_plugin(
        self,
        plugin_path: Path,
        manifest: PluginManifest,
        granted_permissions: dict[str, bool | list[str]] | None = None,
    ) -> PluginBase:
        """
        Load a validated plugin.

        Args:
            plugin_path: Path to plugin directory
            manifest: Plugin manifest
            granted_permissions: User-granted permissions

        Returns:
            Loaded plugin instance

        Raises:
            PluginLoadError: Failed to load plugin
        """
        # Check if already loaded
        if manifest.id in self.loaded_plugins:
            logger.info(f"Plugin {manifest.id} already loaded")
            return self.loaded_plugins[manifest.id]

        result, error = self.validate_plugin(plugin_path)
        if result != ValidationResult.VALID:
            raise PluginLoadError(f"Plugin validation failed: {error}")

        self._check_expected_manifest(
            PluginManifest.from_toml(plugin_path / "plugin.toml"), manifest
        )

        # Check permissions
        result, error = self.validator.check_permissions(manifest, granted_permissions or {})
        if result != ValidationResult.VALID:
            raise PluginLoadError(f"Permission check failed: {error}")

        # Check compatibility with existing plugins
        warnings = self.compatibility_checker.check_plugin_compatibility(
            manifest, list(self.plugin_manifests.values())
        )
        if warnings:
            logger.warning(f"Compatibility warnings for {manifest.id}: {warnings}")

        runtime_root = None
        try:
            load_path = plugin_path
            if manifest.signature:
                resolved_source = plugin_path.resolve()
                runtime_parent = self.plugins_dir.parent.resolve()
                if runtime_parent.is_relative_to(resolved_source):
                    raise PluginLoadError("The plugin folder cannot contain its runtime copy")
                runtime_root = Path(
                    tempfile.mkdtemp(prefix=".loomstroke-plugin-runtime-", dir=runtime_parent)
                )
                copy_package(plugin_path, runtime_root)
                self._check_expected_manifest(
                    PluginManifest.from_toml(runtime_root / "plugin.toml"), manifest
                )
                result, error = self.validate_plugin(runtime_root, require_signature=True)
                if result != ValidationResult.VALID:
                    raise PluginLoadError(f"Plugin runtime copy failed validation: {error}")
                load_path = runtime_root
                self._runtime_roots[manifest.id] = runtime_root
            plugin_instance = self._load_plugin_module(load_path, manifest)

            # Store plugin
            self.loaded_plugins[manifest.id] = plugin_instance
            self.plugin_manifests[manifest.id] = manifest
            self._package_sources[manifest.id] = plugin_path.resolve()

            logger.info(f"Successfully loaded plugin: {manifest.id} v{manifest.version}")
            return plugin_instance

        except Exception as e:
            self._forget_plugin_load(manifest.id)
            if runtime_root is not None and runtime_root.is_dir():
                shutil.rmtree(runtime_root, ignore_errors=True)
            raise PluginLoadError(f"Failed to load plugin {manifest.id}: {e}") from e

    def _load_plugin_module(self, plugin_path: Path, manifest: PluginManifest) -> PluginBase:
        """
        Load plugin module and create instance.

        Args:
            plugin_path: Path to plugin directory
            manifest: Plugin manifest

        Returns:
            Plugin instance

        Raises:
            PluginLoadError: Failed to load module
        """
        module_path = self._resolve_manifest_module_file(plugin_path, manifest.module)
        module_name = self._normalize_module_name(manifest.module)

        self._validate_plugin_source_tree(plugin_path, manifest)

        # Add plugin path to sys.path temporarily
        sys.path.insert(0, str(plugin_path))

        try:
            # Import the module
            spec = importlib.util.spec_from_file_location(
                f"plugins.{manifest.id}.{module_name}", module_path
            )

            if not spec or not spec.loader:
                raise PluginLoadError(f"Failed to load module spec: {manifest.module}")

            module = importlib.util.module_from_spec(spec)
            module.__dict__["__builtins__"] = self._plugin_builtins(manifest)

            # Add to sys.modules to handle imports within the plugin
            sys.modules[spec.name] = module

            # Execute the module
            spec.loader.exec_module(module)

            # Get the factory function
            factory = getattr(module, manifest.factory, None)
            if not factory:
                raise PluginLoadError(f"Factory function not found: {manifest.factory}")

            # Create plugin instance
            plugin_instance = factory()

            # Validate instance
            if not isinstance(plugin_instance, PluginBase):
                # For compatibility with different plugin types
                # wrap in adapter if needed
                plugin_instance = self._wrap_plugin(plugin_instance, manifest)

            return plugin_instance

        finally:
            # Remove plugin path from sys.path
            if str(plugin_path) in sys.path:
                sys.path.remove(str(plugin_path))

    @staticmethod
    def _normalize_module_name(module_name: str | None) -> str:
        """
        Normalize manifest.module into dotted module path.
        """
        if not module_name:
            raise PluginLoadError("Module name missing in plugin manifest")
        normalized = module_name.strip().replace("\\", ".").replace("/", ".")
        if not normalized:
            raise PluginLoadError("Invalid empty module name in plugin manifest")
        if normalized.startswith(".") or normalized.endswith("."):
            raise PluginLoadError(f"Invalid module name format: {module_name}")
        return normalized

    def _resolve_manifest_module_file(self, plugin_path: Path, module_name: str | None) -> Path:
        """
        Resolve plugin module source path without allowing path traversal.
        """
        normalized_module = self._normalize_module_name(module_name)
        parts = normalized_module.split(".")

        if any(
            part == ".." or not part.isidentifier() or keyword.iskeyword(part) for part in parts
        ):
            raise PluginLoadError(f"Invalid module path: {module_name}")

        for idx in range(1, len(parts) + 1):
            segment_path = plugin_path.joinpath(*parts[:idx])
            if segment_path.exists() and segment_path.is_symlink():
                raise PluginLoadError(
                    f"Invalid module path contains symlink segment: {segment_path}"
                )

        candidate = plugin_path.joinpath(*parts)
        module_path = candidate.with_suffix(".py")
        if module_path.exists():
            if module_path.is_symlink():
                raise PluginLoadError(f"Module path is symlink: {module_path}")
            return module_path

        init_path = candidate / "__init__.py"
        if init_path.exists():
            if init_path.is_symlink():
                raise PluginLoadError(f"Module path is symlink: {init_path}")
            return init_path

        raise PluginLoadError(f"Module not found: {module_name}")

    def _get_blocked_imports(self, manifest: PluginManifest) -> set[str]:
        """
        Return the root module names blocked for the plugin.
        """
        blocked_imports = set(self._always_blocked_imports)
        if not manifest.network:
            blocked_imports.update(self._network_only_imports)
        if not manifest.file_system:
            blocked_imports.update(self._filesystem_only_imports)
        return blocked_imports

    def _plugin_builtins(self, manifest: PluginManifest) -> dict[str, Any]:
        """
        Apply local import and source checks as permission guidance.
        """
        blocked_imports = self._get_blocked_imports(manifest)

        original_import = py_builtins.__import__
        safe_builtins: dict[str, Any] = dict(
            (name, getattr(py_builtins, name))
            for name in dir(py_builtins)
            if name in py_builtins.__dict__ and not name.startswith("__")
        )
        for name in ("getattr", "delattr", "vars", "exec", "eval", "compile"):
            safe_builtins.pop(name, None)
        if not manifest.file_system:
            for name in ("open", "input"):
                safe_builtins.pop(name, None)

        def guarded_import(
            name: str, globals: Any = None, locals: Any = None, fromlist: Any = (), level: int = 0
        ):
            root = name.split(".", 1)[0]
            if root in blocked_imports:
                raise PluginLoadError(f"Import blocked by plugin source policy: {name}")
            return original_import(name, globals, locals, fromlist, level)

        safe_builtins["__import__"] = guarded_import
        safe_builtins["__build_class__"] = py_builtins.__build_class__
        return safe_builtins

    def _validate_plugin_source(self, source_file: Path, manifest: PluginManifest) -> None:
        """
        Perform lightweight static validation before executing plugin source.
        """
        source = source_file.read_text(encoding="utf-8", errors="replace")
        try:
            tree = ast.parse(source, filename=str(source_file))
        except SyntaxError as exc:
            raise PluginLoadError(f"Syntax error in plugin source: {exc}") from exc

        blocked_imports = self._get_blocked_imports(manifest)

        blocked_calls = {"exec", "eval", "compile", "__import__"}
        # Dynamic attribute access helpers that can bypass sandbox
        blocked_calls.update({"getattr", "delattr", "vars"})
        if not manifest.file_system:
            blocked_calls.add("open")

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".", 1)[0]
                    if root in blocked_imports:
                        raise PluginLoadError(
                            f"Plugin import blocked by manifest/policy: {alias.name}"
                        )
            elif isinstance(node, ast.ImportFrom):
                name = node.module or ""
                if node.level == 0 and name:
                    root = name.split(".", 1)[0]
                    if root in blocked_imports:
                        raise PluginLoadError(f"Plugin import blocked by manifest/policy: {name}")
                elif node.level > 0 and name:
                    # Check relative imports for blocked module names
                    root = name.split(".", 1)[0]
                    if root in blocked_imports:
                        raise PluginLoadError(
                            f"Plugin relative import blocked by manifest/policy: {name}"
                        )
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                if node.func.id in blocked_calls:
                    raise PluginLoadError(
                        f"Plugin source uses prohibited built-in call: {node.func.id}"
                    )
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "importlib"
                and node.func.attr == "import_module"
            ):
                raise PluginLoadError(
                    "Plugin source uses prohibited dynamic importlib import_module"
                )

        if os.environ.get("LOOMSTROKE_PLUGIN_SOURCE_AUDIT") == "1":
            logger.info("Plugin source validated by policy: %s", source_file)

    def _validate_plugin_source_tree(self, plugin_path: Path, manifest: PluginManifest) -> None:
        """
        Validate Python sources against the manifest's source policy.
        """
        for source_file in sorted(plugin_path.rglob("*.py")):
            parts = source_file.relative_to(plugin_path).parts
            if "__pycache__" in parts:
                continue
            self._validate_plugin_source(source_file, manifest)

    def _wrap_plugin(self, plugin: Any, manifest: PluginManifest) -> PluginBase:
        """
        Wrap a non-standard plugin in an adapter.

        Args:
            plugin: Plugin instance
            manifest: Plugin manifest

        Returns:
            Wrapped plugin
        """
        # Create adapter based on plugin type
        from .base import PluginAdapter  # noqa: PLC0415

        return PluginAdapter(plugin, manifest)

    def unload_plugin(self, plugin_id: str) -> bool:
        """
        Unload a plugin.

        Args:
            plugin_id: Plugin ID to unload

        Returns:
            True if unloaded successfully
        """
        if plugin_id not in self.loaded_plugins:
            logger.warning(f"Plugin not loaded: {plugin_id}")
            return False

        try:
            plugin = self.loaded_plugins[plugin_id]

            # Call cleanup if available
            if hasattr(plugin, "cleanup"):
                plugin.cleanup()

            self._forget_plugin_load(plugin_id)
            logger.info(f"Unloaded plugin: {plugin_id}")
            return True

        except Exception as e:
            logger.error(f"Failed to unload plugin {plugin_id}: {e}")
            return False

    def _forget_plugin_load(self, plugin_id: str) -> None:
        """Release loader-owned state after an update candidate is discarded."""
        self.loaded_plugins.pop(plugin_id, None)
        self.plugin_manifests.pop(plugin_id, None)
        self._package_sources.pop(plugin_id, None)
        runtime_root = self._runtime_roots.pop(plugin_id, None)
        module_prefix = f"plugins.{plugin_id}."
        other_prefixes = tuple(
            f"plugins.{loaded_id}."
            for loaded_id in self.loaded_plugins
            if loaded_id.startswith(f"{plugin_id}.")
        )
        for name, module in tuple(sys.modules.items()):
            if name.startswith(module_prefix) and not name.startswith(other_prefixes):
                sys.modules.pop(name, None)
                continue
            if runtime_root is None or not isinstance(module, ModuleType):
                continue
            filename = vars(module).get("__file__")
            if isinstance(filename, str) and Path(filename).is_relative_to(runtime_root):
                sys.modules.pop(name, None)
        if runtime_root is not None:
            shutil.rmtree(runtime_root, ignore_errors=True)

    def reload_plugin(self, plugin_id: str) -> PluginBase | None:
        """
        Reload a plugin.

        Args:
            plugin_id: Plugin ID to reload

        Returns:
            Reloaded plugin instance or None
        """
        if plugin_id not in self.plugin_manifests:
            logger.error(f"Cannot reload unknown plugin: {plugin_id}")
            return None

        # Find plugin path
        plugin_path = None
        manifest = None
        for item, candidate in self.discover_plugins():
            if candidate.id == plugin_id:
                plugin_path = item
                manifest = candidate
                break

        if plugin_path is None or manifest is None:
            logger.error(f"Cannot find plugin path for: {plugin_id}")
            return None

        result, message = self.validate_plugin(plugin_path)
        if result is not ValidationResult.VALID:
            logger.error("Failed to validate reload for %s: %s", plugin_id, message)
            return None

        # Unload first
        if not self.unload_plugin(plugin_id):
            return None

        # Reload
        try:
            return self.load_plugin(plugin_path, manifest)
        except Exception as e:
            logger.error(f"Failed to reload plugin {plugin_id}: {e}")
            return None

    def get_plugin(self, plugin_id: str) -> PluginBase | None:
        """
        Get a loaded plugin by ID.

        Args:
            plugin_id: Plugin ID

        Returns:
            Plugin instance or None
        """
        return self.loaded_plugins.get(plugin_id)

    def list_loaded_plugins(self) -> list[str]:
        """
        List all loaded plugin IDs.

        Returns:
            List of plugin IDs
        """
        return list(self.loaded_plugins.keys())

    def get_plugin_info(self, plugin_id: str) -> PluginManifest | None:
        """
        Get plugin manifest information.

        Args:
            plugin_id: Plugin ID

        Returns:
            Plugin manifest or None
        """
        return self.plugin_manifests.get(plugin_id)
