"""Configuration of the remote MCP listener."""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlsplit

from ..types import McpStructuredError, ReasonCode

DEFAULT_REMOTE_PORT = 37646


@dataclass(frozen=True)
class RemoteServerConfig:
    """Values that do not change while the listener runs.

    ``public_base_url`` is the HTTPS origin the tunnel publishes, for example
    ``https://host.tailnet.ts.net:8443``. It becomes the OAuth issuer, and
    ``<public_base_url>/mcp`` becomes the protected resource.
    """

    public_base_url: str
    host: str = "127.0.0.1"
    port: int = DEFAULT_REMOTE_PORT
    allow_dynamic_registration: bool = False
    access_token_ttl: float = 3600.0
    refresh_token_ttl: float = 30 * 24 * 3600.0
    authorization_code_ttl: float = 60.0
    pairing_ttl: float = 300.0
    consent_timeout: float = 120.0
    pending_authorization_ttl: float = 600.0
    # Gemini keeps an MCP session id per conversation and reuses it hours later
    # and does not re-initialize right after a 404 (M5), so sessions outlive a
    # long idle gap. At max_sessions the client's least recently used one goes.
    session_idle_ttl: float = 24 * 3600.0
    max_sessions: int = 128
    max_clients: int = 20
    unapproved_client_ttl: float = 600.0
    oauth_requests_per_minute: int = 60
    # Folders remote clients may read and write. Separate from the local MCP
    # roots and empty by default (D4): no file access until the user adds one.
    roots: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "roots", tuple(str(root) for root in self.roots))
        parts = urlsplit(self.public_base_url)
        if (
            parts.scheme != "https"
            or not parts.hostname
            or parts.path not in {"", "/"}
            or parts.query
            or parts.fragment
            or parts.username
            or parts.password
        ):
            raise McpStructuredError(
                ReasonCode.INVALID_ARGUMENT,
                "The public base URL must be an https origin without a path.",
                details={"setting": "public_base_url"},
            )
        object.__setattr__(self, "public_base_url", self.public_base_url.rstrip("/"))

    @property
    def issuer(self) -> str:
        return self.public_base_url

    @property
    def resource(self) -> str:
        return f"{self.public_base_url}/mcp"

    @property
    def protected_resource_metadata_url(self) -> str:
        return f"{self.public_base_url}/.well-known/oauth-protected-resource"
