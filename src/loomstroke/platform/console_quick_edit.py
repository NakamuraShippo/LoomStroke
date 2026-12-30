"""Keep a click in the app's console window from freezing the app (Windows).

The launchers start the app with a console, where the log is also written. With QuickEdit
on, a click inside that window starts a text selection, and Windows then blocks every
write to the console until the selection ends. The GUI thread writes log lines there, so
the whole app stops with no CPU use. Turning QuickEdit off for the run removes that; the
previous mode is restored at exit, because a terminal the user started the app from keeps
the mode after the app has gone.
"""

from __future__ import annotations

import atexit
import logging
import sys
from typing import Any

_LOGGER = logging.getLogger(__name__)

ENABLE_QUICK_EDIT_MODE = 0x0040
ENABLE_EXTENDED_FLAGS = 0x0080
_GENERIC_READ_WRITE = 0x80000000 | 0x40000000
_FILE_SHARE_READ_WRITE = 0x1 | 0x2
_OPEN_EXISTING = 3


def _kernel32() -> Any | None:
    if sys.platform != "win32":
        return None
    import ctypes  # noqa: PLC0415 - Windows only
    from ctypes import wintypes  # noqa: PLC0415

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel32.GetConsoleMode.argtypes = [wintypes.HANDLE, wintypes.LPDWORD]
    kernel32.SetConsoleMode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    return kernel32


def _console_input(kernel32: Any) -> Any | None:
    """The console's input buffer, also when stdin is redirected; None without a console."""
    handle = kernel32.CreateFileW(
        "CONIN$", _GENERIC_READ_WRITE, _FILE_SHARE_READ_WRITE, None, _OPEN_EXISTING, 0, None
    )
    if handle is None or handle in (0, -1, 0xFFFFFFFF, 0xFFFFFFFFFFFFFFFF):
        return None
    return handle


def _mode(kernel32: Any, handle: Any) -> int | None:
    import ctypes  # noqa: PLC0415 - Windows only, or a test's stand-in
    from ctypes import wintypes  # noqa: PLC0415

    mode = wintypes.DWORD()
    if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
        return None
    return int(mode.value)


def disable_console_quick_edit(kernel32: Any | None = None) -> int | None:
    """Turn QuickEdit off for this process's console and return the mode it had.

    Returns None when nothing was changed: no Windows console, QuickEdit already off, or
    the console refused the change. The call never raises.
    """
    try:
        kernel32 = kernel32 or _kernel32()
        if kernel32 is None:
            return None
        handle = _console_input(kernel32)
        if handle is None:
            return None
        try:
            previous = _mode(kernel32, handle)
            if previous is None or not previous & ENABLE_QUICK_EDIT_MODE:
                return None
            wanted = (previous & ~ENABLE_QUICK_EDIT_MODE) | ENABLE_EXTENDED_FLAGS
            if not kernel32.SetConsoleMode(handle, wanted):
                return None
            return previous
        finally:
            kernel32.CloseHandle(handle)
    except Exception:  # noqa: BLE001 - a console quirk must not stop the app from starting
        _LOGGER.debug("Could not turn console QuickEdit off", exc_info=True)
        return None


def restore_console_mode(previous: int, kernel32: Any | None = None) -> bool:
    """Give the console the input mode it had before ``disable_console_quick_edit``."""
    try:
        kernel32 = kernel32 or _kernel32()
        if kernel32 is None:
            return False
        handle = _console_input(kernel32)
        if handle is None:
            return False
        try:
            return bool(kernel32.SetConsoleMode(handle, previous | ENABLE_EXTENDED_FLAGS))
        finally:
            kernel32.CloseHandle(handle)
    except Exception:  # noqa: BLE001 - leaving the mode as it is harms nothing
        return False


def keep_console_from_pausing_app() -> bool:
    """Turn QuickEdit off for the run; True when the console mode was changed."""
    previous = disable_console_quick_edit()
    if previous is None:
        return False
    atexit.register(restore_console_mode, previous)
    return True
