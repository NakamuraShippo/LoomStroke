"""Pen and eraser strokes on a deep colour layer, drawn by the engine in 16 bits.

The segments are the ones the 8-bit pen and eraser draw: the same widths, colours and
strengths from the same points. The engine weighs their edges in the depth of the layer
instead of the 256 steps of a painter.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from itertools import pairwise
from typing import Any

import numpy as np
from numpy.typing import NDArray
from PySide6.QtCore import QRect
from PySide6.QtGui import QImage

from loomstroke.core.canvas_stroke_draw_primitive_service import CanvasStrokeDrawPrimitiveService
from loomstroke.core.pen_taper_model import point_width_scale
from loomstroke.core.pressure_stroke_point import point_opacity_scale, point_tone_pressure
from loomstroke.core.raster_history_commit import record_raster_history
from loomstroke.core.stroke_coverage import stroke_opacity, stroke_state
from loomstroke.engine.tiles import new_tile_layer

from .display import refresh_rectangle
from .edit_guard import refuse
from .placement import lies_on_page
from .tile_edit import DeepColorTileCommand

logger = logging.getLogger(__name__)

_FULL = 65535.0
# x1, y1, x2, y2, radius, red, green, blue, strength.
_FIELDS = 9


def paint(canvas: Any, command: Any) -> bool:
    """Draw a pen command. False: nothing was drawn."""
    brush = command.brush
    if getattr(brush.blend_mode, "value", brush.blend_mode) != "normal" or (
        getattr(brush, "color_mixing", 0.0) != 0
    ):
        refuse(canvas, "Brush blend mode")
        return False
    layer = target(canvas, canvas._resolve_paint_target(command.layer_id))
    points = canvas._stroke_points_from_command(command)
    if layer is None or not points:
        return False
    segments = _pen_segments(canvas, points, brush)
    return _draw(canvas, layer, "Pen Stroke", segments, stroke_opacity(brush))


def erase(canvas: Any, command: Any) -> bool:
    """Draw an eraser command. False: nothing was erased."""
    brush = command.brush
    layer = target(canvas, canvas._resolve_erase_target(command))
    points = canvas._stroke_points_from_command(command)
    strength = max(0.0, min(1.0, float(getattr(brush, "opacity", 1.0))))
    if layer is None or not points or strength <= 0:
        return False
    return _draw(
        canvas,
        layer,
        "Erase Stroke",
        _eraser_segments(points, brush),
        strength,
        erase=True,
        hardness=max(0.0, min(1.0, float(getattr(brush, "hardness", 1.0)))),
        anti_alias=bool(getattr(brush, "anti_alias", True)),
    )


def target(canvas: Any, layer: Any) -> Any | None:
    """`layer` when a stroke can be drawn on its 16-bit pixels where they lie."""
    if layer is None or getattr(layer, "deep_color", None) is None or layer.image is None:
        return None
    if not lies_on_page(layer, (int(canvas._width), int(canvas._height))) or layer.mask_edit_mode:
        refuse(canvas, "Stroke on a moved layer")
        return None
    return layer


def _pen_segments(canvas: Any, points: list[Any], brush: Any) -> NDArray[np.float32]:
    """The segments `draw_paint_stroke` draws, with its widths, tones and strengths."""
    shape = CanvasStrokeDrawPrimitiveService
    color = canvas._paint_color_from_brush(brush)
    _pen, base_size, _base_alpha, base_rgb, tone_range, tone_gamma = (
        canvas._prepare_paint_stroke_profile(brush, color)
    )
    # Keep flow in full precision. The painter's base alpha is rounded to a byte.
    flow = max(0.0, min(1.0, float(getattr(brush, "flow", 1.0))))
    pairs = list(pairwise(points)) if len(points) > 1 else [(points[0], points[0])]
    rows = np.zeros((len(pairs), _FIELDS), np.float32)
    count = 0
    for first, second in pairs:
        if first is second:
            pressure = shape.paint_point_pressure(first)
            taper = point_width_scale(first)
        else:
            pressure = shape.paint_segment_pressure(first, second)
            taper = (point_width_scale(first) + point_width_scale(second)) * 0.5
        if taper <= 0.0:
            continue
        width_scale, alpha_scale = shape.paint_tilt_scale(first, second)
        width = (
            max(0.01, base_size * pressure * width_scale * taper)
            if taper < 1.0
            else max(0.5, base_size * pressure * width_scale)
        )
        opacity = (point_opacity_scale(first) + point_opacity_scale(second)) * 0.5
        tone = max(0.0, min(1.0, (point_tone_pressure(first) + point_tone_pressure(second)) * 0.5))
        # The tone of `paint_tone_color`, without rounding it to 256 steps.
        factor = (1.0 - tone_range) + tone_range * tone**tone_gamma
        red, green, blue = (
            (value * factor + 255.0 * (1.0 - factor)) / 255.0 * _FULL for value in base_rgb
        )
        strength = flow * alpha_scale * opacity * _FULL
        rows[count] = (
            first.x,
            first.y,
            second.x,
            second.y,
            width / 2.0,
            red,
            green,
            blue,
            strength,
        )
        count += 1
    return rows[:count]


def _eraser_segments(points: list[Any], brush: Any) -> NDArray[np.float32]:
    """The segments of the 8-bit eraser: whole coordinates and whole widths."""
    size = max(1, int(getattr(brush, "size", 10)))
    pairs = list(pairwise(points)) if len(points) > 1 else [(points[0], points[0])]
    rows = np.zeros((len(pairs), _FIELDS), np.float32)
    for row, (first, second) in zip(rows, pairs, strict=True):
        first_pressure = getattr(first, "pressure", 1.0) or 1.0
        second_pressure = getattr(second, "pressure", 1.0) or 1.0
        pressure = (
            first_pressure if first is second else max(0.1, (first_pressure + second_pressure) / 2)
        )
        row[:5] = (
            int(first.x),
            int(first.y),
            int(second.x),
            int(second.y),
            max(1, int(size * pressure)) / 2.0,
        )
        row[8] = _FULL
    return rows


def _selection(canvas: Any, layer: Any) -> tuple[QImage | None, bool]:
    """The selection as one byte a pixel of the layer, and whether it can be used.

    The selection covers the page; a moved layer gets it where the page lies on it.
    """
    mask, bounds = canvas._selection_clip_state()
    if mask is None or bounds is None:
        return None, True
    if mask.format() != QImage.Format.Format_Alpha8:
        mask = mask.convertToFormat(QImage.Format.Format_Alpha8)
    width, height = int(canvas._width), int(canvas._height)
    if (mask.width(), mask.height()) != (width, height):
        return mask, False
    deep = layer.deep_color
    x, y = -int(layer.offset_x), -int(layer.offset_y)
    if (x, y, deep.width, deep.height) == (0, 0, width, height):
        return mask, True
    placed = QImage(deep.width, deep.height, QImage.Format.Format_Alpha8)
    placed.fill(0)
    rows = np.frombuffer(placed.bits(), np.uint8).reshape(deep.height, placed.bytesPerLine())
    page = np.frombuffer(mask.constBits(), np.uint8).reshape(height, mask.bytesPerLine())
    rows[y : y + height, x : x + width] = page[:, :width]
    return placed, True


def _draw(
    canvas: Any,
    layer: Any,
    label: str,
    segments: NDArray[np.float32],
    opacity: float,
    *,
    erase: bool = False,
    **options: Any,
) -> bool:
    if not len(segments):
        return False
    rows = np.array(segments, np.float32)
    # The segments are on the page; a moved layer holds that place elsewhere.
    rows[:, [0, 2]] -= np.float32(layer.offset_x)
    rows[:, [1, 3]] -= np.float32(layer.offset_y)
    return draw_on(
        canvas,
        layer,
        label,
        lambda ink, before: ink.stroke(rows, erase_mask_for=before if erase else None, **options),
        opacity,
        erase=erase,
    )


def draw_on(
    canvas: Any,
    layer: Any,
    label: str,
    draw: Callable[[Any, Any], Any],
    opacity: float,
    *,
    erase: bool = False,
) -> bool:
    """Accumulate ink, then composite its changed area over the original tiles.

    `draw(ink, before)` returns the changed rectangle (x, y, width, height) or None. Only
    the page is drawn on: the pixels a moved layer holds off the page stay as they are.
    """
    if opacity <= 0.0:
        return False
    mask, usable = _selection(canvas, layer)
    if not usable:
        refuse(canvas, "Stroke with a selection of another size")
        return False
    clip: dict[str, Any] = {}
    if mask is not None:
        clip = {"selection": mask.constBits(), "selection_stride": mask.bytesPerLine()}
    deep = layer.deep_color
    tiles = deep.tiles
    before, ink = stroke_state(
        canvas,
        ("deep", layer.id, id(tiles), erase, opacity, bool(layer.alpha_lock)),
        lambda: (tiles.snapshot(), new_tile_layer(deep.pixel_format, deep.width, deep.height)),
    )
    tiles.begin()
    try:
        changed = _on_page(canvas, layer, draw(ink, before))
        if changed is not None:
            tiles.apply_coverage(
                before,
                ink,
                changed,
                opacity,
                erase=erase,
                keep_alpha=bool(layer.alpha_lock),
                **clip,
            )
    except BaseException:
        canvas._stroke_coverage = None
        tiles.rollback()
        raise
    delta = tiles.commit()
    if changed is None or not delta:
        return False
    x, y, width, height = changed
    refresh_rectangle(layer.image, tiles, x, y, width, height)
    layer.texture_version += 1
    rect = QRect(x + layer.offset_x, y + layer.offset_y, width, height)
    if canvas._in_transaction:
        canvas._stroke_painting_active = True
    recorded = _record(canvas, layer, label, delta, rect)
    if not recorded:
        # Rejected ink must not reappear in the next command's rectangle.
        canvas._stroke_coverage = None
    canvas._recompose_region(rect)
    if recorded and not canvas._in_transaction:
        canvas._emit_layer_content_changed(layer, rect, {"command": "paint"})
    return recorded


def _on_page(canvas: Any, layer: Any, changed: Any) -> Any:
    """The part of the changed rectangle (in the layer's pixels) that lies on the page.

    A rectangle that leaves the layer is passed on as it is, for the engine to refuse.
    """
    if changed is None:
        return None
    rect = QRect(*(int(value) for value in changed))
    if not QRect(0, 0, layer.deep_color.width, layer.deep_color.height).contains(rect):
        return changed
    page = QRect(
        -int(layer.offset_x), -int(layer.offset_y), int(canvas._width), int(canvas._height)
    )
    part = rect.intersected(page)
    if part.isEmpty():
        return None
    return [part.x(), part.y(), part.width(), part.height()]


def _record(canvas: Any, layer: Any, label: str, delta: Any, rect: QRect) -> bool:
    """One Undo step a stroke: a later segment joins the step of the open transaction."""
    stroke = _open_stroke(canvas, layer)
    if stroke is not None:
        try:
            stroke.delta = stroke.delta.followed_by(delta)
        except RuntimeError:
            # Something else moved the tiles in between: keep this part as a step of its own.
            logger.warning("A deep colour stroke could not join its earlier part", exc_info=True)
        else:
            stroke.cover(rect)
            return True
    command = DeepColorTileCommand(layer.id, delta)
    command.cover(rect)

    def restore() -> None:
        if command._executed and not command.revert(canvas):
            raise RuntimeError("Could not restore a rejected deep colour stroke")

    return record_raster_history(
        canvas, lambda: canvas._record_history_command(label, command), restore
    )


def _open_stroke(canvas: Any, layer: Any) -> DeepColorTileCommand | None:
    group = canvas._active_history_group if canvas._in_transaction else None
    entries = getattr(group, "entries", None)
    command = getattr(entries[-1], "command", None) if entries else None
    if (
        isinstance(command, DeepColorTileCommand)
        and command.layer_id == layer.id
        and command._executed
    ):
        return command
    return None
