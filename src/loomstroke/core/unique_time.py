"""Time-based numbers for IDs that never repeat within a process."""

from __future__ import annotations

import threading
import time


class _UniqueClock:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._last = 0

    def __call__(self) -> int:
        """Return the current time in nanoseconds, always larger than the last one.

        On Windows, Python 3.11 and 3.12 read a clock that advances only every
        1 to 16 ms, so ``time.time_ns()`` gives IDs made in a row the same number.
        """
        with self._lock:
            self._last = max(time.time_ns(), self._last + 1)
            return self._last


unique_time_ns = _UniqueClock()
