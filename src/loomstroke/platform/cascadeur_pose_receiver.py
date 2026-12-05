"""Opt-in loopback reception for live Cascadeur pose updates."""

from __future__ import annotations

import logging
import socket
import time
from collections import deque

from loomstroke.core.drawing_figures.cascadeur_pose import (
    MAX_CASCADEUR_POSE_BYTES,
    CascadeurPoseFrame,
    decode_cascadeur_pose,
)

CASCADEUR_POSE_PORT = 39483
CASCADEUR_SUBSCRIPTION_PORT = 39484
_SUBSCRIBE = b"loomstroke-live-pose-subscribe-v1"
_SUBSCRIPTION_INTERVAL_SECONDS = 0.5
_SESSION_TIMEOUT_SECONDS = 1.0
logger = logging.getLogger(__name__)


class CascadeurPoseReceiver:
    """Keep the newest frame from one active sender without blocking Qt."""

    def __init__(
        self, port: int = CASCADEUR_POSE_PORT, *, subscription_port: int | None = None
    ) -> None:
        self._socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                self._socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            self._socket.bind(("127.0.0.1", port))
            self._socket.setblocking(False)
        except OSError:
            self._socket.close()
            raise
        self._last: CascadeurPoseFrame | None = None
        self._last_received = float("-inf")
        self._subscription_port = subscription_port
        self._next_subscription = float("-inf")

    @property
    def connected(self) -> bool:
        return time.monotonic() - self._last_received < _SESSION_TIMEOUT_SECONDS

    def poll(self) -> CascadeurPoseFrame | None:
        now = time.monotonic()
        if self._subscription_port is not None and now >= self._next_subscription:
            self._next_subscription = now + _SUBSCRIPTION_INTERVAL_SECONDS
            try:
                self._socket.sendto(_SUBSCRIBE, ("127.0.0.1", self._subscription_port))
            except OSError as error:
                # A manually started sender also works when the optional event is unavailable.
                logger.debug("Cascadeur subscription unavailable: %s", error)
        # A delayed event-loop tick or a local sender burst can leave old
        # packets queued. Bound the work and decode only the most recent ones.
        recent: deque[bytes] = deque(maxlen=4)
        for _ in range(32):
            try:
                payload = self._socket.recv(65_535)
            except BlockingIOError:
                break
            except (ConnectionRefusedError, ConnectionResetError):
                # Windows can report ICMP from an unbound subscription port on recv().
                continue
            if 0 < len(payload) <= MAX_CASCADEUR_POSE_BYTES:
                recent.append(payload)

        active = self._last if self.connected else None
        latest = None
        for payload in reversed(recent):
            try:
                frame = decode_cascadeur_pose(payload)
            except ValueError:
                continue
            if active is not None and frame.session != active.session:
                continue
            if (
                self._last is not None
                and frame.session == self._last.session
                and frame.sequence <= self._last.sequence
            ):
                continue
            if latest is None or (
                frame.session == latest.session and frame.sequence > latest.sequence
            ):
                latest = frame
        if latest is not None:
            self._last = latest
            self._last_received = time.monotonic()
        return latest

    def close(self) -> None:
        self._socket.close()
