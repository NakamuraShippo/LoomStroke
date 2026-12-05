"""Pose controls and guide exports for a selected drawing figure layer."""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from pathlib import Path
from typing import Any

from PySide6.QtCore import QEvent, QPoint
from PySide6.QtGui import QAction
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from loomstroke.core.add_generated_image_layer_command import AddGeneratedImageLayerCommand
from loomstroke.core.channels.channel_pixel_policy import ChannelPixelPolicy
from loomstroke.core.document_capture_guard import is_document_capture_blocked
from loomstroke.core.drawing_figures.add_command import select_created_layer
from loomstroke.core.drawing_figures.commands import SetDrawingFigurePoseCommand
from loomstroke.core.drawing_figures.guide_links import GuideKind, guide_metadata
from loomstroke.core.drawing_figures.hand_joints import HAND_JOINTS, hand_side
from loomstroke.core.drawing_figures.model import JOINTS, FigurePose, pose_from_layer
from loomstroke.core.drawing_figures.openpose_command import AddFigureOpenPoseLayerCommand
from loomstroke.core.drawing_figures.posing import reset_pose_part, toggle_pin
from loomstroke.core.drawing_figures.rotation_posing import rotate_joint

from .canvas.cascadeur_pose_preview import CascadeurCanvasPosePreview
from .canvas.wgpu_backend.types import WgpuBackendError
from .cascadeur_live_pose_dialog import CascadeurLivePoseDialog
from .drawing_figure_add import figure_text as tr
from .drawing_figure_guide_renderer import figure_guide_projection, render_figure_guide
from .drawing_figure_guide_sync import bind_figure_guide_sync
from .drawing_figure_hand_editor import open_hand_editor
from .drawing_figure_pose_preset_controls import DrawingFigurePosePresetControls
from .drawing_figure_translations import ROTATION_HINT
from .three_d_preview_renderer import ThreeDPreviewRenderer
from .translations import TranslationBinder

logger = logging.getLogger(__name__)


