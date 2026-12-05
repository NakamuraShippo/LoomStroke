"""The signed package's file set and its private runtime copy."""

from __future__ import annotations

import os
import shutil
import stat
from collections.abc import Iterator
from pathlib import Path

_IGNORED_DIRECTORIES = frozenset({"__pycache__", ".git", ".svn", ".hg"})
_IGNORED_SUFFIXES = frozenset({".pyc", ".pyo"})


def require_package_entry(path: Path, *, directory: bool) -> None:
    info = path.lstat()
    valid_type = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    if not valid_type or (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise ValueError(f"Plugin packages require ordinary files and directories: {path.name}")


def package_files(root: Path) -> Iterator[Path]:
    """Walk the canonical file set without following directory links."""
    require_package_entry(root, directory=True)
    for directory, directories, files in os.walk(root, followlinks=False, onerror=_raise):
        path = Path(directory)
        directories[:] = [name for name in directories if name not in _IGNORED_DIRECTORIES]
        for name in directories:
            require_package_entry(path / name, directory=True)
        for name in files:
            entry = path / name
            if name in _IGNORED_DIRECTORIES or entry.suffix in _IGNORED_SUFFIXES:
                continue
            require_package_entry(entry, directory=False)
            yield entry


def copy_package(source: Path, destination: Path) -> None:
    """Keep only files covered by the package signature."""
    for entry in package_files(source):
        target = destination / entry.relative_to(source)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(entry, target)


def _raise(error: OSError) -> None:
    raise error
