"""One-time pairing codes shown in the LoomStroke window.

A browser on the internet can open the authorization page, but it can ask
the desktop app for consent only after typing the code the user displayed in
LoomStroke. This keeps strangers from raising consent dialogs on the desktop.
"""

from __future__ import annotations

import hmac
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

# No 0/O, 1/I/L: the code is read from the screen and typed by hand.
_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
CODE_LENGTH = 8
MAX_ATTEMPTS = 5


@dataclass
class _ActiveCode:
    value: str
    expires_at: float
    failures: int = 0


class PairingRegistry:
    """Holds at most one active code; issuing a new one replaces it."""

    def __init__(
        self,
        *,
        ttl: float = 300.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl = float(ttl)
        self._clock = clock
        self._lock = threading.Lock()
        self._active: _ActiveCode | None = None

    def issue(self) -> str:
        code = "".join(secrets.choice(_ALPHABET) for _ in range(CODE_LENGTH))
        with self._lock:
            self._active = _ActiveCode(code, self._clock() + self._ttl)
        return code

    def cancel(self) -> None:
        with self._lock:
            self._active = None

    @property
    def active(self) -> bool:
        with self._lock:
            return self._current() is not None

    def verify(self, attempt: str) -> bool:
        """Consume the code on success; drop it after too many failures."""
        normalized = "".join(ch for ch in str(attempt).upper() if ch.isalnum())
        with self._lock:
            active = self._current()
            if active is None:
                return False
            if hmac.compare_digest(normalized.encode(), active.value.encode()):
                self._active = None
                return True
            active.failures += 1
            if active.failures >= MAX_ATTEMPTS:
                self._active = None
            return False

    def _current(self) -> _ActiveCode | None:
        if self._active is not None and self._clock() >= self._active.expires_at:
            self._active = None
        return self._active
