"""Stroke target and input normalization helpers for ``SimpleCanvasService``."""

from __future__ import annotations

import logging
import math
from collections.abc import Sequence
from typing import Any

import numpy as np
from numpy.typing import NDArray
from PySide6.QtCore import QRect
from PySide6.QtGui import QColor, QImage

from loomstroke.core.commands import EraseCommand, StampBrushCommand
from loomstroke.core.japanese_text.linked_story import _locked

logger = logging.getLogger("loomstroke.core.canvas_service_simple")


class CanvasStrokeTargetService:
    """Resolve stroke targets and lightweight stroke input state."""

    def __init__(self, owner: Any) -> None:
        self._owner = owner

    def resolve_erase_target(self, cmd: EraseCommand) -> Any | None:
        owner = self._owner
        layer_id = getattr(cmd, "layer_id", None)
        layer = owner._get_layer_by_id(layer_id) if isinstance(layer_id, str) else None
        if layer is None:
            layer = owner._get_active_layer()
            if layer is None:
                logger.error("No active layer for erasing")
                return None

        if layer.layer_type == "vector" and not owner._mask_edit_flag:
            logger.info("Layer %s is vector; erase skipped", layer.name)
            return None
        if layer.locked:
            logger.info("Layer %s is locked; ignoring erase command", layer.name)
            return None
        if layer.alpha_lock:
            logger.info("Layer %s has alpha lock; erase blocked", layer.name)
            return None
        if layer.image is None:
            logger.error("Layer %s has no image buffer", layer.name)
            return None
        return layer

    @staticmethod
    def stroke_points_from_command(cmd: object) -> list[Any]:
        points = getattr(cmd, "points", []) or []
        return list(points)

    def apply_selection_clip(self, bounds: QRect) -> QRect | None:
        selection_mask, selection_bounds = self._owner._selection_clip_state()
        if selection_mask is None or selection_bounds is None:
            return bounds
        clipped = bounds.intersected(selection_bounds)
        if clipped.isEmpty():
            return None
        return clipped

    def resolve_paint_target(
        self, layer_id: str | None = None, *, mask_edit: bool | None = None
    ) -> Any | None:
        owner = self._owner
        layer = (
            owner._get_layer_by_id(layer_id) if layer_id is not None else owner._get_active_layer()
        )
        if layer is None:
            logger.error("No target layer for painting")
            return None
        if mask_edit is None:
            mask_edit = owner._mask_edit_flag or (
                layer.mask_edit_mode and layer.layer_mask is not None
            )
        if layer.layer_type not in ("raster", "mask") and not mask_edit:
            logger.info("Layer %s is not a raster edit target; paint skipped", layer.name)
            return None
        if _locked(owner, layer):
            logger.info("Layer %s is locked; ignoring paint command", layer.name)
            return None
        if layer.image is None and not (layer.mask_edit_mode and layer.layer_mask is not None):
            logger.error("Layer %s has no image buffer", layer.name)
            return None
        return layer

    @staticmethod
    def paint_color_from_brush(brush: Any) -> QColor:
        color = QColor(0, 0, 0)
        if hasattr(brush, "color") and brush.color and len(brush.color) >= 3:
            color = QColor(brush.color[0], brush.color[1], brush.color[2])
            if len(brush.color) >= 4:
                color.setAlpha(brush.color[3])
        return color

    def stamp_target_layer(self, cmd: StampBrushCommand) -> Any | None:
        return self.resolve_paint_target(cmd.layer_id)

    @staticmethod
    def stamp_points(cmd: StampBrushCommand) -> list[Any]:
        return list(getattr(cmd, "points", []))

    def stamp_bounds(self, points: list[Any], brush: Any) -> QRect | None:
        """Return the stamp bounds clipped to the selection, without any mask conversion."""
        bounds = self.compute_stamp_bounds(points, brush)
        if bounds is None:
            return None
        selection_mask, selection_bounds = self._owner._selection_clip_state()
        if selection_mask is not None and selection_bounds is not None:
            bounds = bounds.intersected(selection_bounds)
            if bounds.isEmpty():
                return None
        return bounds

    def selection_alpha_for_rect(
        self, rect: QRect
    ) -> tuple[NDArray[np.float32] | None, tuple[int, int]]:
        """Return the selection alpha of ``rect`` only, with the canvas origin of the array."""
        selection_mask, _ = self._owner._selection_clip_state()
        if selection_mask is None:
            return None, (0, 0)
        return selection_alpha_in_rect(selection_mask, rect)

    def stamp_bounds_and_selection_alpha(
        self,
        points: list[Any],
        brush: Any,
    ) -> tuple[QRect | None, NDArray[Any] | None]:
        owner = self._owner
        bounds = self.compute_stamp_bounds(points, brush)
        if bounds is None:
            return None, None

        selection_mask, selection_bounds = owner._selection_clip_state()
        if selection_mask is not None and selection_bounds is not None:
            bounds = bounds.intersected(selection_bounds)
            if bounds.isEmpty():
                return None, None

        selection_alpha = None
        if selection_mask is not None:
            mask_array = owner._selection_mask_to_numpy(selection_mask)
            if mask_array is not None:
                selection_alpha = mask_array.astype(np.float32) / 255.0
        return bounds, selection_alpha

    def compute_stroke_bounds(self, points: Sequence[Any], brush: Any) -> QRect | None:
        coordinates: list[tuple[float, float]] = []
        for point in points:
            coords = self.point_coordinates(point)
            if coords is not None:
                coordinates.append(coords)

        if not coordinates:
            return None

        size = float(getattr(brush, "size", 1.0) or 1.0)
        padding = int(max(2.0, size)) + 2
        xs = [c[0] for c in coordinates]
        ys = [c[1] for c in coordinates]
        min_x = min(xs) - padding
        max_x = max(xs) + padding
        min_y = min(ys) - padding
        max_y = max(ys) + padding

        width = max_x - min_x
        height = max_y - min_y
        if width <= 0 or height <= 0:
            return None

        rect = QRect(
            math.floor(min_x),
            math.floor(min_y),
            math.ceil(width),
            math.ceil(height),
        )
        return self.clamp_rect(rect)

    def compute_stamp_bounds(self, points: Sequence[Any], brush: Any) -> QRect | None:
        coordinates: list[tuple[float, float]] = []
        radii: list[float] = []
        size = float(getattr(brush, "size", 1.0) or 1.0)
        for point in points:
            coords = self.point_coordinates(point)
            if coords is None:
                continue
            pressure = max(0.0, min(1.0, float(getattr(point, "pressure", 1.0))))
            coordinates.append(coords)
            radii.append(size * pressure)

        if not coordinates:
            return None

        min_x = min(c[0] - r for c, r in zip(coordinates, radii, strict=False))
        max_x = max(c[0] + r for c, r in zip(coordinates, radii, strict=False))
        min_y = min(c[1] - r for c, r in zip(coordinates, radii, strict=False))
        max_y = max(c[1] + r for c, r in zip(coordinates, radii, strict=False))

        width = max_x - min_x
        height = max_y - min_y
        if width <= 0 or height <= 0:
            return None

        rect = QRect(
            math.floor(min_x),
            math.floor(min_y),
            math.ceil(width),
            math.ceil(height),
        )
        return self.clamp_rect(rect)

    @staticmethod
    def point_coordinates(point: Any) -> tuple[float, float] | None:
        if hasattr(point, "x") and hasattr(point, "y"):
            try:
                return float(point.x), float(point.y)
            except Exception:  # pragma: no cover - defensive
                return None
        pos = getattr(point, "pos", None)
        if (
            isinstance(pos, Sequence)
            and len(pos) >= 2
            and isinstance(pos[0], (int, float))
            and isinstance(pos[1], (int, float))
        ):
            return float(pos[0]), float(pos[1])
        return None

    def clamp_rect(self, rect: QRect) -> QRect | None:
        canvas_rect = QRect(0, 0, self._owner._width, self._owner._height)
        clamped = rect.intersected(canvas_rect)
        if clamped.isEmpty():
            return None
        return clamped


def selection_alpha_in_rect(
    mask: QImage, rect: QRect
) -> tuple[NDArray[np.float32], tuple[int, int]]:
    """Convert only ``rect`` of a selection mask to ``float32 / 255.0``.

    Returns the alpha and the canvas position of its first element. Slicing the
    result at ``[y - oy, x - ox]`` gives the same values as the full-canvas
    ``mask.astype(np.float32) / 255.0`` at ``[y, x]``, without copying or
    converting the rest of the mask.
    """
    image = mask
    if image.format() != QImage.Format.Format_Alpha8:
        image = image.convertToFormat(QImage.Format.Format_Alpha8)
    area = rect.intersected(QRect(0, 0, image.width(), image.height()))
    if area.isEmpty():
        height, width = max(0, rect.height()), max(0, rect.width())
        return np.zeros((height, width), dtype=np.float32), (rect.x(), rect.y())
    stride = image.bytesPerLine()
    buffer = memoryview(image.constBits())
    rows = np.frombuffer(buffer, dtype=np.uint8, count=stride * image.height()).reshape(
        image.height(), stride
    )
    region = rows[area.top() : area.bottom() + 1, area.left() : area.right() + 1]
    return region.astype(np.float32) / 255.0, (area.x(), area.y())
