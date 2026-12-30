"""Opt-in remote access to LoomStroke MCP, authorized with OAuth 2.1.

The remote listener is separate from the local Live HTTP transport: it binds to
``127.0.0.1`` on its own port and is reached through a tunnel the user runs
(e.g. Tailscale Funnel). It never accepts the local session token or the
loopback exemption. See ``docs/dev/plan/future/Feature/mcp/remote_oauth_spec.md``.
"""

from .audit_log import RemoteAuditLog
from .config import RemoteServerConfig
from .oauth_store import OAuthStore
from .pairing import PairingRegistry
from .policy import RemoteSafetyPolicy
from .server import ConsentRequest, RemoteMcpServer

__all__ = [
    "ConsentRequest",
    "OAuthStore",
    "PairingRegistry",
    "RemoteAuditLog",
    "RemoteMcpServer",
    "RemoteSafetyPolicy",
    "RemoteServerConfig",
]
