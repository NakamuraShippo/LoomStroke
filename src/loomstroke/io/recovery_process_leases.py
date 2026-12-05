"""Protect recovery archives shared by independently running app instances."""

from __future__ import annotations

import errno
import json
import sys
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from time import monotonic, sleep
from typing import BinaryIO
from uuid import uuid4
from weakref import finalize

from .atomic_export_writer import write_atomically

_REGISTRY_WAIT_SECONDS = 0.2
_REGISTRY_RETRY_SECONDS = 0.01


def _try_lock(stream: BinaryIO) -> bool:
    try:
        if sys.platform == "win32":
            import msvcrt  # noqa: PLC0415

            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl  # noqa: PLC0415

            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno in (errno.EAGAIN, errno.EACCES):
            return False
        raise
    return True


@dataclass(frozen=True, slots=True)
class RecoveryProcessProtection:
    sessions: frozenset[str] = frozenset()
    paths: frozenset[Path] = frozenset()

    def protects(self, archive: Path) -> bool:
        parts = archive.stem.split("_", 2)
        return (len(parts) == 3 and parts[1] in self.sessions) or archive.resolve() in self.paths


class RecoveryProcessLeases:
    """Publish active session and retained archives while the OS lease is held."""

    def __init__(self, autosave_dir: Path) -> None:
        self._directory = autosave_dir.with_name(f"{autosave_dir.name}.activity")
        self._lease_path = self._directory / f"{uuid4().hex}.lock"
        self._owner: BinaryIO | None = None
        self._session_id: str | None = None
        self._sources: set[Path] = set()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        self._directory.mkdir(parents=True, exist_ok=True)
        with (self._directory / "registry").open("a+b") as stream:
            deadline = monotonic() + _REGISTRY_WAIT_SECONDS
            while not _try_lock(stream):
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise OSError("Recovery activity could not be determined")
                sleep(min(_REGISTRY_RETRY_SECONDS, remaining))
            yield

    def start_session(self, session_id: str) -> None:
        if self._owner is None:
            with self.transaction():
                self._publish(session_id, self._sources)

    def retain_recovery_source(self, session_id: str, source: Path) -> None:
        path = source.resolve()
        with self.transaction():
            if not path.is_file():
                raise OSError("This recovery is no longer available")
            self._publish(session_id, self._sources | {path})

    def release_sources(self, session_id: str, sources: set[Path]) -> None:
        if self._owner is not None and sources & self._sources:
            with self.transaction():
                self._publish(session_id, self._sources - sources)

    def _publish(self, session_id: str, sources: set[Path]) -> None:
        if not isinstance(session_id, str) or not session_id:
            raise ValueError("Invalid recovery session ID")
        owner = self._owner
        if owner is None:
            owner = self._lease_path.open("x+b")
        backup = self._lease_path.with_suffix(".backup.json")
        try:
            if self._owner is None and not _try_lock(owner):
                raise OSError("Recovery session could not be registered")
            sessions = {session_id}
            if self._session_id is not None:
                sessions.add(self._session_id)
            # A failed update must never publish a fallback that forgets a
            # still-active source. Once the primary is readable it is exact.
            _write_record(
                backup,
                {"sessions": sorted(sessions), "paths": sorted(map(str, self._sources | sources))},
            )
            _write_record(
                self._lease_path.with_suffix(".json"),
                {"session_id": session_id, "paths": sorted(map(str, sources))},
            )
        except Exception:
            if self._owner is None:
                owner.close()
                backup.unlink(missing_ok=True)
                self._lease_path.unlink(missing_ok=True)
            raise
        if self._owner is None:
            finalize(self, owner.close)
        self._owner, self._session_id, self._sources = owner, session_id, sources

    @contextmanager
    def protection(self) -> Iterator[RecoveryProcessProtection]:
        """Hold the same lock from checking other processes through any deletion."""
        with self.transaction():
            sessions: set[str] = set()
            paths: set[Path] = set()
            for lease in self._directory.glob("*.lock"):
                if self._owner is not None and lease == self._lease_path:
                    continue
                record = lease.with_suffix(".json")
                backup = lease.with_suffix(".backup.json")
                with lease.open("r+b") as probe:
                    ended = _try_lock(probe)
                if ended:
                    record.unlink(missing_ok=True)
                    backup.unlink(missing_ok=True)
                    lease.unlink(missing_ok=True)
                    continue
                try:
                    state = _read_record(record)
                except (OSError, ValueError, KeyError, TypeError):
                    try:
                        state = _read_record(backup, backup=True)
                    except (OSError, ValueError, KeyError, TypeError) as exc:
                        raise OSError("Recovery activity could not be determined") from exc
                sessions.update(state.sessions)
                paths.update(state.paths)
            yield RecoveryProcessProtection(frozenset(sessions), frozenset(paths))


def _write_record(path: Path, data: dict[str, str | list[str]]) -> None:
    payload = json.dumps(data)
    write_atomically(path, lambda temp: temp.write_text(payload, encoding="utf-8"))


def _read_record(path: Path, *, backup: bool = False) -> RecoveryProcessProtection:
    data = json.loads(path.read_text(encoding="utf-8"))
    sessions = data["sessions"] if backup else [data["session_id"]]
    sources = data["paths"]
    if (
        not isinstance(sessions, list)
        or not sessions
        or not all(isinstance(value, str) and value for value in sessions)
        or not isinstance(sources, list)
        or not all(isinstance(value, str) and Path(value).is_absolute() for value in sources)
    ):
        raise ValueError("Invalid recovery ownership record")
    return RecoveryProcessProtection(
        frozenset(sessions), frozenset(Path(value).resolve() for value in sources)
    )


def process_recovery_protection(
    manager: object,
) -> AbstractContextManager[RecoveryProcessProtection]:
    leases = getattr(manager, "_recovery_process_leases", None)
    if isinstance(leases, RecoveryProcessLeases):
        return leases.protection()
    return nullcontext(RecoveryProcessProtection())
