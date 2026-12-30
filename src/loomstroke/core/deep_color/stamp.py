"""Tip brush strokes on a deep colour layer, pressed by the engine in 16 bits.

The dabs are the ones the 8-bit stamp brush presses: the same tip masks at the same
sizes, places, colours and strengths. The engine lays them on the 16-bit pixels, so the
coverage of a tip keeps its own steps instead of the 256 of a byte.
"""

from __future__ import annotations

from typing import Any

import numpy as np
from numpy.typing import NDArray

from loomstroke.core.commands import (
    _load_tip_mask,
    _tone_color_for_pressure,
    _tone_params_from_brush,
)
from loomstroke.core.dab_mask_transform import DabMaskTransform
from loomstroke.core.dab_variation import DabVariation
from loomstroke.core.depth_surface import resolve_linked_depth_field
from loomstroke.core.eraser_tip import TipDabs
from loomstroke.core.pen_taper_model import point_width_scale
from loomstroke.core.pressure_stroke_point import point_opacity_scale, point_tone_pressure

from .edit_guard import refuse
from .stroke import draw_on, target

_FULL = 65535.0
# Index of the tip, x and y of its first value, red, green, blue, strength.
_FIELDS = 7


def stamp(canvas: Any, command: Any) -> bool:
    """Press a tip brush command. False: nothing was drawn."""
    brush = command.brush
    if getattr(brush, "texture_strength", 0.0) or getattr(brush, "color_mixing", 0.0):
        refuse(canvas, "Brush texture and colour mixing")
        return False
    layer = target(canvas, canvas._stamp_target_layer(command))
    points = canvas._stamp_points(command)
    if layer is None or not points or not command.tip_path:
        return False
    if resolve_linked_depth_field(canvas, layer, (canvas._width, canvas._height)) is not None:
        refuse(canvas, "Brush on a depth surface")
        return False
    opacity = max(0.0, min(1.0, float(brush.opacity)))
    strength = max(0.0, min(1.0, float(brush.flow)))
    if opacity <= 0.0 or strength <= 0.0:
        return False
    tips, dabs = _dabs(canvas, command, points, strength)
    if not len(dabs):
        return False
    _place(dabs, layer)
    return draw_on(
        canvas,
        layer,
        "Stamp Brush",
        lambda ink, _before: ink.stamp(tips, dabs, over=True),
        opacity,
    )


def erase(canvas: Any, command: Any) -> bool:
    """Press the dabs of an eraser with a tip or a flow. False: nothing was erased."""
    brush = command.brush
    layer = target(canvas, canvas._resolve_erase_target(command))
    points = canvas._stroke_points_from_command(command)
    if layer is None or not points:
        return False
    opacity = max(0.0, min(1.0, float(brush.opacity)))
    strength = max(0.0, min(1.0, float(brush.flow)))
    if opacity <= 0.0 or strength <= 0.0:
        return False
    tips, dabs = _dabs(canvas, TipDabs(points, brush), points, strength)
    if not len(dabs):
        return False
    _place(dabs, layer)
    return draw_on(
        canvas,
        layer,
        "Erase Stroke",
        lambda ink, _before: ink.stamp(tips, dabs, over=True),
        opacity,
        erase=True,
    )


def _place(dabs: NDArray[np.float32], layer: Any) -> None:
    """Move the corners of the dabs from the page into the pixels of a moved layer."""
    dabs[:, 1] -= np.float32(layer.offset_x)
    dabs[:, 2] -= np.float32(layer.offset_y)


def _tip(command: Any, size: int, strength: float) -> NDArray[np.float32] | None:
    """The mask `apply_stamp_point` builds for a dab of `size`."""
    brush = command.brush
    mode = command.hardness_mode
    if mode is None:
        mode = getattr(brush, "hardness_mode", "radial")
    mask = _load_tip_mask(command.tip_path, size, float(getattr(brush, "hardness", 1.0)), mode)
    if mask.size == 0:
        return None
    if getattr(brush, "round_tip", False):
        yy, xx = np.mgrid[0:size, 0:size]
        radius = size / 2
        mask = mask * (((xx + 0.5 - radius) ** 2 + (yy + 0.5 - radius) ** 2) <= radius**2)
    return np.ascontiguousarray(mask * strength, dtype=np.float32)


def _dabs(
    canvas: Any, command: Any, points: list[Any], strength: float
) -> tuple[list[NDArray[np.float32]], NDArray[np.float32]]:
    """The tips and the rows of the engine for the dabs `apply_stamp_point` presses."""
    brush = command.brush
    base_color, tone_range, tone_gamma, white = _tone_params_from_brush(brush, white_level=255.0)
    sized: dict[int, NDArray[np.float32] | None] = {}
    tips: list[NDArray[np.float32]] = []
    index: dict[int, int] = {}
    rows = np.zeros((len(points), _FIELDS), np.float32)
    count = 0
    for point in points:
        coords = canvas._point_coordinates(point)
        if coords is None or point_width_scale(point) <= 0.0:
            continue
        size = DabVariation.size(brush, point)
        if size not in sized:
            sized[size] = _tip(command, size, strength)
        tip = sized[size]
        if tip is None:
            continue
        angle = getattr(point, "tip_angle", 0.0)
        if abs(angle) >= 0.01:
            tip = np.ascontiguousarray(DabMaskTransform.rotate(tip, angle), dtype=np.float32)
        if id(tip) not in index:
            index[id(tip)] = len(tips)
            tips.append(tip)
        color = getattr(point, "dab_color", None)
        tone = _tone_color_for_pressure(
            base_color if color is None else np.array(color, dtype=np.float32),
            tone_range,
            tone_gamma,
            white,
            point_tone_pressure(point),
        )
        red, green, blue = (float(value) / 255.0 * _FULL for value in tone[:3])
        rows[count] = (
            index[id(tip)],
            round(coords[0] - tip.shape[1] / 2.0),
            round(coords[1] - tip.shape[0] / 2.0),
            red,
            green,
            blue,
            point_opacity_scale(point),
        )
        count += 1
    return tips, np.ascontiguousarray(rows[:count])
