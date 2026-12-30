"""Record of calls made through the remote listener.

Each line is a JSON object with the time, client, method, tool, outcome, and
duration. Arguments, results, and tokens are never written. The file rotates
by size; recent entries are also kept in memory for the UI.
"""

from __future__ import annotations

import json
import logging
import threading
from collections import deque
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_FIELDS = ("client_id", "client_name", "method", "tool", "outcome", "reason", "duration_ms")


class RemoteAuditLog:
    def __init__(
        self,
        path: Path | None,
        *,
        max_bytes: int = 1_000_000,
        backups: int = 3,
        memory_entries: int = 200,
    ) -> None:
        self._path = path
        self._max_bytes = int(max_bytes)
        self._backups = int(backups)
        self._recent: deque[dict[str, Any]] = deque(maxlen=memory_entries)
        self._lock = threading.Lock()

    def record(self, **fields: Any) -> None:
        entry = {"time": datetime.now(UTC).isoformat(timespec="seconds")}
        entry.update({key: fields.get(key) for key in _FIELDS if fields.get(key) is not None})
        with self._lock:
            self._recent.append(entry)
            if self._path is None:
                return
            try:
                self._rotate_if_needed()
                self._path.parent.mkdir(parents=True, exist_ok=True)
                with self._path.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
            except OSError:
                # The call itself already happened; losing a log line must not fail it.
                logger.warning("Could not write the remote MCP audit log", exc_info=True)

    def recent(self, limit: int = 200) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._recent)[-limit:]

    def _rotate_if_needed(self) -> None:
        assert self._path is not None
        if not self._path.exists() or self._path.stat().st_size < self._max_bytes:
            return
        for index in range(self._backups - 1, 0, -1):
            older = self._path.with_name(f"{self._path.name}.{index}")
            if older.exists():
                older.replace(self._path.with_name(f"{self._path.name}.{index + 1}"))
        self._path.replace(self._path.with_name(f"{self._path.name}.1"))
