"""MainWindow Undo/Redo action state and dispatch coordination."""

from __future__ import annotations

import logging
from typing import Any

from loomstroke.ui.history_action_presentation import HistoryActionPresenter
from loomstroke.ui.history_failure_feedback import request_history
from loomstroke.ui.inline_text_history_target import inline_text_history_target
from loomstroke.ui.pending_comic_history import PendingComicHistory

logger = logging.getLogger("loomstroke.ui.main_window")


class MainWindowHistoryActionCoordinator:
    """Own MainWindow-side history action enablement and dispatch policy."""

    def __init__(self, window: Any) -> None:
        self._window = window
        self._presenter = HistoryActionPresenter(window)
        self._pending_comic = PendingComicHistory(window, self.update_history_actions)

    def initialize_state(self) -> None:
        """Initialize Undo/Redo action state on the MainWindow compatibility surface."""
        self._window._undo_action = None
        self._window._redo_action = None
        self._window._history_can_undo = None
        self._window._history_can_redo = None
        self._window._tool_can_undo = False
        self._window._tool_can_redo = False
        self._window._tool_owns_history = False

    def update_tool_history_state(self, owns: bool, can_undo: bool, can_redo: bool) -> None:
        window = self._window
        window._tool_owns_history = owns
        window._tool_can_undo = can_undo
        window._tool_can_redo = can_redo
        self.update_history_actions()

    def update_history_actions(
        self,
        *,
        can_undo: bool | None = None,
        can_redo: bool | None = None,
    ) -> None:
        window = self._window
        undo_action = window._undo_action
        redo_action = window._redo_action
        if undo_action is None and redo_action is None:
            return
        if can_undo is not None:
            window._history_can_undo = bool(can_undo)
        if can_redo is not None:
            window._history_can_redo = bool(can_redo)

        history_can_undo = bool(window._history_can_undo)
        history_can_redo = bool(window._history_can_redo)
        tool_can_undo = bool(window._tool_can_undo)
        editor = inline_text_history_target(window)
        if editor is not None:
            if undo_action is not None:
                undo_action.setEnabled(editor.document().isUndoAvailable())
            if redo_action is not None:
                redo_action.setEnabled(editor.document().isRedoAvailable())
            self._presenter.refresh_labels()
            return

        if self._pending_comic.active:
            undo_enabled, redo_enabled = True, self._pending_comic.can_redo
        elif getattr(window, "_tool_owns_history", False):
            undo_enabled, redo_enabled = tool_can_undo, bool(window._tool_can_redo)
        else:
            undo_enabled, redo_enabled = history_can_undo or tool_can_undo, history_can_redo
        if undo_action is not None:
            undo_action.setEnabled(undo_enabled)
        if redo_action is not None:
            redo_action.setEnabled(redo_enabled)
        # CT-05 H5c: re-derive the candidate-aware labels/tips from the
        # current unified state — runs on every history change, after
        # menu rebuilds (build_menubar calls back in here), and after
        # runtime language switches.  No-ops on windows without the
        # shortcut-label surface.
        self._presenter.refresh_labels(pending=self._pending_comic.active)

    def on_undo(self) -> None:
        self._request("undo")

    def on_redo(self) -> None:
        self._request("redo")

    def _request(self, direction: str) -> None:
        window = self._window
        editor = inline_text_history_target(window)
        if editor is not None:
            getattr(editor, direction)()
            self.update_history_actions()
            return
        host = getattr(window, "_host_api", None)
        if host:
            if self._pending_comic.defer(direction):
                return
            tool_manager = getattr(host, "_tool_manager", None)
            dispatch = getattr(tool_manager, f"dispatch_{direction}", None)
            if callable(dispatch):
                try:
                    if dispatch():
                        return
                except Exception:
                    logger.debug("Tool %s dispatch failed", direction, exc_info=True)
            if not getattr(window, "_tool_owns_history", False):
                request_history(window, host.history, direction)
        else:
            window._event_bus.emit(f"history.{direction}", {})
