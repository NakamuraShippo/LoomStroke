"""Keep the application alive while Flatten All or Merge Visible computes its pixels.

The merge is still one synchronous call. Around it the UI installs a waiter, so the pixels
are computed on a worker thread (`core/canvas_merge_worker.py`) and this module waits for
them on the GUI thread:

- At first it lets everything but user input through. The window keeps painting, and what
  the user does meanwhile is delivered after the merge, in order, so nothing can edit the
  layers or undo under it.
- A merge that takes longer gets a modal dialog with its progress and a Stop button.
  Stopping leaves the document as it was.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import Any

from PySide6.QtCore import QCoreApplication, QEventLoop, Qt
from PySide6.QtWidgets import QProgressDialog, QWidget

from ...core import canvas_merge_worker
from ..translations import translate_with_fallback

# A merge shorter than this shows no dialog.
QUIET = 1.0
# How long one wait for the worker lasts before the GUI thread looks at its events again.
SLICE = 0.005
_STEPS = 1000


class MergeWait:
    """The waiter of one merge action; `title` is its menu text."""

    def __init__(self, parent: Callable[[], QWidget | None], title: str) -> None:
        self._parent = parent
        self._title = title

    def __call__(self, job: canvas_merge_worker.Job[Any]) -> None:
        started = time.monotonic()
        dialog: QProgressDialog | None = None
        try:
            while not job.wait(SLICE):
                if dialog is None and time.monotonic() - started < QUIET:
                    QCoreApplication.processEvents(
                        QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents
                    )
                    continue
                if dialog is None:
                    dialog = self._open()
                done, total = job.progress()
                dialog.setValue(min(_STEPS - 1, done * _STEPS // total))
                QCoreApplication.processEvents()
                if dialog.wasCanceled():
                    job.stop()
                    return
        finally:
            if dialog is not None:
                dialog.close()
                dialog.deleteLater()

    def _open(self) -> QProgressDialog:
        # Both texts are already in every locale's shared catalog.
        title = translate_with_fallback("__shared__", self._title)
        stop = translate_with_fallback("__shared__", "Stop")
        dialog = QProgressDialog(title, stop, 0, _STEPS, self._parent())
        dialog.setWindowTitle(title)
        # Modal: no stroke, undo or document change can start under the merge.
        dialog.setWindowModality(Qt.WindowModality.ApplicationModal)
        dialog.setMinimumDuration(0)
        dialog.setAutoClose(False)
        dialog.setAutoReset(False)
        dialog.show()
        return dialog


def merging_responsively(
    parent: Callable[[], QWidget | None], title: str
) -> AbstractContextManager[None]:
    """Let the merges called inside the block compute off the GUI thread."""
    return canvas_merge_worker.waiting_with(MergeWait(parent, title))
