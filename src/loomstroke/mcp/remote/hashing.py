"""Keyed digests for secrets that the OAuth store keeps on disk.

Client secrets and refresh tokens are stored only as HMAC-SHA256 digests. The
HMAC key (the "pepper") lives in the OS credential store, so a process that can
edit the JSON file still cannot plant a digest that verifies.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from typing import Protocol

from loomstroke.config.secret_provider import (
    SecretNotConfigured,
    SecretProvider,
    mcp_session_token_provider,
)

from ..types import McpStructuredError, ReasonCode

_SERVICE = "remote_oauth_pepper"


class Pepper(Protocol):
    def digest(self, value: str) -> str: ...


def plain_digest(value: str) -> str:
    """Digest for values that live only in memory (access tokens, codes)."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class KeyringPepper:
    """Reads the HMAC key from the OS credential store on each use."""

    def __init__(self, username: str, secrets_provider: SecretProvider | None = None) -> None:
        self._username = username
        self._secrets = secrets_provider or mcp_session_token_provider()

    def ensure(self) -> None:
        """Create the key when absent. Call before the listener starts."""
        try:
            with self._secrets.use(_SERVICE, username=self._username):
                return
        except SecretNotConfigured:
            pass
        except Exception:
            raise _unavailable() from None
        self._store(secrets.token_urlsafe(32))

    def rotate(self) -> None:
        """Replace the key. Every stored client secret and refresh token stops verifying."""
        self._store(secrets.token_urlsafe(32))

    def digest(self, value: str) -> str:
        try:
            with self._secrets.use(_SERVICE, username=self._username) as key:
                return hmac.new(key.encode("utf-8"), value.encode("utf-8"), "sha256").hexdigest()
        except Exception:
            raise _unavailable() from None

    def _store(self, key: str) -> None:
        try:
            if self._secrets.set(_SERVICE, key, username=self._username):
                return
        except Exception:
            raise _unavailable() from None
        raise _unavailable()


class StaticPepper:
    """In-memory key for tests and embedded use without a credential store."""

    def __init__(self, key: bytes) -> None:
        self._key = key

    def digest(self, value: str) -> str:
        return hmac.new(self._key, value.encode("utf-8"), "sha256").hexdigest()


def _unavailable() -> McpStructuredError:
    return McpStructuredError(
        ReasonCode.CAPABILITY_UNAVAILABLE,
        "The OS credential store could not provide the remote MCP key.",
    )
