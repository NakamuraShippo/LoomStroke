"""Coalesce the canvas refreshes that clear what a moved toolbar left behind."""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import QObject, QTimer

# After the toolbar moves, Windows/DWM may show its old rectangle for a frame or two,
# so the canvas is refreshed again on the next event loop pass and once more a frame later.
_FOLLOW_UP_MS = 16


class UnderlayRefresh:
    """Refresh now, then at 0 ms and 16 ms, with one reused timer for all requests.

    Requests made while the follow-ups are pending only push the last follow-up to
    at least 16 ms after the latest request, so a pan or zoom that moves the toolbar
    on every event no longer queues two timers per event.
    """

    def __init__(self, parent: QObject, refresh: Callable[[], None]) -> None:
        self._refresh = refresh
        self._again = False
        self._timer = QTimer(parent)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._follow_up)

    def request(self) -> None:
        self._refresh()
        self._again = True
        if not self._timer.isActive():
            self._timer.start(0)

    def is_pending(self) -> bool:
        return self._timer.isActive()

    def _follow_up(self) -> None:
        self._refresh()
        if self._again:
            self._again = False
            self._timer.start(_FOLLOW_UP_MS)
