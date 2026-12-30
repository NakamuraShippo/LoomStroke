"""OAuth 2.1 authorization server and assembly of the remote MCP listener.

Authorization flow (see remote_oauth_spec.md):

1. ``GET /oauth/authorize`` validates the request and shows a page asking for
   the pairing code displayed in LoomStroke.
2. The page posts the code to ``/oauth/authorize/pair``. On success the desktop
   app is asked for consent in the background.
3. The page polls ``/oauth/authorize/status``. Once consent is decided it
   navigates to ``/oauth/authorize/continue``, which answers with an HTTP 302
   to the redirect URL (with ``code`` or ``error``). The browser never holds an
   HTTP request open while the user decides, and the client receives the
   authorization response as a server redirect, as in the M0 trial that worked.

The authorization response carries no ``iss`` parameter: in the M0 trial
Gemini did not exchange the code when ``iss`` and a ``form-action`` CSP were
present (which of the two was the cause is not yet known). In the M5 trial
Gemini did not exchange the code either when the page navigated to the redirect
itself with ``Referrer-Policy: no-referrer``; the pages now send only the origin
as the referrer (``strict-origin``).
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import html
import ipaddress
import logging
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, NoReturn
from urllib.parse import unquote_plus, urlencode, urlsplit

from aiohttp import web

from ..safety import McpSafetyPolicy, validate_local_bind_host
from .audit_log import RemoteAuditLog
from .authorize_assets import ASSETS, authorize_language, render_authorize_page
from .config import RemoteServerConfig
from .oauth_store import OAuthError, OAuthStore
from .pairing import PairingRegistry
from .policy import RemoteSafetyPolicy
from .rate_limit import SlidingWindowLimiter
from .remote_transport import OverrideFactory, RemoteMcpEndpoint, strict_override
from .scopes import SUPPORTED_SCOPES, format_scope, parse_scope

logger = logging.getLogger(__name__)

_TOKEN_AUTH_METHODS = ("client_secret_post", "client_secret_basic")
_PAGE_CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
    "img-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)


def _default_override_factory(
    service: Any, store: OAuthStore, config: RemoteServerConfig
) -> OverrideFactory:
    local = getattr(service, "safety", None)
    if not isinstance(local, McpSafetyPolicy):
        return strict_override

    def client_name(client_id: str) -> str:
        record = store.client(client_id) or {}
        return str(record.get("name") or client_id)

    return RemoteSafetyPolicy(local, config.roots, client_name)


@dataclass(frozen=True)
class ConsentRequest:
    client_id: str
    client_name: str
    redirect_host: str
    requested_scopes: frozenset[str]
    dynamic: bool


ConsentCallback = Callable[[ConsentRequest], Awaitable[frozenset[str] | None]]
"""Returns the granted scopes (a subset of the requested ones), or None to deny."""


@dataclass
class _PendingAuthorization:
    client_id: str
    redirect_uri: str
    state: str | None
    code_challenge: str
    scopes: frozenset[str]
    resource: str | None
    created_at: float
    status: str = "awaiting_pairing"  # -> awaiting_consent -> done
    redirect_url: str | None = None


class RemoteMcpServer:
    def __init__(
        self,
        config: RemoteServerConfig,
        service: Any,
        store: OAuthStore,
        *,
        pairing: PairingRegistry | None = None,
        consent_callback: ConsentCallback | None = None,
        override_factory: OverrideFactory | None = None,
        audit_log: RemoteAuditLog | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config
        self.store = store
        self.pairing = pairing or PairingRegistry(ttl=config.pairing_ttl, clock=clock)
        self._consent_callback = consent_callback
        self._clock = clock
        self._limiter = SlidingWindowLimiter(config.oauth_requests_per_minute, 60.0, clock=clock)
        self._pending: dict[str, _PendingAuthorization] = {}
        self._consent_tasks: set[asyncio.Task[None]] = set()
        if override_factory is None:
            override_factory = _default_override_factory(service, store, config)
        self.audit_log = audit_log or RemoteAuditLog(None)
        self.endpoint = RemoteMcpEndpoint(
            service,
            store,
            config,
            override_factory=override_factory,
            audit_log=self.audit_log,
            clock=clock,
        )
        self._runner: web.AppRunner | None = None
        self.host = validate_local_bind_host(config.host)
        self.port = int(config.port)

    # -- lifecycle -------------------------------------------------------------

    def build_app(self) -> web.Application:
        app = web.Application(client_max_size=64 * 1024)
        router = app.router
        for path in (
            "/.well-known/oauth-protected-resource",
            "/.well-known/oauth-protected-resource/mcp",
        ):
            router.add_get(path, self._protected_resource_metadata)
        for path in (
            "/.well-known/oauth-authorization-server",
            "/.well-known/oauth-authorization-server/mcp",
        ):
            router.add_get(path, self._authorization_server_metadata)
        router.add_post("/oauth/register", self._register)
        router.add_get("/oauth/authorize", self._authorize_page)
        router.add_get("/oauth/authorize.js", self._static("authorize.js", "text/javascript"))
        router.add_get("/oauth/authorize.css", self._static("authorize.css", "text/css"))
        router.add_post("/oauth/authorize/pair", self._authorize_pair)
        router.add_get("/oauth/authorize/status", self._authorize_status)
        router.add_get("/oauth/authorize/continue", self._authorize_continue)
        router.add_post("/oauth/token", self._token)
        router.add_post("/oauth/revoke", self._revoke)
        self.endpoint.add_routes(app)
        return app

    async def start(self) -> None:
        if self._runner is not None:
            return
        runner = web.AppRunner(self.build_app())
        await runner.setup()
        site = web.TCPSite(runner, self.host, self.port)
        try:
            await site.start()
        except BaseException:
            await runner.cleanup()
            raise
        server = getattr(site, "_server", None)
        sockets = getattr(server, "sockets", None) or ()
        if sockets:
            self.port = int(sockets[0].getsockname()[1])
        self._runner = runner

    async def stop(self) -> None:
        for task in list(self._consent_tasks):
            task.cancel()
        for task in list(self._consent_tasks):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._consent_tasks.clear()
        self._pending.clear()
        self.endpoint.drop_all_sessions()
        runner, self._runner = self._runner, None
        if runner is not None:
            await runner.cleanup()

    # -- metadata --------------------------------------------------------------

    async def _protected_resource_metadata(self, _request: web.Request) -> web.Response:
        return web.json_response(
            {
                "resource": self.config.resource,
                "authorization_servers": [self.config.issuer],
                "scopes_supported": list(SUPPORTED_SCOPES),
                "bearer_methods_supported": ["header"],
                "resource_name": "LoomStroke",
            }
        )

    async def _authorization_server_metadata(self, _request: web.Request) -> web.Response:
        issuer = self.config.issuer
        metadata: dict[str, Any] = {
            "issuer": issuer,
            "authorization_endpoint": f"{issuer}/oauth/authorize",
            "token_endpoint": f"{issuer}/oauth/token",
            "revocation_endpoint": f"{issuer}/oauth/revoke",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": list(_TOKEN_AUTH_METHODS),
            "revocation_endpoint_auth_methods_supported": list(_TOKEN_AUTH_METHODS),
            "scopes_supported": list(SUPPORTED_SCOPES),
        }
        if self.config.allow_dynamic_registration:
            metadata["registration_endpoint"] = f"{issuer}/oauth/register"
        return web.json_response(metadata)

    # -- dynamic client registration (RFC 7591) --------------------------------

    async def _register(self, request: web.Request) -> web.Response:
        if not self.config.allow_dynamic_registration:
            return web.Response(status=404)
        if not self._limiter.allow():
            return _too_many()
        self.store.purge_unapproved(self.config.unapproved_client_ttl)
        if self.store.client_count() >= self.config.max_clients:
            return _registration_error("invalid_client_metadata", "Too many registered clients.")
        try:
            body = await request.json()
        except ValueError:
            body = None
        try:
            redirect_uris, method, grant_types = _validate_registration(body)
        except OAuthError as exc:
            return _registration_error(exc.error, exc.description)
        name = body.get("client_name")  # type: ignore[union-attr]
        client_id, client_secret = self.store.register_client(
            name if isinstance(name, str) else "Unnamed client",
            list(redirect_uris),
            dynamic=True,
        )
        return web.json_response(
            {
                "client_id": client_id,
                "client_secret": client_secret,
                "client_secret_expires_at": 0,
                "client_id_issued_at": int(time.time()),
                "redirect_uris": list(redirect_uris),
                "token_endpoint_auth_method": method,
                "grant_types": list(grant_types),
                "response_types": ["code"],
                "client_name": self.store.client(client_id)["name"],  # type: ignore[index]
            },
            status=201,
            headers=_NO_STORE,
        )

    # -- authorization -----------------------------------------------------------

    async def _authorize_page(self, request: web.Request) -> web.Response:
        if not self._limiter.allow():
            return _too_many()
        query = request.query
        client_id = query.get("client_id", "")
        client = self.store.client(client_id)
        if client is None:
            return _page_error("Unknown client.")
        redirect_uri = query.get("redirect_uri", "")
        if not self._redirect_allowed(client, redirect_uri):
            # Never redirect to an unverified URI (RFC 6749 4.1.2.1).
            return _page_error("The redirect URI is not registered for this client.")
        state = query.get("state")
        if query.get("response_type") != "code":
            _redirect_error(redirect_uri, state, "unsupported_response_type")
        challenge = query.get("code_challenge", "")
        if query.get("code_challenge_method") != "S256" or not 43 <= len(challenge) <= 128:
            _redirect_error(redirect_uri, state, "invalid_request", "PKCE S256 is required.")
        scopes = parse_scope(query.get("scope"))
        if scopes is None:
            _redirect_error(redirect_uri, state, "invalid_scope")
        resource = query.get("resource")
        if resource is not None and resource != self.config.resource:
            _redirect_error(redirect_uri, state, "invalid_target")
        self._expire_pending()
        request_id = secrets.token_urlsafe(24)
        self._pending[request_id] = _PendingAuthorization(
            client_id=client_id,
            redirect_uri=redirect_uri,
            state=state,
            code_challenge=challenge,
            scopes=scopes,
            resource=resource,
            created_at=self._clock(),
        )
        language = authorize_language(request.headers.get("Accept-Language"))
        page = render_authorize_page(request_id, language)
        return web.Response(text=page, content_type="text/html", headers=_page_headers())

    async def _authorize_pair(self, request: web.Request) -> web.Response:
        if not self._limiter.allow():
            return _too_many()
        try:
            body = await request.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            return web.json_response({"status": "invalid"}, status=400, headers=_NO_STORE)
        pending = self._pending.get(str(body.get("request_id", "")))
        if pending is None or pending.status != "awaiting_pairing":
            return web.json_response({"status": "expired"}, status=404, headers=_NO_STORE)
        if not self.pairing.verify(str(body.get("code", ""))):
            return web.json_response({"status": "wrong_code"}, status=403, headers=_NO_STORE)
        pending.status = "awaiting_consent"
        task = asyncio.create_task(self._decide(pending))
        self._consent_tasks.add(task)
        task.add_done_callback(self._consent_tasks.discard)
        return web.json_response({"status": "awaiting_consent"}, headers=_NO_STORE)

    async def _authorize_status(self, request: web.Request) -> web.Response:
        pending = self._pending.get(request.query.get("request_id", ""))
        if pending is None:
            return web.json_response({"status": "expired"}, status=404, headers=_NO_STORE)
        if pending.status != "done":
            return web.json_response({"status": pending.status}, headers=_NO_STORE)
        return web.json_response({"status": "done"}, headers=_NO_STORE)

    async def _authorize_continue(self, request: web.Request) -> web.Response:
        pending = self._pending.get(request.query.get("request_id", ""))
        if pending is None or pending.status != "done" or not pending.redirect_url:
            return _page_error("This authorization request has expired. Start again.")
        # One-shot: the redirect (which may carry a code) is handed out once.
        self._pending = {key: value for key, value in self._pending.items() if value is not pending}
        raise web.HTTPFound(pending.redirect_url, headers=_page_headers())

    async def _decide(self, pending: _PendingAuthorization) -> None:
        client = self.store.client(pending.client_id) or {}
        granted: frozenset[str] | None = None
        if self._consent_callback is not None:
            consent = ConsentRequest(
                client_id=pending.client_id,
                client_name=str(client.get("name", "")),
                redirect_host=urlsplit(pending.redirect_uri).hostname or "",
                requested_scopes=pending.scopes,
                dynamic=bool(client.get("dynamic")),
            )
            try:
                granted = await asyncio.wait_for(
                    self._consent_callback(consent), timeout=self.config.consent_timeout
                )
            except TimeoutError:
                granted = None
            except Exception:
                logger.warning("Remote MCP consent failed", exc_info=True)
                granted = None
        granted = frozenset(granted or ()) & pending.scopes
        if not granted:
            pending.redirect_url = _with_query(
                pending.redirect_uri, {"error": "access_denied", "state": pending.state}
            )
        else:
            self.store.approve_client(pending.client_id, pending.redirect_uri, granted)
            code = self.store.issue_code(
                client_id=pending.client_id,
                redirect_uri=pending.redirect_uri,
                code_challenge=pending.code_challenge,
                scopes=granted,
                resource=pending.resource,
            )
            pending.redirect_url = _with_query(
                pending.redirect_uri, {"code": code, "state": pending.state}
            )
        pending.status = "done"

    def _redirect_allowed(self, client: dict[str, Any], redirect_uri: str) -> bool:
        registered = client.get("redirect_uris") or []
        if registered:
            return redirect_uri in registered
        # A pre-registered client has none yet; the first consent pins it.
        return is_safe_redirect_uri(redirect_uri)

    def _expire_pending(self) -> None:
        cutoff = self._clock() - self.config.pending_authorization_ttl
        self._pending = {
            key: value for key, value in self._pending.items() if value.created_at >= cutoff
        }

    # -- token and revocation ------------------------------------------------------

    async def _token(self, request: web.Request) -> web.Response:
        if not self._limiter.allow():
            return _too_many()
        form = await request.post()
        try:
            client_id = self._authenticate_client(request, form)
            grant_type = form.get("grant_type")
            resource = _optional_text(form.get("resource"))
            if resource is not None and resource != self.config.resource:
                raise OAuthError("invalid_target", "resource does not match.")
            if grant_type == "authorization_code":
                tokens = self.store.exchange_code(
                    client_id=client_id,
                    code=str(form.get("code", "")),
                    redirect_uri=str(form.get("redirect_uri", "")),
                    code_verifier=str(form.get("code_verifier", "")),
                    resource=resource,
                )
            elif grant_type == "refresh_token":
                tokens = self.store.refresh(
                    client_id=client_id, refresh_token=str(form.get("refresh_token", ""))
                )
            else:
                raise OAuthError("unsupported_grant_type")
        except OAuthError as exc:
            return _oauth_error(exc)
        return web.json_response(
            {
                "access_token": tokens.access_token,
                "token_type": "Bearer",
                "expires_in": tokens.expires_in,
                "refresh_token": tokens.refresh_token,
                "scope": format_scope(tokens.scopes),
            },
            headers=_NO_STORE,
        )

    async def _revoke(self, request: web.Request) -> web.Response:
        if not self._limiter.allow():
            return _too_many()
        form = await request.post()
        try:
            client_id = self._authenticate_client(request, form)
        except OAuthError as exc:
            return _oauth_error(exc)
        token = str(form.get("token", ""))
        if token:
            self.store.revoke_token(client_id=client_id, token=token)
        return web.Response(status=200, headers=_NO_STORE)

    def _authenticate_client(self, request: web.Request, form: Any) -> str:
        header = request.headers.get("Authorization", "")
        if header.lower().startswith("basic "):
            try:
                decoded = base64.b64decode(header[6:].strip(), validate=True).decode("utf-8")
            except (binascii.Error, UnicodeDecodeError):
                raise OAuthError("invalid_client", status=401) from None
            raw_id, _, raw_secret = decoded.partition(":")
            client_id, client_secret = unquote_plus(raw_id), unquote_plus(raw_secret)
        else:
            client_id = str(form.get("client_id", ""))
            client_secret = str(form.get("client_secret", ""))
        self.store.authenticate_client(client_id, client_secret)
        return client_id

    # -- static assets -------------------------------------------------------------

    @staticmethod
    def _static(name: str, content_type: str) -> Callable[[web.Request], Awaitable[web.Response]]:
        async def handler(_request: web.Request) -> web.Response:
            return web.Response(
                text=_read_asset(name),
                content_type=content_type,
                headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"},
            )

        return handler


# -- helpers -------------------------------------------------------------------------

_NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}


def is_safe_redirect_uri(uri: str) -> bool:
    """Public https URL: no loopback, private, link-local, or bare-IP hosts."""
    try:
        parts = urlsplit(uri)
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or not host or parts.fragment or parts.username:
        return False
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        return False
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return "." in host
    return False


def _validate_registration(body: Any) -> tuple[list[str], str, list[str]]:
    """Check RFC 7591 client metadata; raise OAuthError describing the problem."""
    if not isinstance(body, dict):
        raise OAuthError("invalid_client_metadata", "Body must be a JSON object.")
    redirect_uris = body.get("redirect_uris")
    if (
        not isinstance(redirect_uris, list)
        or not redirect_uris
        or len(redirect_uris) > 10
        or not all(isinstance(uri, str) and is_safe_redirect_uri(uri) for uri in redirect_uris)
    ):
        raise OAuthError("invalid_redirect_uri", "redirect_uris must be public https URLs.")
    method = body.get("token_endpoint_auth_method", "client_secret_basic")
    if method not in _TOKEN_AUTH_METHODS:
        raise OAuthError("invalid_client_metadata", "Only confidential clients are supported.")
    grant_types = body.get("grant_types", ["authorization_code"])
    if not isinstance(grant_types, list) or not set(grant_types) <= {
        "authorization_code",
        "refresh_token",
    }:
        raise OAuthError("invalid_client_metadata", "Unsupported grant_types.")
    return list(redirect_uris), str(method), list(grant_types)


def _with_query(uri: str, params: dict[str, str | None]) -> str:
    query = urlencode({key: value for key, value in params.items() if value is not None})
    return f"{uri}{'&' if '?' in uri else '?'}{query}"


def _redirect_error(
    redirect_uri: str, state: str | None, error: str, description: str = ""
) -> NoReturn:
    params = {"error": error, "error_description": description or None, "state": state}
    raise web.HTTPFound(_with_query(redirect_uri, params))


def _page_headers() -> dict[str, str]:
    return {
        "Content-Security-Policy": _PAGE_CSP,
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "strict-origin",
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    }


def _page_error(message: str) -> web.Response:
    page = _read_asset("authorize_error.html").replace("{{MESSAGE}}", html.escape(message))
    return web.Response(text=page, status=400, content_type="text/html", headers=_page_headers())


def _oauth_error(error: OAuthError) -> web.Response:
    body = {"error": error.error}
    if error.description:
        body["error_description"] = error.description
    return web.json_response(body, status=error.status, headers=_NO_STORE)


def _registration_error(error: str, description: str) -> web.Response:
    return web.json_response(
        {"error": error, "error_description": description}, status=400, headers=_NO_STORE
    )


def _too_many() -> web.Response:
    return web.json_response(
        {"error": "temporarily_unavailable", "error_description": "Too many requests."},
        status=429,
        headers={"Retry-After": "60", **_NO_STORE},
    )


def _optional_text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _read_asset(name: str) -> str:
    return ASSETS[name]
