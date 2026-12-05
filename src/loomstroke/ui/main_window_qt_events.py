"""Qt event shell coordination for MainWindow."""

from __future__ import annotations

import logging
import sys
from collections.abc import Callable
from ctypes import wintypes
from typing import Any
from weakref import ref

from PySide6.QtCore import (
    QAbstractNativeEventFilter,
    QByteArray,
    QChildEvent,
    QCoreApplication,
    QEvent,
)
from PySide6.QtWidgets import QDockWidget, QWidget

from ._dock_safe import is_valid

logger = logging.getLogger(__name__)

SingleShot = Callable[[int, Callable[[], None]], None]
_WM_ENTERSIZEMOVE = 0x0231
_WM_EXITSIZEMOVE = 0x0232


class _WindowResizeEventFilter(QAbstractNativeEventFilter):
    """Observe the Windows size/move loop before Qt dispatches widget events."""

    def __init__(self, window: QWidget) -> None:
        super().__init__()
        self._window_ref = ref(window)

    def nativeEventFilter(self, event_type: QByteArray | bytes, message: int) -> tuple[bool, int]:
        if event_type == b"windows_generic_MSG":
            address = int(message)
            if address:
                self._route_size_move_message(wintypes.MSG.from_address(address))
        return False, 0

    def _route_size_move_message(self, message: wintypes.MSG) -> None:
        if message.message not in {_WM_ENTERSIZEMOVE, _WM_EXITSIZEMOVE}:
            return
        window = self._window_ref()
        if window is None or not is_valid(window) or message.hWnd != int(window.winId()):
            return
        canvas = getattr(window, "canvas", None)
        if canvas is None:
            return
        # Qt resize events apply the anchor. A move without resize never uses it.
        if message.message == _WM_ENTERSIZEMOVE:
            canvas.begin_window_edge_resize()
        else:
            canvas.end_window_edge_resize()


class MainWindowQtEventShellCoordinator:
    """Dispatch Qt override side effects without owning the override entrypoints."""

    def __init__(self, window: Any, *, single_shot: SingleShot) -> None:
        self._window = window
        self._single_shot = single_shot
        self._native_resize_filter: _WindowResizeEventFilter | None = None

    def handle_change_event(self, event: QEvent) -> None:
        if event.type() == QEvent.Type.LanguageChange:
            self._window._refresh_translations()

    def handle_move_or_resize_event(self) -> None:
        self._window._sync_floating_chrome_positions()

    def _install_native_resize_filter(self) -> None:
        if sys.platform != "win32" or self._native_resize_filter is not None:
            return
        app = QCoreApplication.instance()
        if app is None:
            return
        event_filter = _WindowResizeEventFilter(self._window)
        app.installNativeEventFilter(event_filter)
        self._native_resize_filter = event_filter

        def remove_filter() -> None:
            if is_valid(app):
                app.removeNativeEventFilter(event_filter)

        self._window.destroyed.connect(remove_filter)

    def handle_child_event(self, event: QChildEvent) -> None:
        if event.type() != QEvent.Type.ChildAdded:
            return
        child = event.child()
        if isinstance(child, QDockWidget):
            self._window._ensure_dock_tracking(child)

    def dock_filter_target(self, obj: object) -> QDockWidget | None:
        if not isinstance(obj, QDockWidget):
            return None
        if not is_valid(obj) or self._window._is_spacer_dock(obj):
            return None
        return obj

    def handle_dock_filter_event(self, dock: QDockWidget, event: QEvent) -> None:
        self._window._handle_dock_filter_event(dock, event)

    def handle_show_event(self) -> None:
        self._install_native_resize_filter()
        window = self._window
        if not getattr(window, "_dock_collapse_ready", False):
            self._single_shot(500, window._enable_dock_collapse)

        menu_bar = window.menuBar()
        if menu_bar is not None and not menu_bar.isVisible():
            logger.warning("MenuBar hidden on show! Forcing visibility...")
            menu_bar.setVisible(True)

        window._sync_floating_chrome_positions()
        window._debug_menubar_state()
