"""Validate recovery archive candidates before they can replace a document."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING

from ..core.saved_page_source import SavedArchiveReceipt, file_identity
from .layer_io import LayerIO

if TYPE_CHECKING:
    from .autosave import RecoveryInfo

logger = logging.getLogger(__name__)

_recovery_source: ContextVar[tuple[object, Path, SavedArchiveReceipt] | None] = ContextVar(
    "verified_recovery_file", default=None
)


def recovery_layer_io(service: object) -> LayerIO | None:
    io = getattr(service, "_layer_io", None)
    return io if isinstance(io, LayerIO) else None


def readable_candidates(io: LayerIO, candidates: list[RecoveryInfo]) -> list[RecoveryInfo]:
    """Use only the archive directory and manifest when listing generations."""
    readable: list[tuple[float, RecoveryInfo]] = []
    seen: set[Path] = set()
    for entry in candidates:
        try:
            path = entry.file_path.resolve()
            if path in seen or path.stem.lower().endswith(".lstroke"):
                continue
            seen.add(path)
            _metadata, pages = io.read_page_directory(path, strict=True, validate_manifest=True)
            timestamp = entry.timestamp.timestamp()
        except Exception:
            logger.warning("Recovery archive could not be listed: %s", entry.file_path.name)
            continue
        if pages:
            readable.append((timestamp, entry))
    return [entry for _, entry in sorted(readable, key=lambda item: item[0], reverse=True)]


@contextmanager
def verified_recovery_load(service: object, source: Path) -> Iterator[None]:
    io = recovery_layer_io(service)
    if io is None:
        yield
        return

    path = source.resolve()
    receipt = SavedArchiveReceipt(path, file_identity(path))
    io._validate_recovery_pages(path)
    receipt.assert_current()
    token = _recovery_source.set((service, source.absolute(), receipt))
    try:
        yield
    finally:
        _recovery_source.reset(token)


def check_verified_recovery_source(service: object, source: Path) -> None:
    current = _recovery_source.get()
    if current is None or current[0] is not service:
        return
    _, requested, receipt = current
    if source.absolute() == requested:
        if source.resolve() != receipt.path:
            raise OSError("Recovery source changed after it was verified")
        receipt.assert_current()