class DrawingFigureToolbarWidget(QWidget):
    def __init__(  # noqa: PLR0915 - widget layout construction
        self, controller: Any, parent: QWidget | None = None
    ) -> None:
        super().__init__(parent)
        self.controller = controller
        self._syncing = False
        interaction = self._figure_interaction()
        if interaction is not None:
            interaction.selection_changed.connect(self._selection_changed)
        self._translation_binder = TranslationBinder(tr)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        bottom = QHBoxLayout()
        self.user_pose_presets = DrawingFigurePosePresetControls(self, self)
        menu = self.user_pose_presets.menu
        menu.addSeparator()
        self.cascadeur_live_action = QAction(menu)
        self.cascadeur_live_action.setCheckable(True)
        self._bind(self.cascadeur_live_action.setText, "Cascadeur Live Pose")
        self.cascadeur_live_action.triggered.connect(self._toggle_cascadeur_live_pose)
        menu.addAction(self.cascadeur_live_action)
        menu.aboutToShow.connect(self._sync_cascadeur_live_action)
        self.presets = self.user_pose_presets.presets
        layout.addWidget(self.user_pose_presets)
        layout.addLayout(bottom)
        bottom.setSpacing(4)
        self.joints = QComboBox(self)
        for key in JOINTS:
            self.joints.addItem(tr(key.replace("_", " ").title()), key)
        self.joints.currentIndexChanged.connect(self.select_joint)
        bottom.addWidget(self.joints)
        self.angles: list[QDoubleSpinBox] = []
        for axis in ("X", "Y", "Z"):
            bottom.addWidget(QLabel(axis, self))
            spin = QDoubleSpinBox(self)
            spin.setRange(-170, 170)
            spin.setSuffix("°")
            spin.setSingleStep(5)
            spin.setFixedWidth(70)
            spin.editingFinished.connect(self.change_angles)
            bottom.addWidget(spin)
            self.angles.append(spin)
        self.pin_button = QToolButton(self)
        self.pin_button.setText("📌")
        self.pin_button.setCheckable(True)
        self._bind(self.pin_button.setToolTip, "Pin / unpin joint")
        self.pin_button.clicked.connect(self.pin_selected)
        bottom.addWidget(self.pin_button)
        self.hand_button = QPushButton(self)
        self._bind(self.hand_button.setText, "Edit selected hand")
        self.hand_button.clicked.connect(lambda: open_hand_editor(self))
        bottom.addWidget(self.hand_button)
        self.reset_button = QPushButton(self)
        self._bind(self.reset_button.setText, "Reset selected part")
        self.reset_button.clicked.connect(self.reset_selected_part)
        bottom.addWidget(self.reset_button)
        self.assist = QCheckBox(self)
        self._bind(self.assist.setText, "Pose assistance")
        self.assist.toggled.connect(self.set_assistance)
        bottom.addWidget(self.assist)
        self.help_button = QToolButton(self)
        self.help_button.setText("?")
        self._bind(self.help_button.setToolTip, ROTATION_HINT)
        bottom.addWidget(self.help_button)
        bottom.addStretch(1)

    def _bind(self, setter: Any, source: str) -> None:
        self._translation_binder.register(setter, source)

    def _selection_changed(self, _joint: str) -> None:
        self.sync_from_layer(self._layer())

    def _layer(self) -> Any:
        return self.controller._active_3d_layer()

    def _figure_interaction(self) -> Any:
        return getattr(self.controller._interaction_controller(), "figure", None)

    def sync_from_layer(self, layer: Any) -> None:
        pose = pose_from_layer(layer)
        self.setVisible(pose is not None and self.controller.interaction_mode() == "pose")
        if pose is None:
            return
        self._syncing = True
        try:
            self.setEnabled(not bool(getattr(layer, "locked", False)))
            self.assist.setChecked(pose.assistance > 0)
            interaction = self._figure_interaction()
            joint = interaction.selected_joint if interaction else str(self.joints.currentData())
            self.hand_button.setEnabled(hand_side(joint) is not None)
            hand_joint = joint in HAND_JOINTS
            if hand_joint:
                joint = f"{hand_side(joint)}_wrist"
            self.joints.setCurrentIndex(self.joints.findData(joint))
            for spin, value in zip(self.angles, pose.rotations.get(joint, (0, 0, 0)), strict=True):
                spin.setEnabled(not hand_joint)
                spin.setValue(value)
            self.pin_button.setEnabled(joint.endswith(("wrist", "ankle")))
            self.pin_button.setChecked(joint in pose.pins)
        finally:
            self._syncing = False
        editor = getattr(self.controller, "_figure_hand_editor", None)
        if editor is not None:
            editor.sync()
        self.user_pose_presets.refresh()

    def _submit(self, pose: Any) -> bool:
        layer = self._layer()
        if layer is None or pose_from_layer(layer) is None:
            return False
        interaction = self._figure_interaction()
        if interaction is not None:
            interaction.cancel()
        ok = bool(self.controller._canvas.submit(SetDrawingFigurePoseCommand(layer.id, pose)))
        self.sync_from_layer(layer)
        return ok

    def _cascadeur_viewport(self) -> QWidget:
        owner = getattr(self.controller, "_canvas_widget", None)
        return owner if isinstance(owner, QWidget) else self.window()

    @property
    def _cascadeur_live_dialog(self) -> CascadeurLivePoseDialog | None:
        # A tool change can delete and rebuild this toolbar while the viewport stays open.
        dialogs = self._cascadeur_viewport().findChildren(CascadeurLivePoseDialog)
        return next((dialog for dialog in dialogs if not dialog.isHidden()), None)

    def _sync_cascadeur_live_action(self) -> None:
        dialog = self._cascadeur_live_dialog
        self.cascadeur_live_action.setChecked(dialog is not None and dialog.targets(self._layer()))

    def _toggle_cascadeur_live_pose(self) -> None:
        dialog = self._cascadeur_live_dialog
        if dialog is not None and dialog.targets(self._layer()):
            dialog.close()
        else:
            self._open_cascadeur_live_pose()
        self._sync_cascadeur_live_action()

    def _open_cascadeur_live_pose(self) -> bool:
        layer = self._layer()
        original = pose_from_layer(layer)
        if original is None or layer.locked:
            return False
        existing = self._cascadeur_live_dialog
        if existing is not None:
            if existing.targets(layer):
                existing.raise_()
                existing.activateWindow()
                return True
            existing.close()
            if self._cascadeur_live_dialog is not None:
                # A stroke or another edit may still own the undo history.
                existing.raise_()
                existing.activateWindow()
                return False
            original = pose_from_layer(layer)
            if self._layer() is not layer or original is None or layer.locked:
                return False
        interaction = self._figure_interaction()
        if interaction is not None:
            interaction.cancel()
        controller = self.controller
        canvas = controller._canvas
        layer_id = layer.id
        scene, metadata = layer.scene_3d, layer.gen_3d

        def target_is_current() -> bool:
            return (
                controller._canvas is canvas
                and canvas._get_layer_by_id(layer_id) is layer
                and not layer.locked
                and layer.scene_3d is scene
                and layer.gen_3d is metadata
            )

        def apply_pose(pose: FigurePose) -> bool:
            return pose == original or bool(
                canvas.submit(SetDrawingFigurePoseCommand(layer_id, pose))
            )

        def can_apply_pose() -> bool:
            return (
                not canvas._in_transaction
                and canvas._active_history_group is None
                and not is_document_capture_blocked(canvas)
            )

        viewport = self._cascadeur_viewport()
        preview = CascadeurCanvasPosePreview(canvas, layer, viewport, target_is_current)
        dialog = CascadeurLivePoseDialog(
            original,
            target_is_current,
            preview.show,
            preview.close,
            apply_pose,
            viewport,
            target_layer=layer,
            can_apply_pose=can_apply_pose,
        )
        dialog.finished.connect(self._sync_cascadeur_live_action)
        dialog.move(viewport.mapToGlobal(QPoint(16, 16)))
        dialog.show()
        return True

    def apply_preset(self) -> bool:
        return self.user_pose_presets.apply_selected()

    def set_assistance(self, enabled: bool) -> None:
        if not self._syncing:
            pose = pose_from_layer(self._layer())
            if pose is not None:
                self._submit(replace(pose, assistance=0.5 if enabled else 0.0))

    def reset_selected_part(self) -> bool:
        layer = self._layer()
        joint = str(self.joints.currentData())
        if layer is None or getattr(layer, "locked", False) or joint not in JOINTS:
            return False
        interaction = self._figure_interaction()
        if interaction is not None:
            interaction.cancel()
        pose = pose_from_layer(layer)
        return bool(pose is not None and self._submit(reset_pose_part(pose, joint)))

    def select_joint(self, _index: int) -> None:
        if self._syncing:
            return
        interaction = self._figure_interaction()
        if interaction is not None:
            interaction.select_joint(str(self.joints.currentData()))
        self.sync_from_layer(self._layer())

    def pin_selected(self) -> None:
        pose = pose_from_layer(self._layer())
        if pose is not None:
            self._submit(toggle_pin(pose, str(self.joints.currentData())))

    def change_angles(self) -> None:
        if self._syncing:
            return
        pose = pose_from_layer(self._layer())
        if pose is not None:
            joint = str(self.joints.currentData())
            self._submit(rotate_joint(pose, joint, tuple(spin.value() for spin in self.angles)))

    def _export_payload(self) -> Any:
        interaction = self._figure_interaction()
        if interaction is not None:
            interaction.cancel()
        projection = figure_guide_projection(self.controller._canvas, self._layer())
        return projection.openpose() if projection is not None else None

    def add_openpose_layer(self) -> bool:
        return self._add_guide_layer("openpose")

    def add_depth_layer(self) -> bool:
        return self._add_guide_layer("depth")

    def _add_guide_layer(self, kind: GuideKind) -> bool:
        canvas = self.controller._canvas
        layer = self._layer()
        if layer is None or layer.locked or canvas._in_transaction:
            return False
        interaction = self._figure_interaction()
        if interaction is not None:
            interaction.cancel()
        projection = (
            None if is_document_capture_blocked(canvas) else figure_guide_projection(canvas, layer)
        )
        if projection is None:
            return False
        renderer = ThreeDPreviewRenderer()
        try:
            image = render_figure_guide(projection, kind, renderer)
        except WgpuBackendError:
            logger.exception("Could not render drawing figure depth")
            QMessageBox.warning(
                self, tr("Depth"), tr("Could not create a depth map from this figure.")
            )
            return False
        finally:
            renderer.release()
        if image.isNull():
            return False
        pixels = ChannelPixelPolicy.pixels(image, straight=True)
        command: AddGeneratedImageLayerCommand
        if kind == "openpose":
            command = AddFigureOpenPoseLayerCommand(pixels, layer.id)
        else:
            command = AddGeneratedImageLayerCommand(
                pixels, f"{layer.name} {tr('Depth')}", guide_metadata(layer.id, kind), locked=True
            )
        if not canvas.submit(command):
            return False
        guide = canvas._get_layer_by_id(command.layer_id)
        if kind == "depth":
            select_created_layer(canvas, guide, layer)
        sync = bind_figure_guide_sync(canvas, self._cascadeur_viewport())
        if sync is not None:
            sync.remember_created(guide, layer.id, kind, projection)
        return True

    def export_pose(self, kind: str) -> bool:
        if kind != "json":
            return False
        payload = self._export_payload()
        if payload is None:
            return False
        path, _selected = QFileDialog.getSaveFileName(
            self,
            tr("Export OpenPose"),
            f"pose.{kind}",
            "JSON (*.json)",
        )
        if not path:
            return False
        try:
            Path(path).write_text(json.dumps(payload, indent=2), encoding="utf-8")
            return True
        except (OSError, ValueError) as error:
            QMessageBox.warning(
                self, tr("Export OpenPose"), tr("Could not export OpenPose") + "\n" + str(error)
            )
            return False

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802
        super().changeEvent(event)
        if event.type() == QEvent.Type.LanguageChange:
            self._translation_binder.retranslate()
            for index, key in enumerate(JOINTS):
                self.joints.setItemText(index, tr(key.replace("_", " ").title()))
