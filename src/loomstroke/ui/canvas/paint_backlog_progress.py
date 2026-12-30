"""Show the progress of a paint stroke that is still being painted after the pen lifted.

A fast oil or watercolor stroke on a large page can leave minutes of dabs to paint. Done
in one go on the GUI thread, that looked like a frozen app. The dialog keeps the app
responding, shows how far the stroke is, and lets the user stop and keep what is painted so far.
"""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import QCoreApplication, Qt
from PySide6.QtWidgets import QProgressDialog, QWidget

from ...core import paint_tool_session
from ..translations import translate_with_fallback

_STEPS = 1000


def _ts(text: str) -> str:
    return translate_with_fallback("__shared__", text)


class PaintBacklogProgress:
    """The ``backlog_progress`` callable of ``paint_tool_session``."""

    def __init__(self, parent: Callable[[], QWidget | None]) -> None:
        self._parent = parent
        self._dialog: QProgressDialog | None = None

    def __call__(self, done: int, total: int) -> bool:
        if done >= total:
            self._close()
            return True
        dialog = self._dialog
        if dialog is None:
            # Both texts are already in every locale's shared catalog.
            dialog = QProgressDialog(_ts("Paint Stroke"), _ts("Stop"), 0, _STEPS, self._parent())
            dialog.setWindowTitle(_ts("Paint Stroke"))
            # Modal: no new stroke, undo or document change can start under this one.
            dialog.setWindowModality(Qt.WindowModality.ApplicationModal)
            dialog.setMinimumDuration(0)
            dialog.setAutoClose(False)
            dialog.setAutoReset(False)
            self._dialog = dialog
            dialog.show()
        dialog.setValue(min(_STEPS - 1, done * _STEPS // max(1, total)))
        QCoreApplication.processEvents()
        return not dialog.wasCanceled()

    def _close(self) -> None:
        dialog, self._dialog = self._dialog, None
        if dialog is not None:
            dialog.close()
            dialog.deleteLater()


def install_paint_backlog_progress(parent: Callable[[], QWidget | None]) -> None:
    paint_tool_session.backlog_progress = PaintBacklogProgress(parent)
