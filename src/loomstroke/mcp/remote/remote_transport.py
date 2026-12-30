"""The ``/mcp`` endpoint of the remote listener, authorized by OAuth access tokens.

Differences from the local ``StreamableHttpTransport``:

- Only OAuth access tokens are accepted. There is no session-token path and no
  loopback exemption: behind a tunnel every request looks like loopback.
- ``Origin`` is not checked (remote clients call from their servers); the
  bearer token is the only credential.
- Missing or bad tokens get ``401`` with ``WWW-Authenticate`` pointing at the
  protected resource metadata, so clients can start or refresh OAuth.
- Sessions are bound to the client and token family that created them, expire
  when idle, and are dropped as soon as that client or family is revoked.
- Every request runs under a ``SafetyOverride`` so local roots and
  confirmation settings never apply to remote calls.
- Each request is checked against the token's scopes before it reaches the
  router, ``tools/list`` shows only the tools those scopes allow, and every
  request is written to the remote audit log.
"""

from __future__ import annotations

import json
import secrets
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from aiohttp import web

from ..protocol import McpProtocolRouter
from ..safety import SafetyOverride, safety_override
from ..types import (
    JSON_RPC_VERSION,
    SUPPORTED_PROTOCOL_VERSIONS,
    McpStructuredError,
    ReasonCode,
)
from .audit_log import RemoteAuditLog
from .authorization import decide, filter_tools_list
from .config import RemoteServerConfig
from .oauth_store import AccessGrant, OAuthStore
from .scopes import format_scope

OverrideFactory = Callable[[AccessGrant], SafetyOverride]


def strict_override(_grant: AccessGrant) -> SafetyOverride:
    """Default until M3: no file roots, and every confirmable operation is denied."""
    return SafetyOverride(
        roots=(),
        requires_confirmation=lambda _operation: True,
        confirmation_callback=None,
        skip_hard_confirmations=False,
    )


@dataclass
class _Session:
    router: McpProtocolRouter
    client_id: str
    family_id: str
    last_used: float = field(default=0.0)


