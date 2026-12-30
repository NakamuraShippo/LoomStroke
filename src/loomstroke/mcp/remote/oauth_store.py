"""Clients, authorization codes, and tokens of the remote MCP listener.

Persistence: clients, refresh tokens and live access tokens are written to
one JSON file, and secrets in it are HMAC digests (see ``hashing``).
Authorization codes stay in memory.

Access tokens are persisted because Gemini does not refresh after a ``401``
(M5 trial, 2026-12-08): a restart of LoomStroke would otherwise break the
connection until the user links the connector again. In memory they are keyed
by a plain SHA-256 digest; the HMAC digest on disk is consulted only when the
memory has no entry (the first call after a restart), then promoted.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from loomstroke.plugins.ai_effect._atomic_io import atomic_write_json

from ..types import McpStructuredError, ReasonCode
from .hashing import Pepper, plain_digest

_FORMAT_VERSION = 1

RevocationListener = Callable[[str, str | None], None]
"""Called with (client_id, family_id or None for every family of the client)."""


class OAuthError(Exception):
    """An OAuth error response (RFC 6749 section 5.2)."""

    def __init__(self, error: str, description: str = "", *, status: int = 400) -> None:
        super().__init__(description or error)
        self.error = error
        self.description = description
        self.status = status


@dataclass(frozen=True)
class AccessGrant:
    client_id: str
    family_id: str
    scopes: frozenset[str]


@dataclass(frozen=True)
class TokenSet:
    access_token: str
    refresh_token: str
    expires_in: int
    scopes: frozenset[str]


@dataclass
class _AuthorizationCode:
    client_id: str
    redirect_uri: str
    code_challenge: str
    scopes: frozenset[str]
    resource: str | None
    expires_at: float
    used: bool = False
    family_id: str | None = None


@dataclass
class _AccessToken:
    grant: AccessGrant
    expires_at: float


class OAuthStore:
    def __init__(
        self,
        path: Path | None,
        pepper: Pepper,
        *,
        access_token_ttl: float = 3600.0,
        refresh_token_ttl: float = 30 * 24 * 3600.0,
        authorization_code_ttl: float = 60.0,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._path = path
        self._pepper = pepper
        self._access_ttl = float(access_token_ttl)
        self._refresh_ttl = float(refresh_token_ttl)
        self._code_ttl = float(authorization_code_ttl)
        self._clock = clock
        self._lock = threading.RLock()
        self._clients: dict[str, dict[str, Any]] = {}
        self._refresh: dict[str, dict[str, Any]] = {}
        self._codes: dict[str, _AuthorizationCode] = {}
        self._access: dict[str, _AccessToken] = {}
        self._stored_access: dict[str, dict[str, Any]] = {}
        self._listeners: list[RevocationListener] = []
        self._load()

    # -- persistence -------------------------------------------------------

    def _load(self) -> None:
        if self._path is None or not self._path.exists():
            return
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            # Fail closed: a damaged file must not silently drop revocations.
            raise McpStructuredError(
                ReasonCode.CAPABILITY_UNAVAILABLE,
                "The remote MCP client store could not be read.",
                details={"error": exc.__class__.__name__},
            ) from None
        if not isinstance(data, dict) or data.get("version") != _FORMAT_VERSION:
            raise McpStructuredError(
                ReasonCode.CAPABILITY_UNAVAILABLE,
                "The remote MCP client store has an unsupported format.",
            )
        clients = data.get("clients", {})
        refresh = data.get("refresh_tokens", {})
        stored_access = data.get("access_tokens", {})
        self._clients = clients if isinstance(clients, dict) else {}
        self._refresh = refresh if isinstance(refresh, dict) else {}
        self._stored_access = stored_access if isinstance(stored_access, dict) else {}

    def _save(self) -> None:
        if self._path is None:
            return
        now = self._clock()
        self._refresh = {
            key: value
            for key, value in self._refresh.items()
            if float(value.get("expires_at", 0)) > now and value.get("client_id") in self._clients
        }
        self._stored_access = {
            key: value
            for key, value in self._stored_access.items()
            if float(value.get("expires_at", 0)) > now and value.get("client_id") in self._clients
        }
        atomic_write_json(
            self._path,
            {
                "version": _FORMAT_VERSION,
                "clients": self._clients,
                "refresh_tokens": self._refresh,
                "access_tokens": self._stored_access,
            },
        )

    # -- revocation listeners ----------------------------------------------

    def add_revocation_listener(self, listener: RevocationListener) -> None:
        with self._lock:
            self._listeners.append(listener)

    def _notify(self, client_id: str, family_id: str | None) -> None:
        for listener in list(self._listeners):
            listener(client_id, family_id)

    # -- clients -----------------------------------------------------------

    def register_client(
        self,
        name: str,
        redirect_uris: list[str],
        *,
        dynamic: bool,
    ) -> tuple[str, str]:
        client_id = "lsr-" + secrets.token_urlsafe(16)
        client_secret = secrets.token_urlsafe(32)
        with self._lock:
            self._clients[client_id] = {
                "name": str(name)[:100] or "Unnamed client",
                "secret_digest": self._pepper.digest(client_secret),
                "redirect_uris": list(redirect_uris),
                "dynamic": bool(dynamic),
                "approved": False,
                "scopes": [],
                "created_at": self._clock(),
                "last_used_at": None,
            }
            self._save()
        return client_id, client_secret

    def client(self, client_id: str) -> dict[str, Any] | None:
        with self._lock:
            record = self._clients.get(client_id)
            return dict(record) if record is not None else None

    def clients(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return {key: dict(value) for key, value in self._clients.items()}

    def client_count(self) -> int:
        with self._lock:
            return len(self._clients)

    def authenticate_client(self, client_id: str, client_secret: str) -> dict[str, Any]:
        with self._lock:
            record = self._clients.get(client_id)
            expected = record.get("secret_digest", "") if record else ""
        # Compare even for unknown clients so timing does not reveal client IDs.
        actual = self._pepper.digest(client_secret) if client_secret else ""
        if not record or not actual or not hmac.compare_digest(actual, str(expected)):
            raise OAuthError("invalid_client", "Client authentication failed.", status=401)
        return dict(record)

    def approve_client(self, client_id: str, redirect_uri: str, scopes: frozenset[str]) -> None:
        with self._lock:
            record = self._clients.get(client_id)
            if record is None:
                raise OAuthError("invalid_client", "Unknown client.")
            record["approved"] = True
            record["scopes"] = sorted(set(record.get("scopes", [])) | set(scopes))
            if not record.get("redirect_uris"):
                # Pre-registered clients learn their redirect URI at first consent.
                record["redirect_uris"] = [redirect_uri]
            self._save()

    def delete_client(self, client_id: str) -> None:
        with self._lock:
            if self._clients.pop(client_id, None) is None:
                return
            self._drop_client_tokens(client_id)
            self._save()
        self._notify(client_id, None)

    def purge_unapproved(self, older_than: float) -> None:
        cutoff = self._clock() - older_than
        with self._lock:
            stale = [
                key
                for key, value in self._clients.items()
                if value.get("dynamic")
                and not value.get("approved")
                and float(value.get("created_at", 0)) < cutoff
            ]
            for key in stale:
                del self._clients[key]
            if stale:
                self._save()

    # -- authorization codes -----------------------------------------------

    def issue_code(
        self,
        *,
        client_id: str,
        redirect_uri: str,
        code_challenge: str,
        scopes: frozenset[str],
        resource: str | None,
    ) -> str:
        code = secrets.token_urlsafe(32)
        with self._lock:
            self._purge_memory()
            self._codes[plain_digest(code)] = _AuthorizationCode(
                client_id=client_id,
                redirect_uri=redirect_uri,
                code_challenge=code_challenge,
                scopes=scopes,
                resource=resource,
                expires_at=self._clock() + self._code_ttl,
            )
        return code

    def exchange_code(
        self,
        *,
        client_id: str,
        code: str,
        redirect_uri: str,
        code_verifier: str,
        resource: str | None,
    ) -> TokenSet:
        with self._lock:
            entry = self._codes.get(plain_digest(code))
            if entry is None or entry.client_id != client_id:
                raise OAuthError("invalid_grant", "Unknown authorization code.")
            if entry.used:
                # Replay: revoke what the first exchange issued (RFC 6749 4.1.2).
                if entry.family_id is not None:
                    self._revoke_family_locked(client_id, entry.family_id)
                raise OAuthError("invalid_grant", "Authorization code already used.")
            if self._clock() >= entry.expires_at:
                raise OAuthError("invalid_grant", "Authorization code expired.")
            if entry.redirect_uri != redirect_uri:
                raise OAuthError("invalid_grant", "redirect_uri does not match.")
            if not _pkce_matches(code_verifier, entry.code_challenge):
                raise OAuthError("invalid_grant", "PKCE verification failed.")
            if resource is not None and resource != entry.resource:
                raise OAuthError("invalid_target", "resource does not match.")
            entry.used = True
            tokens, family_id = self._issue_locked(client_id, entry.scopes, None)
            entry.family_id = family_id
            self._touch_client_locked(client_id)
            self._save()
        return tokens

    # -- tokens --------------------------------------------------------------

    def refresh(self, *, client_id: str, refresh_token: str) -> TokenSet:
        key = self._pepper.digest(refresh_token)
        with self._lock:
            record = self._refresh.get(key)
            if record is None or record.get("client_id") != client_id:
                raise OAuthError("invalid_grant", "Unknown refresh token.")
            family_id = str(record["family_id"])
            if record.get("used"):
                # A rotated token came back: treat the family as leaked.
                self._revoke_family_locked(client_id, family_id)
                self._save()
                raise OAuthError("invalid_grant", "Refresh token reuse detected.")
            if self._clock() >= float(record.get("expires_at", 0)):
                raise OAuthError("invalid_grant", "Refresh token expired.")
            record["used"] = True
            scopes = frozenset(record.get("scopes", []))
            tokens, _ = self._issue_locked(client_id, scopes, family_id)
            self._touch_client_locked(client_id)
            self._save()
        return tokens

    def validate_access_token(self, token: str) -> AccessGrant | None:
        with self._lock:
            entry = self._access_entry_locked(token)
            if entry is None:
                return None
            if self._clock() >= entry.expires_at or entry.grant.client_id not in self._clients:
                self._access.pop(plain_digest(token), None)
                return None
            return entry.grant

    def _access_entry_locked(self, token: str) -> _AccessToken | None:
        entry = self._access.get(plain_digest(token))
        if entry is not None or not self._stored_access:
            return entry
        try:
            record = self._stored_access.get(self._pepper.digest(token))
        except McpStructuredError:
            return None
        if record is None:
            return None
        entry = _AccessToken(
            AccessGrant(
                str(record.get("client_id", "")),
                str(record.get("family_id", "")),
                frozenset(record.get("scopes", [])),
            ),
            float(record.get("expires_at", 0)),
        )
        self._access[plain_digest(token)] = entry
        return entry

    def revoke_token(self, *, client_id: str, token: str) -> None:
        """RFC 7009: unknown tokens are not an error."""
        with self._lock:
            access = self._access_entry_locked(token)
            if access is not None and access.grant.client_id == client_id:
                self._revoke_family_locked(client_id, access.grant.family_id)
                self._save()
                return
            record = self._refresh.get(self._pepper.digest(token))
            if record is not None and record.get("client_id") == client_id:
                self._revoke_family_locked(client_id, str(record["family_id"]))
                self._save()

    def _issue_locked(
        self,
        client_id: str,
        scopes: frozenset[str],
        family_id: str | None,
    ) -> tuple[TokenSet, str]:
        family = family_id or secrets.token_urlsafe(12)
        access = secrets.token_urlsafe(32)
        refresh = secrets.token_urlsafe(32)
        now = self._clock()
        self._access[plain_digest(access)] = _AccessToken(
            AccessGrant(client_id, family, scopes), now + self._access_ttl
        )
        self._stored_access[self._pepper.digest(access)] = {
            "client_id": client_id,
            "family_id": family,
            "scopes": sorted(scopes),
            "expires_at": now + self._access_ttl,
        }
        self._refresh[self._pepper.digest(refresh)] = {
            "client_id": client_id,
            "family_id": family,
            "scopes": sorted(scopes),
            "expires_at": now + self._refresh_ttl,
            "used": False,
        }
        return TokenSet(access, refresh, int(self._access_ttl), scopes), family

    def _revoke_family_locked(self, client_id: str, family_id: str) -> None:
        self._access = {
            key: value
            for key, value in self._access.items()
            if not (value.grant.client_id == client_id and value.grant.family_id == family_id)
        }
        self._refresh = {
            key: value
            for key, value in self._refresh.items()
            if not (value.get("client_id") == client_id and value.get("family_id") == family_id)
        }
        self._stored_access = {
            key: value
            for key, value in self._stored_access.items()
            if not (value.get("client_id") == client_id and value.get("family_id") == family_id)
        }
        self._notify(client_id, family_id)

    def _drop_client_tokens(self, client_id: str) -> None:
        self._access = {
            key: value for key, value in self._access.items() if value.grant.client_id != client_id
        }
        self._refresh = {
            key: value
            for key, value in self._refresh.items()
            if value.get("client_id") != client_id
        }
        self._stored_access = {
            key: value
            for key, value in self._stored_access.items()
            if value.get("client_id") != client_id
        }
        self._codes = {
            key: value for key, value in self._codes.items() if value.client_id != client_id
        }

    def _touch_client_locked(self, client_id: str) -> None:
        record = self._clients.get(client_id)
        if record is not None:
            record["last_used_at"] = self._clock()

    def _purge_memory(self) -> None:
        now = self._clock()
        # Keep used codes until expiry so a replay can still be detected.
        self._codes = {key: value for key, value in self._codes.items() if value.expires_at > now}
        self._access = {key: value for key, value in self._access.items() if value.expires_at > now}


def _pkce_matches(verifier: str, challenge: str) -> bool:
    if not verifier or not 43 <= len(verifier) <= 128:
        return False
    computed = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii", "ignore")).digest())
        .rstrip(b"=")
        .decode("ascii")
    )
    return hmac.compare_digest(computed, challenge)
