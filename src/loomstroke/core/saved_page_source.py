"""Bind page reads to the identity of the archive this save actually wrote."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from ..io.layer_io import LayerIO, PageSnapshot

FileIdentity = tuple[int, int, int, int]


def file_identity(path: Path) -> FileIdentity:
    return _stat_identity(path.stat())


def _stat_identity(stat: os.stat_result) -> FileIdentity:
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


@dataclass(frozen=True, slots=True)
class SavedArchiveReceipt:
    """Identity of the written or opened archive."""

    path: Path
    identity: FileIdentity

    @classmethod
    def from_open_archive(cls, path: Path, stream: BinaryIO) -> SavedArchiveReceipt:
        return cls(path.resolve(), _stat_identity(os.fstat(stream.fileno())))

    def assert_current(self, *, stream: BinaryIO | None = None) -> None:
        current = (
            file_identity(self.path)
            if stream is None
            else _stat_identity(os.fstat(stream.fileno()))
        )
        if current != self.identity:
            raise OSError(f"Saved archive changed before it could be confirmed: {self.path.name}")


@dataclass(frozen=True, slots=True)
class SavedPageSource:
    """A main-thread loader; neither a later stat nor an old lease retargets it."""

    receipt: SavedArchiveReceipt
    layer_io: LayerIO
    strict: bool = True

    @property
    def path(self) -> Path:
        return self.receipt.path

    def __call__(self, page_id: str) -> PageSnapshot | None:
        self.receipt.assert_current()
        with self.path.open("rb") as stream:
            self.receipt.assert_current(stream=stream)
            page = self.layer_io.load_single_page_snapshot(stream, page_id, strict=self.strict)
            self.receipt.assert_current(stream=stream)
        self.receipt.assert_current()
        return page
