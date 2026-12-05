"""
Plugin registry for managing loaded plugins.

The registry handles plugin discovery, loading, and lifecycle management.
"""

from __future__ import annotations

import importlib
import importlib.util
import inspect
import logging
import os
import shutil
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager, suppress
from copy import deepcopy
from pathlib import Path
from typing import Any

from ...platform.launch_options import ai_features_enabled, is_ai_plugin_module
from ...platform.settings_manager import SettingsManager, get_settings_manager
from ...platform.user_dirs import plugin_data_root
from .base import PluginLifecycle, PluginMetadata, PluginType
from .errors import PluginInitError, PluginLifecycleError
from .loader import PluginLoader, PluginLoadError
from .package_files import copy_package, require_package_entry
from .validator import PluginManifest, ValidationResult

logger = logging.getLogger(__name__)


class PluginRegistry:
    """
    Central registry for all plugins.

    Manages plugin loading, activation, and lifecycle.
    """

    def __init__(self) -> None:
        """Initialize the plugin registry."""
        self._plugins: dict[str, PluginLifecycle] = {}
        self._metadata: dict[str, PluginMetadata] = {}
        self._by_type: dict[PluginType, list[str]] = {plugin_type: [] for plugin_type in PluginType}
        self._host_api: Any | None = None
        self._update_confirmation: tuple[str, Callable[[PluginLifecycle], None]] | None = None
        self._rollback_retired: tuple[str, Callable[[], None]] | None = None
        self._settings_manager = get_settings_manager()
        trusted_keys = self._normalize_trusted_keys(
            self._settings_manager.get("plugins/trusted_keys", [])
        )
        self._loader = PluginLoader(
            plugins_dir=plugin_data_root(),
            trusted_keys=trusted_keys,
            require_signature=True,
        )

    def set_host_api(self, host_api: Any) -> None:
        """
        Set the host API for plugins.

        Args:
            host_api: The host API instance
        """
        self._host_api = host_api

    def register(self, plugin: PluginLifecycle, metadata: PluginMetadata) -> None:
        """
        Register a plugin instance.

        Args:
            plugin: Plugin instance
            metadata: Plugin metadata

        Raises:
            PluginInitError: If plugin ID already exists
        """
        if not ai_features_enabled() and PluginType.AI_SERVICE in metadata.types:
            raise PluginInitError("AI plugins are disabled by --no-ai")
        if metadata.id in self._plugins:
            raise PluginInitError(f"Plugin with ID '{metadata.id}' already registered")

        self._plugins[metadata.id] = plugin
        self._metadata[metadata.id] = metadata

        # Index by type
        for plugin_type in metadata.types:
            self._by_type[plugin_type].append(metadata.id)

    def load_from_module(
        self,
        module_path: str,
        factory_name: str = "create_plugin",
        *,
        granted_permissions: dict[str, bool | list[str]] | None = None,
        approved_manifest: PluginManifest | None = None,
    ) -> str:
        """
        Load a plugin from a Python module.

        Args:
            module_path: Path to the module or module name
            factory_name: Name of the factory function in the module

        Returns:
            Plugin ID

        Raises:
            PluginInitError: If loading fails
        """
        if not ai_features_enabled() and is_ai_plugin_module(module_path):
            raise PluginInitError("AI plugins are disabled by --no-ai")
        try:
            source_path = Path(module_path)
            allow_legacy_module = os.getenv("LOOMSTROKE_ALLOW_LEGACY_PLUGIN_MODULE", "0") == "1"
            plugin: PluginLifecycle | None = None
            if source_path.exists():
                if source_path.is_dir():
                    plugin, metadata = self._load_packaged_plugin(
                        source_path,
                        module_path,
                        granted_permissions=granted_permissions,
                        approved_manifest=approved_manifest,
                        refuse_replacement=True,
                    )
                elif source_path.is_file():
                    if source_path.suffix.lower() == ".zip":
                        plugin, metadata = self._load_packaged_plugin(
                            source_path,
                            module_path,
                            granted_permissions=granted_permissions,
                            approved_manifest=approved_manifest,
                            refuse_replacement=True,
                        )
                    elif source_path.suffix.lower() == ".py":
                        if not allow_legacy_module:
                            raise PluginInitError(
                                "Direct .py plugin loading is disabled for security hardening; "
                                "use packaged .zip plugin installation instead."
                            )
                        # Legacy direct module file loading (single-file plugin)
                        spec = importlib.util.spec_from_file_location("plugin", source_path)
                        if spec is None or spec.loader is None:
                            raise PluginInitError(f"Cannot load module from {module_path}")
                        module = importlib.util.module_from_spec(spec)
                        spec.loader.exec_module(module)
                        plugin = None
                    else:
                        raise PluginInitError(f"Unsupported plugin file type: {source_path.suffix}")
                else:
                    raise PluginInitError(f"Unsupported plugin source path: {module_path}")
            else:
                if not module_path.startswith("loomstroke.plugins.") and not allow_legacy_module:
                    raise PluginInitError(
                        "Direct module-name plugin loading is restricted; use plugin packages only."
                    )
                # Load by module name
                module = importlib.import_module(module_path)

            if plugin is not None:
                try:
                    self.register(plugin, metadata)
                    if self._host_api:
                        self.activate(metadata.id)
                except Exception:
                    installed = self._loader._package_sources.get(metadata.id)
                    self._discard_package_candidate(metadata.id)
                    if source_path.suffix.lower() == ".zip" and installed is not None:
                        self._discard_failed_install(installed, metadata.id)
                    raise
                return metadata.id

            # Get the factory function
            if not hasattr(module, factory_name):
                raise PluginInitError(
                    f"Module {module_path} does not have factory function '{factory_name}'"
                )

            factory = getattr(module, factory_name)

            # Create the plugin
            plugin = factory()

            # Get metadata
            if hasattr(plugin, "metadata"):
                metadata = plugin.metadata
            elif hasattr(module, "PLUGIN_METADATA"):
                metadata = module.PLUGIN_METADATA
            else:
                raise PluginInitError(f"Plugin from {module_path} has no metadata")

            # Register the plugin
            self.register(plugin, metadata)

            # Activate if host API is available
            if self._host_api:
                self.activate(metadata.id)

            return metadata.id

        except Exception as e:
            raise PluginInitError(f"Failed to load plugin from {module_path}: {e}") from e

    @contextmanager
    def _confirm_plugin_update(
        self, plugin_id: str, confirm: Callable[[PluginLifecycle], None]
    ) -> Iterator[None]:
        """Allow the desktop host to confirm the updated plugin's contributions."""
        previous = self._update_confirmation
        self._update_confirmation = (plugin_id, confirm)
        try:
            yield
        finally:
            self._update_confirmation = previous

    def update_from_module(
        self,
        module_path: str,
        *,
        plugin_id: str | None = None,
        granted_permissions: Mapping[str, bool | list[str]] | None = None,
        approved_manifest: PluginManifest | None = None,
    ) -> str:
        """
        Update an installed plugin package with rollback support.

        Args:
            module_path: Path to the plugin package path
            plugin_id: Expected plugin ID (optional)
            granted_permissions: Optional permission overrides for updated plugin
        """
        manifest, validation_result, validation_msg = self.inspect_plugin_source(module_path)

        if validation_result is not ValidationResult.VALID:
            raise PluginInitError(f"Plugin update package validation failed: {validation_msg}")
        if approved_manifest is not None and approved_manifest != manifest:
            raise PluginInitError("Plugin package changed after approval. Select it again.")

        target_id = manifest.id
        if plugin_id is not None and plugin_id != target_id:
            raise PluginInitError(f"Plugin ID mismatch: selected {plugin_id}, package {target_id}")

        plugin_root = self._loader.plugins_dir / target_id
        if not plugin_root.exists():
            raise PluginInitError(
                f"Cannot update plugin '{target_id}': plugin not installed in {plugin_root}"
            )

        permission_key = f"plugins/permissions/{target_id}"
        old_permission_value = deepcopy(self._settings_manager.get(permission_key))
        old_permissions = self._load_granted_permissions(target_id)
        effective_permissions = (
            self._normalize_permissions(granted_permissions)
            if granted_permissions is not None
            else old_permissions
        )

        old_plugin = self._plugins.get(target_id)
        old_was_enabled = bool(getattr(old_plugin, "enabled", False))
        old_was_registered = target_id in self._plugins
        backup_path: Path | None = None
        candidate_started = False
        permissions_started = False
        logger.info(
            "plugin registry update requested plugin_id=%s path=%s",
            target_id,
            module_path,
        )

        if old_was_enabled:
            self._stop_plugin_for_update(target_id, old_plugin)
        if old_was_registered:
            self._remove_registered_plugin(target_id, clear_permissions=False)

        with suppress(Exception):
            self._loader.unload_plugin(target_id)

        try:
            if target_id in self._loader.loaded_plugins:
                raise PluginInitError(f"Could not unload plugin '{target_id}' before update")
            installed_path, installed_manifest, backup = self._loader.install_from_source(
                module_path,
                keep_backup=True,
                expected_manifest=manifest,
            )
            backup_path = backup

            if installed_manifest.id != target_id:
                raise PluginInitError(
                    f"Plugin package ID mismatch during update: {installed_manifest.id}"
                )

            candidate_started = True
            plugin_obj = self._loader.load_plugin(
                installed_path,
                installed_manifest,
                granted_permissions=effective_permissions,
            )
            if not hasattr(plugin_obj, "metadata"):
                raise PluginInitError(f"Plugin from {module_path} has no metadata")

            new_metadata = plugin_obj.metadata
            if not isinstance(new_metadata, PluginMetadata):
                raise PluginInitError(f"Plugin metadata from {module_path} is invalid")
            if new_metadata.id != target_id:
                raise PluginInitError(f"Plugin metadata ID mismatch during update: {target_id}")

            self.register(plugin_obj, new_metadata)
            if old_was_enabled and self._host_api:
                self.activate(target_id)

            permissions_started = True
            self.set_granted_permissions(target_id, effective_permissions)
            if backup_path is not None:
                self._store_backup_permissions(target_id, backup_path, old_permissions)
            if isinstance(self._settings_manager, SettingsManager):
                self._settings_manager._require_persisted()
            confirmation = self._update_confirmation
            if confirmation is not None and target_id == confirmation[0]:
                confirmation[1](plugin_obj)
            self._cleanup_plugin_backups(target_id, keep_backup=backup_path)
            logger.info(
                "plugin registry update succeeded plugin_id=%s backup=%s",
                target_id,
                str(backup_path) if backup_path else None,
            )
            return target_id

        except Exception as exc:
            logger.warning(
                "plugin registry update failed plugin_id=%s backup=%s error=%s",
                target_id,
                backup_path,
                exc,
            )
            try:
                if candidate_started:
                    self._discard_package_candidate(target_id)
                self._restore_plugin_from_backup(target_id, backup_path)
                if permissions_started:
                    if backup_path is not None:
                        self._clear_backup_permissions(target_id, backup_path)
                    if old_permission_value is None:
                        self._clear_granted_permissions(target_id)
                    else:
                        self._settings_manager.set(
                            permission_key, old_permission_value, emit_event=False
                        )
                if old_was_registered:
                    restored_plugin, restored_metadata = self._load_packaged_plugin(
                        plugin_root,
                        str(plugin_root),
                        granted_permissions=old_permissions,
                    )
                    self.register(restored_plugin, restored_metadata)
                    if old_was_enabled and self._host_api:
                        self.activate(target_id)
            except Exception as restore_exc:
                logger.warning(
                    "plugin registry update rollback failed plugin_id=%s error=%s",
                    target_id,
                    restore_exc,
                )
                raise PluginInitError(
                    f"Failed to update plugin '{target_id}': {exc}. "
                    f"Rollback failed: {restore_exc}"
                ) from exc
            raise PluginInitError(f"Failed to update plugin '{target_id}': {exc}") from exc

    def _stop_plugin_for_update(self, plugin_id: str, plugin: PluginLifecycle | None) -> None:
        try:
            self.deactivate(plugin_id)
        except PluginLifecycleError as exc:
            if self._host_api and not getattr(plugin, "enabled", False):
                try:
                    self.activate(plugin_id)
                except PluginLifecycleError as restore_error:
                    raise PluginInitError(
                        f"Failed to update plugin '{plugin_id}': {exc}. "
                        f"Rollback failed: {restore_error}"
                    ) from exc
            raise PluginInitError(f"Failed to update plugin '{plugin_id}': {exc}") from exc

    def _discard_package_candidate(self, plugin_id: str) -> None:
        if plugin_id in self._plugins:
            with suppress(PluginLifecycleError):
                # Activation may have registered resources before setting enabled.
                self.deactivate(plugin_id)
            self._remove_registered_plugin(plugin_id, clear_permissions=False)
        if plugin_id not in self._loader.loaded_plugins or not self._loader.unload_plugin(
            plugin_id
        ):
            self._loader._forget_plugin_load(plugin_id)

    @contextmanager
    def _after_rollback_retirement(
        self, plugin_id: str, notify: Callable[[], None]
    ) -> Iterator[None]:
        """Let the desktop detach the old panel once its package is safely aside."""
        previous = self._rollback_retired
        self._rollback_retired = (plugin_id, notify)
        try:
            yield
        finally:
            self._rollback_retired = previous

    def rollback_plugin(self, plugin_id: str) -> None:
        """
        Roll back an installed plugin using the latest preserved backup.

        Args:
            plugin_id: Target plugin ID
        """
        backup_path = self._loader.latest_plugin_backup(plugin_id)
        if backup_path is None:
            raise PluginInitError(f"No rollback backup available for plugin '{plugin_id}'")
        backup_manifest, validation, message = self.inspect_plugin_source(str(backup_path))
        if validation is not ValidationResult.VALID or backup_manifest.id != plugin_id:
            raise PluginInitError(f"Rollback package validation failed: {message or 'ID mismatch'}")

        plugin_path = self._loader.plugins_dir / plugin_id
        old_plugin = self._plugins.get(plugin_id)
        was_registered = plugin_id in self._plugins
        was_enabled = bool(getattr(old_plugin, "enabled", False)) if was_registered else False
        old_permissions = self._load_granted_permissions(plugin_id)
        prior_grants = self._settings_manager.get(
            self._backup_permissions_key(plugin_id, backup_path)
        )
        # Earlier versions did not record grants; those backups retain the current grants.
        rollback_permissions = (
            self._normalize_permissions(prior_grants)
            if isinstance(prior_grants, dict)
            else old_permissions
        )
        access, error = self._loader.validator.check_permissions(
            backup_manifest, rollback_permissions
        )
        if access is not ValidationResult.VALID:
            raise PluginInitError(f"Rollback permission check failed: {error}")
        staging_path = plugin_path.parent / f".{plugin_id}.rollback_staging.{uuid.uuid4().hex}"
        logger.info("plugin registry rollback requested plugin_id=%s", plugin_id)

        if was_enabled:
            self._stop_plugin_for_update(plugin_id, old_plugin)
        retired = self._retire_for_rollback(plugin_id, plugin_path, staging_path, was_enabled)
        copying_backup = False
        candidate_started = False
        permissions_started = False
        try:
            retirement_callback = self._rollback_retired
            if retirement_callback is not None and retirement_callback[0] == plugin_id:
                retirement_callback[1]()
            if was_registered:
                self._remove_registered_plugin(plugin_id, clear_permissions=False)
            with suppress(Exception):
                self._loader.unload_plugin(plugin_id)
            if plugin_id in self._loader.loaded_plugins:
                raise PluginInitError(f"Could not unload plugin '{plugin_id}' before rollback")

            copying_backup = True
            copy_package(backup_path, plugin_path)

            candidate_started = True
            plugin_obj, metadata = self._load_packaged_plugin(
                plugin_path,
                str(plugin_path),
                granted_permissions=rollback_permissions,
                approved_manifest=backup_manifest,
            )
            self.register(plugin_obj, metadata)

            if was_enabled and self._host_api:
                self.activate(plugin_id)
                if not getattr(plugin_obj, "enabled", False):
                    raise PluginLifecycleError(f"Plugin '{plugin_id}' did not become enabled")

            permissions_started = True
            self.set_granted_permissions(plugin_id, rollback_permissions)
            if isinstance(self._settings_manager, SettingsManager):
                self._settings_manager._require_persisted()

        except Exception as exc:
            logger.warning("plugin rollback failed, restoring pre-rollback state: %s", exc)
            try:
                if candidate_started:
                    self._discard_package_candidate(plugin_id)
                if copying_backup and plugin_path.exists():
                    shutil.rmtree(plugin_path)
                if retired:
                    staging_path.rename(plugin_path)
                if permissions_started:
                    self.set_granted_permissions(plugin_id, old_permissions)
                if was_registered:
                    restored_plugin, restored_metadata = self._load_packaged_plugin(
                        plugin_path,
                        str(plugin_path),
                        granted_permissions=old_permissions,
                    )
                    self.register(restored_plugin, restored_metadata)
                    if was_enabled and self._host_api:
                        self.activate(plugin_id)
                        if not getattr(restored_plugin, "enabled", False):
                            raise PluginLifecycleError(
                                f"Plugin '{plugin_id}' did not become enabled"
                            )
            except Exception as restore_error:
                raise PluginInitError(
                    f"Failed to rollback plugin '{plugin_id}': {exc}. "
                    f"Could not restore the previously installed plugin: {restore_error}"
                ) from exc

            raise PluginInitError(f"Failed to rollback plugin '{plugin_id}': {exc}") from exc

        try:
            self._cleanup_plugin_backups(plugin_id, keep_backup=None)
        except OSError:
            logger.warning("Could not clean up rollback backups: %s", plugin_id, exc_info=True)
        logger.info("plugin registry rollback succeeded plugin_id=%s", plugin_id)
        if retired:
            shutil.rmtree(staging_path, ignore_errors=True)

    def _retire_for_rollback(
        self, plugin_id: str, installed: Path, staging: Path, was_enabled: bool
    ) -> bool:
        try:
            if not installed.exists():
                return False
            if staging.exists() or staging.is_symlink():
                raise FileExistsError(f"Rollback staging path already exists: {staging.name}")
            # Keep the installed tree intact if an in-place rename is refused.
            installed.rename(staging)
        except OSError as exc:
            if (
                was_enabled
                and self._host_api
                and not getattr(self.get(plugin_id), "enabled", False)
            ):
                try:
                    self.activate(plugin_id)
                except PluginLifecycleError as restore_error:
                    raise PluginInitError(
                        f"Failed to rollback plugin '{plugin_id}': {exc}. "
                        f"Could not reactivate current plugin: {restore_error}"
                    ) from exc
            raise PluginInitError(f"Failed to rollback plugin '{plugin_id}': {exc}") from exc
        return True

    def has_rollback_backup(self, plugin_id: str) -> bool:
        """Return whether a rollback backup is currently available."""
        return self._latest_plugin_backup(plugin_id) is not None

    def load_installed_plugins(self) -> list[str]:
        """
        Load installed plugin packages from `plugin_data` (user scope).

        Returns:
            Loaded plugin IDs.
        """
        loaded: list[str] = []
        discovered = self._loader.discover_plugins()
        for plugin_path, manifest in discovered:
            if not ai_features_enabled() and "ai" in manifest.types:
                continue
            plugin_id = manifest.id

            if plugin_id in self._plugins:
                logger.warning(
                    "Skipping installed plugin already registered: id=%s path=%s",
                    plugin_id,
                    plugin_path,
                )
                continue

            try:
                plugin, metadata = self._load_packaged_plugin(
                    plugin_path,
                    str(plugin_path),
                    granted_permissions=self._load_granted_permissions(manifest.id),
                )
            except PluginInitError as exc:
                logger.warning(
                    "Failed to load installed plugin %s from %s: %s",
                    plugin_id,
                    plugin_path,
                    exc,
                )
                continue

            if metadata.id in self._plugins:
                logger.warning(
                    "Skipping installed plugin registration; duplicate ID: id=%s path=%s",
                    metadata.id,
                    plugin_path,
                )
                continue

            try:
                self.register(plugin, metadata)
            except PluginInitError as exc:
                logger.warning(
                    "Failed to register installed plugin %s from %s: %s",
                    plugin_id,
                    plugin_path,
                    exc,
                )
                continue

            if self._host_api:
                try:
                    self.activate(metadata.id)
                except PluginLifecycleError as exc:
                    logger.warning(
                        "Failed to activate installed plugin %s: %s",
                        metadata.id,
                        exc,
                    )
                    continue

            loaded.append(metadata.id)

        return loaded

    def _load_packaged_plugin(
        self,
        source_path: Path,
        module_path: str,
        *,
        granted_permissions: (
            dict[str, bool | list[str]] | Mapping[str, bool | list[str]] | None
        ) = None,
        approved_manifest: PluginManifest | None = None,
        refuse_replacement: bool = False,
    ) -> tuple[PluginLifecycle, PluginMetadata]:
        if refuse_replacement:
            if approved_manifest is None:
                approved_manifest, result, error = self.inspect_plugin_source(module_path)
                if result is not ValidationResult.VALID:
                    raise PluginInitError(f"Plugin validation failed: {error}")
            if not ai_features_enabled() and "ai" in approved_manifest.types:
                raise PluginInitError("AI plugins are disabled by --no-ai")
            if approved_manifest.id in self._plugins:
                raise PluginInitError(
                    f"Plugin '{approved_manifest.id}' is loaded; use Update to replace it"
                )
            if granted_permissions is None:
                granted_permissions = self._load_granted_permissions(approved_manifest.id)
            result, error = self._loader.validator.check_permissions(
                approved_manifest, granted_permissions
            )
            if result is not ValidationResult.VALID:
                raise PluginInitError(f"Permission check failed: {error}")

        try:
            plugin_path, manifest = self._loader.load_from_source(
                source_path,
                expected_manifest=approved_manifest,
                refuse_replacement=refuse_replacement,
            )
        except (PluginLoadError, ValueError) as e:
            raise PluginInitError(f"Failed to load plugin source {module_path}: {e}") from e

        if not ai_features_enabled() and "ai" in manifest.types:
            raise PluginInitError("AI plugins are disabled by --no-ai")
        if granted_permissions is None:
            granted_permissions = self._load_granted_permissions(manifest.id)

        try:
            plugin_obj = self._loader.load_plugin(
                plugin_path,
                manifest,
                granted_permissions=granted_permissions,
            )
            metadata = getattr(plugin_obj, "metadata", None)
            if not isinstance(metadata, PluginMetadata) or metadata.id != manifest.id:
                raise PluginInitError(f"Plugin metadata from {module_path} is invalid")
        except (PluginLoadError, PluginInitError, ValueError) as exc:
            if refuse_replacement and source_path.suffix.lower() == ".zip":
                self._discard_failed_install(plugin_path, manifest.id)
            if manifest.id in self._loader.loaded_plugins:
                self._discard_package_candidate(manifest.id)
            raise PluginInitError(f"Failed to load plugin source {module_path}: {exc}") from exc
        return plugin_obj, metadata

    def _discard_failed_install(self, installed: Path, plugin_id: str) -> None:
        # Only callers that created a new managed ZIP installation reach here.
        root = self._loader.plugins_dir.resolve()
        if installed.parent.resolve() != root or installed.name != plugin_id:
            return
        try:
            require_package_entry(installed, directory=True)
            retired = root / f".{plugin_id}.remove_staging.{uuid.uuid4().hex}"
            installed.rename(retired)
            shutil.rmtree(retired)
        except (OSError, ValueError):
            logger.warning("Could not discard failed plugin install: %s", plugin_id, exc_info=True)

    def inspect_plugin_source(
        self,
        module_path: str,
    ) -> tuple[PluginManifest, ValidationResult, str | None]:
        """
        Inspect a plugin source path without installation.

        Returns plugin manifest and validation status.
        """
        try:
            return self._loader.inspect_source(module_path)
        except PluginLoadError as e:
            raise PluginInitError(f"Failed to inspect plugin source {module_path}: {e}") from e

    def get_granted_permissions(self, plugin_id: str) -> dict[str, bool | list[str]]:
        """
        Get granted permissions for a plugin.

        Args:
            plugin_id: Plugin ID

        Returns:
            Permission map
        """
        return self._load_granted_permissions(plugin_id)

    def set_granted_permissions(
        self,
        plugin_id: str,
        granted_permissions: dict[str, bool] | Mapping[str, bool | list[str]],
    ) -> None:
        """
        Persist granted permissions for a plugin.

        Args:
            plugin_id: Plugin ID
            granted_permissions: Permissions granted by user
        """
        normalized = self._normalize_permissions(granted_permissions)
        self._settings_manager.set(f"plugins/permissions/{plugin_id}", normalized, emit_event=False)

    def _load_granted_permissions(self, plugin_id: str) -> dict[str, bool | list[str]]:
        raw = self._settings_manager.get(f"plugins/permissions/{plugin_id}", {})
        if not isinstance(raw, dict):
            return {}
        normalized = self._normalize_permissions(raw)
        return normalized

    def _clear_granted_permissions(self, plugin_id: str) -> None:
        self._settings_manager.remove(f"plugins/permissions/{plugin_id}")

    @staticmethod
    def _normalize_permissions(
        granted_permissions: dict[str, bool] | Mapping[str, bool | list[str]] | None,
    ) -> dict[str, bool | list[str]]:
        if not granted_permissions:
            return {}
        normalized: dict[str, bool | list[str]] = {}
        for key in ("file_system", "network", "gpu"):
            value = granted_permissions.get(key, False)
            normalized[key] = bool(value)
        domains = granted_permissions.get("network_domains", [])
        if isinstance(domains, list):
            normalized["network_domains"] = [
                str(item) for item in domains if isinstance(item, str) and item.strip()
            ]
        return normalized

    @staticmethod
    def _normalize_trusted_keys(raw: Any) -> list[str]:
        """Normalize trusted key definitions from settings."""
        if raw is None:
            return []

        if isinstance(raw, str):
            entries = [raw]
        elif isinstance(raw, (list, tuple)):
            entries = list(raw)
        else:
            return []

        normalized: list[str] = []
        for entry in entries:
            if not isinstance(entry, str):
                continue
            value = entry.strip()
            if not value:
                continue
            normalized.append(value)

        return normalized

    def activate(self, plugin_id: str) -> None:
        """
        Activate a plugin.

        Args:
            plugin_id: Plugin ID to activate

        Raises:
            PluginLifecycleError: If activation fails
        """
        if plugin_id not in self._plugins:
            raise PluginLifecycleError(f"Plugin '{plugin_id}' not found")

        if not self._host_api:
            raise PluginLifecycleError("Host API not set")

        try:
            plugin = self._plugins[plugin_id]
            plugin.activate(self._host_api)
        except Exception as e:
            raise PluginLifecycleError(f"Failed to activate plugin '{plugin_id}': {e}") from e

    def deactivate(self, plugin_id: str) -> None:
        """
        Deactivate a plugin.

        Args:
            plugin_id: Plugin ID to deactivate

        Raises:
            PluginLifecycleError: If deactivation fails
        """
        if plugin_id not in self._plugins:
            raise PluginLifecycleError(f"Plugin '{plugin_id}' not found")

        try:
            plugin = self._plugins[plugin_id]
            plugin.deactivate()
        except Exception as e:
            raise PluginLifecycleError(f"Failed to deactivate plugin '{plugin_id}': {e}") from e

    def _clear_backup_if_any(self, backup_path: Path | None) -> None:
        if backup_path is None:
            return
        with suppress(Exception):
            if backup_path.exists():
                shutil.rmtree(backup_path, ignore_errors=True)

    def _cleanup_plugin_backups(
        self,
        plugin_id: str,
        *,
        keep_backup: Path | None,
    ) -> None:
        candidates = self._loader.list_plugin_backups(plugin_id)
        self._loader.clear_plugin_backups(plugin_id, keep=keep_backup)
        for backup in candidates:
            if not backup.exists():
                self._clear_backup_permissions(plugin_id, backup)

    @staticmethod
    def _backup_permissions_key(plugin_id: str, backup: Path) -> str:
        return f"plugins/permissions/{plugin_id}/backups/{backup.name}"

    def _store_backup_permissions(
        self, plugin_id: str, backup: Path, grants: dict[str, bool | list[str]]
    ) -> None:
        self._settings_manager.set(
            self._backup_permissions_key(plugin_id, backup), grants, emit_event=False
        )

    def _clear_backup_permissions(self, plugin_id: str, backup: Path) -> None:
        self._settings_manager.remove(self._backup_permissions_key(plugin_id, backup))

    def _latest_plugin_backup(self, plugin_id: str) -> Path | None:
        return self._loader.latest_plugin_backup(plugin_id)

    def _restore_plugin_from_backup(self, plugin_id: str, backup_path: Path | None) -> None:
        if backup_path is None:
            return
        plugin_path = self._loader.plugins_dir / plugin_id
        if not backup_path.is_dir():
            raise PluginInitError(f"Update backup is unavailable for plugin '{plugin_id}'")
        if plugin_path.exists():
            shutil.rmtree(plugin_path)
        backup_path.rename(plugin_path)

    def _remove_registered_plugin(self, plugin_id: str, *, clear_permissions: bool) -> None:
        if plugin_id not in self._plugins:
            return
        metadata = self._metadata[plugin_id]
        for plugin_type in metadata.types:
            with suppress(ValueError):
                self._by_type[plugin_type].remove(plugin_id)
        del self._plugins[plugin_id]
        del self._metadata[plugin_id]
        if clear_permissions:
            self._clear_granted_permissions(plugin_id)

    def unregister(self, plugin_id: str) -> None:
        """
        Unregister and deactivate a plugin.

        Args:
            plugin_id: Plugin ID to unregister
        """
        if plugin_id not in self._plugins:
            return

        if plugin_id in self._loader.loaded_plugins:
            plugin = self._plugins[plugin_id]
            was_enabled = getattr(plugin, "enabled", False)
            if was_enabled:
                self._stop_plugin_for_update(plugin_id, plugin)
            if not self._loader.unload_plugin(plugin_id):
                if was_enabled and self._host_api:
                    self.activate(plugin_id)
                raise PluginLifecycleError(f"Could not unload plugin '{plugin_id}'")
        else:
            with suppress(PluginLifecycleError):
                self.deactivate(plugin_id)

        self._remove_registered_plugin(plugin_id, clear_permissions=True)

    def remove_installed_plugin(self, plugin_id: str) -> None:
        """Retire a managed installation and remove its runtime registration."""
        installed = self._loader._package_sources.get(plugin_id)
        root = self._loader.plugins_dir.resolve()
        if installed is None or installed.parent != root or not installed.exists():
            self.unregister(plugin_id)
            return
        require_package_entry(installed, directory=True)
        retired = root / f".{plugin_id}.remove_staging.{uuid.uuid4().hex}"
        installed.rename(retired)
        try:
            self.unregister(plugin_id)
        except Exception:
            retired.rename(installed)
            raise
        shutil.rmtree(retired, ignore_errors=True)
        self._cleanup_plugin_backups(plugin_id, keep_backup=None)

    def get(self, plugin_id: str) -> PluginLifecycle | None:
        """
        Get a plugin by ID.

        Args:
            plugin_id: Plugin ID

        Returns:
            Plugin instance or None
        """
        return self._plugins.get(plugin_id)

    def get_metadata(self, plugin_id: str) -> PluginMetadata | None:
        """
        Get plugin metadata by ID.

        Args:
            plugin_id: Plugin ID

        Returns:
            Plugin metadata or None
        """
        return self._metadata.get(plugin_id)

    def all(self) -> Iterable[PluginLifecycle]:
        """
        Get all registered plugins.

        Returns:
            Iterator of all plugins
        """
        return self._plugins.values()

    def all_ids(self) -> Iterable[str]:
        """
        Get all plugin IDs.

        Returns:
            Iterator of plugin IDs
        """
        return self._plugins.keys()

    def by_type(self, plugin_type: PluginType) -> Iterable[PluginLifecycle]:
        """
        Get plugins by type.

        Args:
            plugin_type: Type of plugins to get

        Returns:
            Iterator of plugins of the specified type
        """
        for plugin_id in self._by_type[plugin_type]:
            yield self._plugins[plugin_id]

    def clear(self) -> None:
        """Deactivate and unregister all plugins."""
        # Deactivate all plugins
        for plugin_id in list(self._plugins.keys()):
            self.unregister(plugin_id)

        # Clear registry
        self._plugins.clear()
        self._metadata.clear()
        for plugin_list in self._by_type.values():
            plugin_list.clear()

    async def initialize(self) -> None:
        """
        Initialize the plugin registry.

        Provides unified async initialization interface for consistency
        with other application managers. Currently a no-op as the registry
        is ready after __init__ and plugins are loaded on-demand.
        """
        # Registry is ready after __init__
        # This method exists for interface consistency with other managers
        # Plugin loading happens on-demand via load_from_module() or register()
        pass

    async def cleanup(self) -> None:
        """
        Clean up all registered plugins on app shutdown.

        Prefers each plugin's async ``cleanup()`` hook (new SDK path) and
        falls back to the sync ``deactivate()`` hook (legacy path) for
        plugins without it. Per-plugin exceptions are logged and do not
        stop cleanup of the remaining plugins — settings persistence for
        tools like basic_pen / basic_eraser depends on this hook running.

        After all plugins are cleaned up, the registry maps are cleared so
        a subsequent re-initialization starts from a clean state.
        """
        for plugin_id in list(self._plugins.keys()):
            plugin = self._plugins.get(plugin_id)
            if plugin is None:
                continue
            try:
                cleanup_hook = getattr(plugin, "cleanup", None)
                if callable(cleanup_hook):
                    result = cleanup_hook()
                    if inspect.isawaitable(result):
                        await result
                else:
                    deactivate_hook = getattr(plugin, "deactivate", None)
                    if callable(deactivate_hook):
                        deactivate_hook()
            except Exception as e:  # noqa: BLE001 - cleanup must be robust
                logger.error("Plugin %s cleanup failed: %s", plugin_id, e)

        for plugin_id in self._loader.list_loaded_plugins():
            self._loader._forget_plugin_load(plugin_id)
        self._plugins.clear()
        self._metadata.clear()
        for plugin_list in self._by_type.values():
            plugin_list.clear()


# Global registry instance
_registry: PluginRegistry | None = None


def get_registry() -> PluginRegistry:
    """
    Get the global plugin registry.

    Returns:
        The global registry instance
    """
    global _registry  # noqa: PLW0603
    if _registry is None:
        _registry = PluginRegistry()
    return _registry
