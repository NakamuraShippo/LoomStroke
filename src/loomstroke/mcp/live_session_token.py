"""Persist an app-profile MCP bearer token in the OS credential store."""

from __future__ import annotations

import hashlib
import logging
import os
from collections.abc import Mapping
from typing import Any

from loomstroke.config.secret_provider import (
    SecretNotConfigured,
    SecretProvider,
    mcp_session_token_provider,
)
from loomstroke.platform.settings_env import EnvironmentSettings
from loomstroke.platform.settings_schema import MCP_LIVE_HTTP_SESSION_TOKEN_KEY

from .safety import make_session_token
from .types import McpStructuredError, ReasonCode

logger = logging.getLogger(__name__)
_LEGACY_KEY = MCP_LIVE_HTTP_SESSION_TOKEN_KEY
_ENV_KEY = EnvironmentSettings.get_env_key(_LEGACY_KEY)
_SERVICE = "live_http"


class LiveSessionToken:
    def __init__(self, settings: Any, secrets: SecretProvider | None = None) -> None:
        self._backend = getattr(settings, "settings", settings)
        location = getattr(self._backend, "fileName", None)
        if callable(location):
            location = location()
        # Each portable installation has an independent credential namespace.
        scope = (
            hashlib.sha256(os.path.normcase(os.path.abspath(location)).encode()).hexdigest()
            if isinstance(location, str) and location
            else None
        )
        self._secrets = secrets
        if self._secrets is None and scope:
            self._secrets = mcp_session_token_provider()
        self._username = scope or "session"
        self._cleanup_pending = False
        self._rotated_in_memory = False

    def initial(self, current: str) -> str:
        """Read or migrate the stored token without making app boot fail."""
        try:
            return self.refresh(current, create=False)
        except McpStructuredError:
            logger.warning("Could not prepare the MCP session token in the OS credential store")
            return current

    def refresh(self, current: str, *, create: bool = True) -> str:
        override = _text_token(os.environ.get(_ENV_KEY))
        legacy = self._read_legacy()
        if self._secrets is None:
            # In-memory embedding has no persistent application profile.
            return override or (legacy if not self._rotated_in_memory else "") or current
        secret = self._read_secret()
        if legacy and not secret:
            self._save_secret(legacy)
            secret = legacy
        if secret and (legacy or self._cleanup_pending):
            self._clear_legacy()
        if override:
            return override
        if not secret and create:
            self._save_secret(current)
            return current
        return secret or current

    def rotate(self) -> str:
        if _text_token(os.environ.get(_ENV_KEY)):
            raise McpStructuredError(
                ReasonCode.CONFLICT, "Update the environment override to rotate the MCP token."
            )
        token = make_session_token()
        if self._secrets is None:
            self._rotated_in_memory = True
        else:
            # Complete legacy cleanup before replacing the active token.
            if self._read_legacy() or self._cleanup_pending:
                self.refresh(token, create=False)
            self._save_secret(token)
        return token

    def _read_legacy(self) -> str:
        if isinstance(self._backend, Mapping):
            return _text_token(self._backend.get(_LEGACY_KEY))
        value = getattr(self._backend, "value", None)
        return _text_token(value(_LEGACY_KEY, "") if callable(value) else None)

    def _read_secret(self) -> str:
        assert self._secrets is not None
        try:
            with self._secrets.use(_SERVICE, username=self._username) as stored:
                return _text_token(stored)
        except SecretNotConfigured:
            return ""
        except Exception:
            raise _unavailable() from None

    def _save_secret(self, token: str) -> None:
        assert self._secrets is not None
        try:
            if (
                self._secrets.set(_SERVICE, token, username=self._username)
                and self._read_secret() == token
            ):
                return
        except Exception:
            raise _unavailable() from None
        raise _unavailable()

    def _clear_legacy(self) -> None:
        self._cleanup_pending = True
        try:
            if isinstance(self._backend, dict):
                self._backend.pop(_LEGACY_KEY, None)
            else:
                self._backend.remove(_LEGACY_KEY)
                self._backend.sync()
                require_persisted = getattr(self._backend, "require_persisted", None)
                if callable(require_persisted):
                    require_persisted()
        except Exception:
            raise McpStructuredError(
                ReasonCode.CAPABILITY_UNAVAILABLE, "Could not remove the legacy MCP token."
            ) from None
        self._cleanup_pending = False


def _text_token(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _unavailable() -> McpStructuredError:
    return McpStructuredError(
        ReasonCode.CAPABILITY_UNAVAILABLE, "The OS credential store could not save the MCP token."
    )
