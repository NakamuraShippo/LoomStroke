"""Verify and preserve interrupted-save bytes without replacing an existing file."""

from __future__ import annotations

import logging
import os
import shutil
import stat
import tempfile
from pathlib import Path

FileIdentity = tuple[int, int, int, int]
logger = logging.getLogger(__name__)


def _identity(info: os.stat_result, *, single_link: bool = True) -> FileIdentity:
    if (
        not info.st_ino
        or not stat.S_ISREG(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        or (single_link and info.st_nlink != 1)
    ):
        raise OSError("Interrupted save archive has unknown or linked ownership")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def interrupted_file_identity(path: Path) -> FileIdentity:
    return _identity(path.lstat())


def check_interrupted_file(path: Path, expected: FileIdentity) -> None:
    if interrupted_file_identity(path) != expected:
        raise OSError("Interrupted save archive changed since inspection")


def delete_interrupted_file(path: Path, expected: FileIdentity) -> None:
    check_interrupted_file(path, expected)
    path.unlink()


def copy_interrupted_file(source: Path, destination: Path, expected: FileIdentity) -> None:
    """Stage an exact copy and publish it only if the filename is still free."""
    check_interrupted_file(source, expected)
    if os.path.lexists(destination):
        raise FileExistsError("The interrupted save copy destination already exists")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(source, flags), "rb") as original:
        if _identity(os.fstat(original.fileno())) != expected:
            raise OSError("Interrupted save archive changed before opening")
        descriptor, name = tempfile.mkstemp(
            prefix=".ls-interrupted-copy-", suffix=".tmp", dir=destination.parent
        )
        temporary = Path(name)
        created: FileIdentity | None = None
        try:
            with os.fdopen(descriptor, "wb") as output:
                created = _identity(os.fstat(output.fileno()))
                shutil.copyfileobj(original, output, length=1024 * 1024)
                output.flush()
                os.fsync(output.fileno())
            if _identity(os.fstat(original.fileno())) != expected:
                raise OSError("Interrupted save archive changed during the copy")
            check_interrupted_file(source, expected)
            ready = interrupted_file_identity(temporary)
            if ready[:2] != created[:2] or ready[2] != expected[2]:
                raise OSError("Interrupted save copy could not be verified")
            if os.name == "nt":
                # Windows rename atomically fails when the destination exists.
                temporary.rename(destination)
            else:
                # POSIX rename overwrites files, so create an exclusive destination link.
                os.link(temporary, destination)
        finally:
            try:
                if created and _identity(temporary.lstat(), single_link=False)[:2] == created[:2]:
                    temporary.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                logger.warning("Interrupted save copy staging file could not be cleaned up")