class RemoteMcpEndpoint:
    def __init__(
        self,
        service: Any,
        store: OAuthStore,
        config: RemoteServerConfig,
        *,
        override_factory: OverrideFactory = strict_override,
        audit_log: RemoteAuditLog | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._service = service
        self._store = store
        self._config = config
        self._override_factory = override_factory
        self._audit = audit_log or RemoteAuditLog(None)
        self._clock = clock
        self._sessions: dict[str, _Session] = {}
        store.add_revocation_listener(self._on_revoked)

    @property
    def session_count(self) -> int:
        return len(self._sessions)

    def add_routes(self, app: web.Application) -> None:
        # add_get also answers HEAD, which clients send before OAuth discovery.
        app.router.add_get("/mcp", self._handle_get)
        app.router.add_post("/mcp", self._handle_post)
        app.router.add_delete("/mcp", self._handle_delete)

    def drop_all_sessions(self) -> None:
        self._sessions.clear()

    # -- handlers ------------------------------------------------------------

    async def _handle_get(self, request: web.Request) -> web.StreamResponse:
        grant = self._authenticate(request)
        if isinstance(grant, web.Response):
            return grant
        # No server-initiated stream; clients continue with POST.
        return web.Response(status=405, headers={"Allow": "POST, DELETE"})

    async def _handle_delete(self, request: web.Request) -> web.StreamResponse:
        grant = self._authenticate(request)
        if isinstance(grant, web.Response):
            return grant
        session_id = request.headers.get("Mcp-Session-Id", "")
        session = self._sessions.get(session_id)
        if session is None or not _owned_by(session, grant):
            return _error_response(McpStructuredError(ReasonCode.NOT_FOUND, "Unknown session."))
        del self._sessions[session_id]
        return web.Response(status=204)

    async def _handle_post(self, request: web.Request) -> web.StreamResponse:
        grant = self._authenticate(request)
        if isinstance(grant, web.Response):
            return grant
        started = time.perf_counter()
        payload: Mapping[str, Any] = {}
        try:
            _validate_protocol_version(request)
            payload = await _read_payload(request)
            response, outcome, reason = await self._dispatch(request, payload, grant)
        except McpStructuredError as exc:
            response, outcome, reason = _error_response(exc), "error", exc.reason_code
        self._record(grant, payload, outcome, reason, started)
        return response

    async def _dispatch(
        self, request: web.Request, payload: dict[str, Any], grant: AccessGrant
    ) -> tuple[web.StreamResponse, str, str | None]:
        decision = decide(payload, grant.scopes)
        if not decision.allowed:
            return self._refuse(payload, grant, decision.required_scope, decision.unknown)
        self._expire_idle_sessions()
        session_id = request.headers.get("Mcp-Session-Id", "")
        creating = payload.get("method") == "initialize" and not session_id
        if creating:
            if len(self._sessions) >= self._config.max_sessions:
                self._evict_oldest_session_of(grant)
            if len(self._sessions) >= self._config.max_sessions:
                return (
                    web.Response(status=503, text="MCP session limit reached."),
                    "error",
                    "session_limit",
                )
            session = _Session(McpProtocolRouter(self._service), grant.client_id, grant.family_id)
        else:
            session = self._session_for(session_id, grant)
        session.last_used = self._clock()
        with safety_override(self._override_factory(grant)):
            response = await session.router.handle_json(payload)
        if response is None:
            return web.Response(status=202), "ok", None
        if payload.get("method") == "tools/list":
            response = filter_tools_list(response, grant.scopes)
        headers = {"MCP-Protocol-Version": session.router.protocol_version}
        if creating and "result" in response:
            new_id = secrets.token_urlsafe(32)
            self._sessions[new_id] = session
            headers["Mcp-Session-Id"] = new_id
        outcome, reason = _outcome_of(response)
        return web.json_response(response, headers=headers), outcome, reason

    def _refuse(
        self,
        payload: Mapping[str, Any],
        grant: AccessGrant,
        scope: str | None,
        unknown: bool,
    ) -> tuple[web.StreamResponse, str, str | None]:
        if "id" not in payload:
            # Unclassified notifications are dropped; they have no reply.
            return web.Response(status=202), "ignored", "unclassified_notification"
        if unknown or scope is None:
            # A JSON-RPC error with HTTP 200: a 404 would tell the client
            # that its session has ended.
            error = McpStructuredError(
                ReasonCode.NOT_FOUND,
                "Method or tool not available to remote clients.",
                code=-32601,
            )
            body = {"jsonrpc": JSON_RPC_VERSION, "id": payload.get("id"), "error": error.to_error()}
            return web.json_response(body), "denied", "not_available"
        error = McpStructuredError(
            ReasonCode.PERMISSION_DENIED,
            "The access token does not carry the scope this request needs.",
            details={"requiredScope": scope},
        )
        challenge = (
            f'Bearer error="insufficient_scope", '
            f'scope="{format_scope(grant.scopes | {scope})}", '
            f'resource_metadata="{self._config.protected_resource_metadata_url}"'
        )
        body = {"jsonrpc": JSON_RPC_VERSION, "id": payload.get("id"), "error": error.to_error()}
        return (
            web.json_response(body, status=403, headers={"WWW-Authenticate": challenge}),
            "denied",
            "insufficient_scope",
        )

    def _record(
        self,
        grant: AccessGrant,
        payload: Mapping[str, Any],
        outcome: str,
        reason: str | None,
        started: float,
    ) -> None:
        method = payload.get("method")
        params = payload.get("params")
        tool = None
        if method == "tools/call" and isinstance(params, Mapping):
            tool = params.get("name")
        client = self._store.client(grant.client_id) or {}
        self._audit.record(
            client_id=grant.client_id,
            client_name=client.get("name"),
            method=method[:100] if isinstance(method, str) else None,
            tool=tool[:100] if isinstance(tool, str) else None,
            outcome=outcome,
            reason=reason,
            duration_ms=round((time.perf_counter() - started) * 1000, 1),
        )

    # -- helpers ---------------------------------------------------------------

    def _authenticate(self, request: web.Request) -> AccessGrant | web.Response:
        header = request.headers.get("Authorization", "")
        if not header:
            return self._unauthorized(None)
        scheme, _, token = header.partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            return self._unauthorized("invalid_request")
        grant = self._store.validate_access_token(token.strip())
        if grant is None:
            return self._unauthorized("invalid_token")
        return grant

    def _unauthorized(self, error: str | None) -> web.Response:
        challenge = f'Bearer resource_metadata="{self._config.protected_resource_metadata_url}"'
        if error:
            challenge += f', error="{error}"'
        return web.json_response(
            {"error": error or "unauthorized"},
            status=401,
            headers={"WWW-Authenticate": challenge},
        )

    def _session_for(self, session_id: str, grant: AccessGrant) -> _Session:
        if not session_id:
            raise McpStructuredError(
                ReasonCode.INVALID_ARGUMENT, "Mcp-Session-Id is required after initialize."
            )
        session = self._sessions.get(session_id)
        if session is None or not _owned_by(session, grant):
            # Another client's session id is indistinguishable from an unknown one.
            raise McpStructuredError(ReasonCode.NOT_FOUND, "MCP session expired or unknown.")
        return session

    def _expire_idle_sessions(self) -> None:
        cutoff = self._clock() - self._config.session_idle_ttl
        for key in [key for key, value in self._sessions.items() if value.last_used < cutoff]:
            del self._sessions[key]

    def _evict_oldest_session_of(self, grant: AccessGrant) -> None:
        # Only the caller's own sessions, so one client cannot end another's.
        own = [
            (value.last_used, key)
            for key, value in self._sessions.items()
            if _owned_by(value, grant)
        ]
        if own:
            del self._sessions[min(own)[1]]

    def _on_revoked(self, client_id: str, family_id: str | None) -> None:
        for key in [
            key
            for key, value in self._sessions.items()
            if value.client_id == client_id and (family_id is None or value.family_id == family_id)
        ]:
            del self._sessions[key]


def _outcome_of(response: Mapping[str, Any]) -> tuple[str, str | None]:
    error = response.get("error")
    if isinstance(error, Mapping):
        data = error.get("data")
        reason = data.get("reason_code") if isinstance(data, Mapping) else None
        return "error", str(reason) if reason else str(error.get("code"))
    result = response.get("result")
    if isinstance(result, Mapping) and result.get("isError"):
        return "tool_error", None
    return "ok", None


def _owned_by(session: _Session, grant: AccessGrant) -> bool:
    return session.client_id == grant.client_id and session.family_id == grant.family_id


def _validate_protocol_version(request: web.Request) -> None:
    version = request.headers.get("MCP-Protocol-Version")
    if version is not None and version not in SUPPORTED_PROTOCOL_VERSIONS:
        raise McpStructuredError(
            ReasonCode.INVALID_ARGUMENT,
            "Unsupported MCP-Protocol-Version.",
            details={"supported": list(SUPPORTED_PROTOCOL_VERSIONS)},
        )


async def _read_payload(request: web.Request) -> dict[str, Any]:
    try:
        payload = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise McpStructuredError(
            ReasonCode.INVALID_ARGUMENT, "Invalid JSON-RPC payload.", code=-32700
        ) from exc
    if not isinstance(payload, dict):
        raise McpStructuredError(
            ReasonCode.INVALID_ARGUMENT, "HTTP requires a single JSON-RPC object.", code=-32600
        )
    return payload


def _error_response(error: McpStructuredError) -> web.Response:
    status = 400
    if error.reason_code == ReasonCode.PERMISSION_DENIED.value:
        status = 403
    elif error.reason_code == ReasonCode.NOT_FOUND.value:
        status = 404
    return web.json_response(
        {"jsonrpc": JSON_RPC_VERSION, "id": None, "error": error.to_error()},
        status=status,
    )
