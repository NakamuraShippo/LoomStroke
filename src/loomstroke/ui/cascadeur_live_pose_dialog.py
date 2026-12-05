"""Modeless controls for a live Cascadeur figure pose on the canvas."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from PySide6.QtCore import QEvent, Qt, QTimer
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QLabel, QVBoxLayout, QWidget

from loomstroke.core.drawing_figures.cascadeur_pose import retarget_cascadeur_pose
from loomstroke.core.drawing_figures.model import FigurePose
from loomstroke.core.drawing_figures.presets import preset_pose
from loomstroke.platform.cascadeur_pose_receiver import (
    CASCADEUR_SUBSCRIPTION_PORT,
    CascadeurPoseReceiver,
)

from .drawing_figure_add import figure_text

logger = logging.getLogger(__name__)

_TITLE = "Cascadeur Live Pose"
_WAITING = "Waiting for Cascadeur…"
_RECEIVING = "Receiving Cascadeur pose"
_PAUSED = "Cascadeur connection paused"
_APPLYING = "Applying edit."
_RECEIVE_ERROR = "Could not start Cascadeur pose receiver."
_RENDER_ERROR = "Could not render Cascadeur pose."
_APPLY_ERROR = "Could not apply Cascadeur pose."
_TARGET_CHANGED = "The drawing figure changed. Reopen the Cascadeur preview."


class CascadeurLivePoseDialog(QDialog):
    def __init__(
        self,
        original_pose: FigurePose,
        target_is_current: Callable[[], bool],
        show_pose: Callable[[FigurePose], bool],
        clear_preview: Callable[[], None],
        apply_pose: Callable[[FigurePose], bool],
        parent: QWidget,
        *,
        target_layer: Any,
        can_apply_pose: Callable[[], bool],
    ) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self._target_is_current = target_is_current
        self._target_layer = target_layer
        self._show_pose = show_pose
        self._clear_preview = clear_preview
        self._apply_pose = apply_pose
        self._can_apply_pose = can_apply_pose
        self._reference = replace(
            preset_pose(original_pose.model, "arms_out"),
            translation=original_pose.translation,
            hand_rotations=original_pose.hand_rotations,
            assistance=original_pose.assistance,
        )
        self._preview_pose: FigurePose | None = None
        self._close_result: int | None = None
        self._status_source = _WAITING
        self._receiver: CascadeurPoseReceiver | None = None
        self.destroyed.connect(clear_preview)

        layout = QVBoxLayout(self)
        self._target_name = QLabel(self)
        self._target_name.setTextFormat(Qt.TextFormat.PlainText)
        self._target_name.setText(self._target_layer.name)
        self._target_name.setWordWrap(True)
        layout.addWidget(self._target_name)
        self._status = QLabel(self)
        self._status.setWordWrap(True)
        layout.addWidget(self._status)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self)
        self._close_button = buttons.button(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self._translate()

        self._timer = QTimer(self)
        self._timer.setInterval(50)
        self._timer.timeout.connect(self._tick)
        try:
            self._receiver = CascadeurPoseReceiver(subscription_port=CASCADEUR_SUBSCRIPTION_PORT)
        except OSError as error:
            self._status.setToolTip(str(error))
            self._set_status(_RECEIVE_ERROR)
        else:
            self.destroyed.connect(self._receiver.close)
            self._timer.start()

    def targets(self, layer: Any) -> bool:
        return self._target_layer is layer

    def _tick(self) -> None:
        if self._target_name.text() != self._target_layer.name:
            self._target_name.setText(self._target_layer.name)
        if self._close_result is not None:
            self._finish_close(self._close_result)
        else:
            self._poll()

    def _poll(self) -> None:
        if not self._target_is_current():
            self._stop(_TARGET_CHANGED)
            return
        receiver = self._receiver
        if receiver is None:
            return
        try:
            frame = receiver.poll()
        except OSError as error:
            self._status.setToolTip(str(error))
            self._close_receiver()
            self._set_status(_RECEIVE_ERROR)
            return
        if frame is None:
            if not receiver.connected and self._preview_pose is not None:
                self._set_status(_PAUSED)
            return

        try:
            pose = retarget_cascadeur_pose(frame, self._reference)
            if pose != self._preview_pose and not self._show_pose(pose):
                self._stop(_TARGET_CHANGED)
                return
        except (ValueError, RuntimeError, OSError):
            logger.exception("Could not render a Cascadeur pose preview")
            self._stop(_RENDER_ERROR)
            return
        self._preview_pose = pose
        self._set_status(_RECEIVING)

    def _finish_close(self, result: int) -> None:
        pose = self._preview_pose
        if pose is not None and self._target_is_current():
            if not self._can_apply_pose():
                # Keep this pose separate from any in-progress stroke or edit.
                self._set_status(_APPLYING)
                if not self._timer.isActive():
                    self._timer.start()
                return
            try:
                applied = self._apply_pose(pose)
            except (ValueError, RuntimeError, OSError):
                logger.exception("Could not keep the final Cascadeur pose")
                applied = False
            if not applied:
                self._close_result = None
                self._stop(_APPLY_ERROR)
                return
        self._timer.stop()
        self._preview_pose = None
        self._clear_preview()
        super().done(result)

    def _stop(self, status: str) -> None:
        self._close_receiver()
        self._preview_pose = None
        self._clear_preview()
        self._set_status(status)

    def _close_receiver(self) -> None:
        self._timer.stop()
        if self._receiver is not None:
            self._receiver.close()
            self._receiver = None

    def done(self, result: int) -> None:
        if self._close_result is None:
            if self._receiver is not None:
                self._poll()  # Drain the last frame that arrived before closing.
            self._close_receiver()
            self._close_result = result
        self._finish_close(self._close_result)

    def _set_status(self, source: str) -> None:
        if source != self._status_source:
            self._status_source = source
            self._status.setText(figure_text(source))

    def _translate(self) -> None:
        self.setWindowTitle(figure_text(_TITLE))
        self._status.setText(figure_text(self._status_source))
        self._close_button.setText(figure_text("Close"))
        self._close_button.setToolTip(
            figure_text("The last received pose is kept when you close this window.")
        )

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802
        super().changeEvent(event)
        if event.type() == QEvent.Type.LanguageChange:
            self._translate()
