"""Allocate sibling save paths and identify archives left by an interrupted save."""

from __future__ import annotations

import ctypes
import hashlib
import os
import re
from ctypes import wintypes
from pathlib import Path
from uuid import uuid4

from ..io.lstroke_paths import document_save_path

_STAGING_NAME = re.compile(r"([0-9]{1,10})-[0-9a-f]{32}\.(?:part|lstroke(?:\.tmp)?)$")


def _prefix(target: Path) -> str:
    name = os.path.normcase(target.name).encode("utf-8", "surrogatepass")
    return f".ls-save-{hashlib.blake2s(name, digest_size=8).hexdigest()}-"


def new_save_temporary_path(target: Path) -> Path:
    """Keep the writer and destination on the same volume, with a bounded name."""
    return target.with_name(f"{_prefix(target)}{os.getpid()}-{uuid4().hex}.part")


def is_owned_staging_path(target: Path, path: Path) -> bool:
    """Identify the names reserved by the current writer."""
    prefix = _prefix(target)
    return (
        path.parent == target.parent
        and path.name.startswith(prefix)
        and _STAGING_NAME.fullmatch(path.name[len(prefix) :]) is not None
    )


def interrupted_archive_candidates(target: Path) -> tuple[Path, ...]:
    target = document_save_path(target)
    legacy = (
        target.with_suffix(".lstroke.lstroke"),
        target.with_suffix(".lstroke.lstroke.tmp"),
        target.with_suffix(".lstroke.tmp"),
    )
    prefix = _prefix(target)
    try:
        candidates = list(legacy)
        for path in target.parent.glob(f"{prefix}*"):
            match = _STAGING_NAME.fullmatch(path.name[len(prefix) :])
            if match is not None and not _process_may_be_running(int(match[1])):
                candidates.append(path)
        return tuple(path for path in candidates if not path.is_symlink() and path.is_file())
    except OSError:
        return ()


def _process_may_be_running(pid: int) -> bool:
    if not 0 < pid <= 0xFFFFFFFF:
        return True
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except OSError:
            return True
        return True

    # Query only, including for processes that belong to another app session.
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel.GetExitCodeProcess.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return ctypes.get_last_error() != 87  # ERROR_INVALID_PARAMETER: no such process
    try:
        status = wintypes.DWORD()
        return not kernel.GetExitCodeProcess(handle, ctypes.byref(status)) or status.value == 259
    finally:
        kernel.CloseHandle(handle)
