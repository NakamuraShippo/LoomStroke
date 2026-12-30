"""Start, stop, and manage the remote listener from the application's settings.

Files live in ``user_data/mcp_remote/``: ``clients.json`` (clients and token
hashes, never plain secrets) and ``audit.jsonl`` (the call log). The HMAC key
for the hashes stays in the OS credential store (``KeyringPepper``).
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from loomstroke.config.secret_provider import SecretProvider
from loomstroke.platform.settings_schema import (
    DEFAULT_MCP_REMOTE_PORT,
    MCP_REMOTE_ALLOW_DYNAMIC_REGISTRATION_KEY,
    MCP_REMOTE_ENABLED_KEY,
    MCP_REMOTE_PORT_KEY,
    MCP_REMOTE_PUBLIC_BASE_URL_KEY,
    MCP_REMOTE_ROOTS_KEY,
)

from ..types import McpStructuredError, ReasonCode
from .audit_log import RemoteAuditLog
from .config import RemoteServerConfig
from .hashing import KeyringPepper, Pepper
from .oauth_store import OAuthStore
from .server import ConsentCallback, RemoteMcpServer

REMOTE_DATA_DIRNAME = "mcp_remote"


@dataclass(frozen=True)
class RemoteStatus:
    running: bool
    enabled: bool
    mcp_url: str
    port: int
    error: str | None = None


@dataclass(frozen=True)
class RemoteClientInfo:
    client_id: str
    name: str
    scopes: tuple[str, ...]
    approved: bool
    dynamic: bool
    created_at: float | None
    last_used_at: float | None


class RemoteMcpRuntime:
    """Owns the remote listener for one application session.

    Construction opens nothing; ``start()`` reads the settings each time.
    """

    def __init__(
        self,
        service: Any,
        settings: Any,
        *,
        consent_callback: ConsentCallback | None = None,
        data_dir: Path | None = None,
        secrets_provider: SecretProvider | None = None,
        pepper_factory: Callable[[Path], Pepper] | None = None,
    ) -> None:
        self._service = service
        self.settings = settings
        self._consent_callback = consent_callback
        self._data_dir = data_dir
        self._secrets = secrets_provider
        self._pepper_factory = pepper_factory or self._credential_store_pepper
        self._server: RemoteMcpServer | None = None
        self._audit: RemoteAuditLog | None = None
        self._error: str | None = None

    # -- state -----------------------------------------------------------------

    @property
    def is_running(self) -> bool:
        return self._server is not None

    @property
    def enabled(self) -> bool:
        return _as_bool(_value(self.settings, MCP_REMOTE_ENABLED_KEY, False))

    def status(self) -> RemoteStatus:
        server = self._server
        if server is not None:
            return RemoteStatus(True, self.enabled, server.config.resource, server.port)
        url = str(_value(self.settings, MCP_REMOTE_PUBLIC_BASE_URL_KEY, "") or "").strip()
        return RemoteStatus(
            False,
            self.enabled,
            f"{url.rstrip('/')}/mcp" if url else "",
            self._port(),
            self._error,
        )

    # -- lifecycle -------------------------------------------------------------

    async def start(self) -> RemoteStatus:
        if self._server is not None:
            return self.status()
        try:
            config = self._config()
            data_dir = self._resolve_data_dir()
            pepper = self._pepper_factory(data_dir)
            ensure = getattr(pepper, "ensure", None)
            if callable(ensure):
                ensure()
            store = OAuthStore(
                data_dir / "clients.json",
                pepper,
                access_token_ttl=config.access_token_ttl,
                refresh_token_ttl=config.refresh_token_ttl,
                authorization_code_ttl=config.authorization_code_ttl,
            )
            audit = RemoteAuditLog(data_dir / "audit.jsonl")
            server = RemoteMcpServer(
                config,
                self._service,
                store,
                consent_callback=self._consent_callback,
                audit_log=audit,
            )
            await server.start()
        except McpStructuredError as exc:
            self._error = exc.message
            raise
        except OSError as exc:
            self._error = f"{exc.__class__.__name__}: {exc.strerror or exc}"
            raise
        self._server = server
        self._audit = audit
        self._error = None
        return self.status()

    async def stop(self) -> None:
        server, self._server = self._server, None
        if server is not None:
            await server.stop()

    # -- management (listener running) ------------------------------------------

    def issue_pairing_code(self) -> str:
        return self._running().pairing.issue()

    @property
    def pairing_ttl(self) -> float:
        return self._running().config.pairing_ttl

    def register_client(self, name: str) -> tuple[str, str]:
        """Pre-register a client (D2 A). The secret is returned once, never stored."""
        server = self._running()
        if server.store.client_count() >= server.config.max_clients:
            raise McpStructuredError(
                ReasonCode.CONFLICT,
                "Too many remote clients are registered. Remove one first.",
            )
        return server.store.register_client(name.strip() or "Remote client", [], dynamic=False)

    def clients(self) -> list[RemoteClientInfo]:
        server = self._server
        if server is None:
            return []
        result = []
        for client_id, record in server.store.clients().items():
            result.append(
                RemoteClientInfo(
                    client_id=client_id,
                    name=str(record.get("name") or client_id),
                    scopes=tuple(record.get("scopes") or ()),
                    approved=bool(record.get("approved")),
                    dynamic=bool(record.get("dynamic")),
                    created_at=_as_float(record.get("created_at")),
                    last_used_at=_as_float(record.get("last_used_at")),
                )
            )
        return sorted(result, key=lambda client: client.created_at or 0.0)

    def revoke_client(self, client_id: str) -> None:
        """Remove the client and every token it holds; its sessions end at once."""
        self._running().store.delete_client(client_id)

    def audit_entries(self, limit: int = 200) -> list[dict[str, Any]]:
        return self._audit.recent(limit) if self._audit is not None else []

    # -- helpers -----------------------------------------------------------------

    def _running(self) -> RemoteMcpServer:
        if self._server is None:
            raise McpStructuredError(
                ReasonCode.CONFLICT, "Start remote access before managing remote clients."
            )
        return self._server

    def _config(self) -> RemoteServerConfig:
        url = str(_value(self.settings, MCP_REMOTE_PUBLIC_BASE_URL_KEY, "") or "").strip()
        if not url:
            raise McpStructuredError(
                ReasonCode.INVALID_ARGUMENT,
                "Enter the public HTTPS URL of the tunnel before starting remote access.",
                details={"setting": MCP_REMOTE_PUBLIC_BASE_URL_KEY},
            )
        return RemoteServerConfig(
            public_base_url=url,
            port=self._port(),
            allow_dynamic_registration=_as_bool(
                _value(self.settings, MCP_REMOTE_ALLOW_DYNAMIC_REGISTRATION_KEY, False)
            ),
            roots=_as_str_list(_value(self.settings, MCP_REMOTE_ROOTS_KEY, ())),
        )

    def _port(self) -> int:
        raw = _value(self.settings, MCP_REMOTE_PORT_KEY, DEFAULT_MCP_REMOTE_PORT)
        try:
            port = int(raw)
        except (TypeError, ValueError):
            return DEFAULT_MCP_REMOTE_PORT
        return port if 0 <= port <= 65535 else DEFAULT_MCP_REMOTE_PORT

    def _resolve_data_dir(self) -> Path:
        if self._data_dir is not None:
            return self._data_dir
        from loomstroke.platform.user_dirs import default_user_root  # noqa: PLC0415

        return default_user_root(create=True) / REMOTE_DATA_DIRNAME

    def _credential_store_pepper(self, data_dir: Path) -> Pepper:
        # One key per installation, like the local session token.
        scope = hashlib.sha256(
            os.path.normcase(os.path.abspath(data_dir)).encode("utf-8")
        ).hexdigest()
        return KeyringPepper(scope, self._secrets)


def _value(settings: Any, key: str, default: Any) -> Any:
    if settings is None:
        return default
    try:
        if isinstance(settings, Mapping):
            return settings.get(key, default)
        get = getattr(settings, "get", None)
        if callable(get):
            return get(key, default)
    except Exception:
        return default
    return default


def _as_bool(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _as_float(value: Any) -> float | None:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _as_str_list(value: Any) -> tuple[str, ...]:
    if isinstance(value, str):
        text = value.strip()
        if text.startswith("["):
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, list):
                return tuple(str(item) for item in parsed if str(item).strip())
        return (text,) if text else ()
    if isinstance(value, Sequence):
        return tuple(str(item) for item in value if str(item).strip())
    return ()
