"""Compose a transformed selection at its original position in the layer stack."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any

import numpy as np
from PySide6.QtCore import QRect
from PySide6.QtGui import QImage, QPainter, QPainterPath

from loomstroke.core.canvas_layer_bounds_service import CanvasLayerBoundsService
from loomstroke.core.canvas_models import SelectionStateSnapshot
from loomstroke.core.command_types import LayerTransform, SelectionRect
from loomstroke.core.selection_clipboard import SelectionPayload
from loomstroke.core.selection_projective_composite import composite_projective_qimage
from loomstroke.core.selection_state import build_selection_state_snapshot


@dataclass(slots=True)
class SelectionLayerFrame:
    layer_id: str
    image: QImage
    offset_x: int
    offset_y: int
    transform: LayerTransform
    # GPU four-corner frames share one base image; each position has its own key.
    key: int | None = None
    projective: Any = None

    @property
    def display_key(self) -> int:
        return self.key if self.key is not None else self.image.cacheKey()

    @classmethod
    def capture(cls, layer: Any, *, provisional_cut: Any = None) -> SelectionLayerFrame:
        # Qt shares the original storage until the provisional cut detaches it.
        image = layer.image.convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
        if provisional_cut is not None:
            # Entry from another transform mode can leave a provisional cut.
            x, y, _, _ = provisional_cut.payload.bounds
            with QPainter(image) as painter:
                painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
                painter.drawImage(
                    x - layer.offset_x, y - layer.offset_y, provisional_cut.payload.image
                )
        return cls(layer.id, image, layer.offset_x, layer.offset_y, layer.transform)

    def compose(
        self,
        payload: SelectionPayload,
        pixels: np.ndarray,
        mask: np.ndarray,
        bounds: SelectionRect,
        *,
        binary: bool,
        duplicate: bool = False,
        additive: bool = True,
        page_bounds: QRect | None = None,
    ) -> SelectionLayerFrame:
        result = replace(self, image=QImage(self.image))
        if page_bounds is not None:
            required = page_bounds.united(QRect(*payload.bounds)).united(QRect(*bounds))
            CanvasLayerBoundsService.expand_to_rect(result, required)
        if not composite_projective_qimage(
            result.image,
            payload,
            pixels,
            mask,
            bounds,
            offset=(result.offset_x, result.offset_y),
            binary=binary,
            duplicate=duplicate,
            additive=additive,
            replace_preview_backing=True,
        ):
            raise RuntimeError("Unable to compose selection preview")
        return result

    def apply_to_layers(self, layers: tuple, *, for_display: bool = False) -> tuple:
        def visit(layer):
            if layer.id == self.layer_id:
                image_key = self.display_key
                return replace(
                    layer,
                    image=self.image,
                    texture_version=-image_key,
                    selection_preview_image_key=image_key if for_display else None,
                    projective_preview=self.projective if for_display else None,
                    offset_x=self.offset_x,
                    offset_y=self.offset_y,
                    transform=self.transform,
                    initial_dirty_rect=None,
                    initial_upload_key=None,
                )
            if layer.children:
                return replace(layer, children=[visit(child) for child in layer.children])
            return layer

        return tuple(visit(layer) for layer in layers)


class SelectionLayerPreview:
    def __init__(self, original: SelectionLayerFrame):
        self.original = self.current = original
        # Marching ants of a GPU frame until the sampled selection replaces them.
        self.outline: QPainterPath | None = None

    def publish(self, canvas: Any, frame: SelectionLayerFrame) -> None:
        self.current = frame
        canvas._selection_layer_preview = self
        canvas._selection_preview_image = frame.image
        # The scene already contains these pixels at the layer's depth.
        canvas._selection_preview_bounds = None

    def snapshot_for_native_display(self, canvas: Any) -> SelectionStateSnapshot | None:
        """Share, rather than copy per present, the images behind a GPU frame.

        GPU frames reuse one base image and replace the selection mask as a unit, as
        four-corner frames do. CPU frames keep the copying snapshot (``None``).
        """
        if self.current.projective is None:
            return None
        return build_selection_state_snapshot(canvas, share_images=True)

    def clear(self, canvas: Any) -> None:
        if getattr(canvas, "_selection_layer_preview", None) is self:
            canvas._selection_layer_preview = None
            if canvas._selection_preview_image is self.current.image:
                canvas._selection_preview_image = None


class ProjectiveLayerPreview(SelectionLayerPreview):
    """Keep the native viewport on its last submitted pixels and outline until release is ready."""

    def __init__(self, original: SelectionLayerFrame, mask: QImage | None, bounds: QRect | None):
        super().__init__(original)
        self._presented = (original, mask, bounds)
        self.held: tuple[SelectionLayerFrame, QImage | None, QRect | None] | None = None

    def mark_presented(
        self, frame: SelectionLayerFrame, mask: QImage | None, bounds: QRect | None
    ) -> None:
        if self.held is None and frame is self.current:
            self._presented = (frame, mask, bounds)

    def hold_presented(self) -> None:
        self.held = self._presented

    def snapshot_for_native_display(self, canvas: Any) -> SelectionStateSnapshot:
        # Each published image owns its pixels; future frames replace it as a unit.
        return build_selection_state_snapshot(canvas, share_images=True)
