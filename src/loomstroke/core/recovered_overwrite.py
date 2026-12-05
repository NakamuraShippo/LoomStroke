"""Scope a recovered document's overwrite consent to its actual save call."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from .saved_page_source import FileIdentity, file_identity


def current_file_identity(path: Path) -> FileIdentity | None:
    try:
        return file_identity(path)
    except FileNotFoundError:
        return None


@dataclass(frozen=True, slots=True)
class RecoveredOverwrite:
    path: Path
    identity: FileIdentity | None

    def assert_current(self) -> None:
        if current_file_identity(self.path) != self.identity:
            raise OSError("The original file changed after the overwrite was confirmed")


_consent: ContextVar[tuple[object, RecoveredOverwrite] | None] = ContextVar(
    "recovered_document_overwrite", default=None
)


@contextmanager
def confirm_recovered_overwrite(owner: object, consent: RecoveredOverwrite) -> Iterator[None]:
    token = _consent.set((owner, consent))
    try:
        yield
    finally:
        _consent.reset(token)


def check_recovered_overwrite(owner: object, target: Path) -> None:
    bound = _consent.get()
    if bound is None or bound[0] is not owner:
        return
    consent = bound[1]
    if target.resolve() != consent.path:
        raise OSError("The original save destination changed after the overwrite was confirmed")
    consent.assert_current()
