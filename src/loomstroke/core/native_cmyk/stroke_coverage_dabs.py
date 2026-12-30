"""Press the dabs of one CMYK stamp command into its coverage in one call of the engine.

The geometry of a dab is that of `CanvasStrokeStampBrushService.apply_stamp_point`: the
same tip, size, rotation, place and tone. The engine composites all dabs source-over
in one call. Opacity applies later, against the first-touch native ink samples.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import numpy as np
from numpy.typing import NDArray
from PySide6.QtCore import QRect

from loomstroke.core.canvas_stroke_stamp_brush_service import scaled_tip
from loomstroke.core.commands_stroke import _load_tip_mask, _tone_color_for_pressure
from loomstroke.core.dab_mask_transform import DabMaskTransform
from loomstroke.core.dab_variation import DabVariation
from loomstroke.core.pen_taper_model import point_width_scale
from loomstroke.core.pressure_stroke_point import point_opacity_scale, point_tone_pressure
from loomstroke.engine.dabs import DAB_FIELDS, blend_dabs


def press_dabs(
    canvas: Any,
    view: NDArray[np.uint8],
    bounds: QRect,
    points: Sequence[Any],
    command: Any,
    alpha_cache: dict[int, NDArray[Any]],
) -> bool:
    """Press every point into `view`, which covers `bounds`.

    Return False, with `view` untouched, for a brush whose dabs are not plain coverage:
    the caller then presses them one at a time.
    """
    brush = command.brush
    if hasattr(brush, "color_mixing") or bool(getattr(brush, "texture_strength", 0.0)):
        return False
    hardness = float(getattr(brush, "hardness", 1.0))
    hardness_mode = command.hardness_mode
    if hardness_mode is None:
        hardness_mode = getattr(brush, "hardness_mode", "radial")
    alpha_scale = min(1.0, max(0.0, brush.flow))
    base = np.zeros(3, np.float32)
    left, top = bounds.x(), bounds.y()
    tips: list[NDArray[Any]] = []
    index_of: dict[int, int] = {}
    rows: list[tuple[float, ...]] = []
    tones: dict[float, tuple[Any, ...]] = {}
    for point in points:
        coords = canvas._point_coordinates(point)
        if coords is None or point_width_scale(point) <= 0.0:
            continue
        stamp_size = DabVariation.size(brush, point)
        tip = alpha_cache.get(stamp_size)
        if tip is None:
            mask = _load_tip_mask(command.tip_path, stamp_size, hardness, hardness_mode)
            if mask.size == 0:
                continue
            tip = scaled_tip(mask, brush, stamp_size, alpha_scale)
            alpha_cache[stamp_size] = tip
        tip = DabMaskTransform.rotate(tip, getattr(point, "tip_angle", 0.0))
        if tip.dtype != np.float32 or tip.ndim != 2:
            return False
        index = index_of.get(id(tip))
        if index is None:
            index = index_of[id(tip)] = len(tips)
            tips.append(np.ascontiguousarray(tip))
        pressure = point_tone_pressure(point)
        tone = tones.get(pressure)
        if tone is None:
            tone = tones[pressure] = tuple(
                _tone_color_for_pressure(base, brush.tone_range, brush.tone_gamma, 255.0, pressure)[
                    [2, 1, 0]
                ]
            )
        rows.append(
            (
                index,
                round(coords[0] - tip.shape[1] / 2.0) - left,
                round(coords[1] - tip.shape[0] / 2.0) - top,
                *tone,
                point_opacity_scale(point),
            )
        )
    if rows:
        dabs = np.array(rows, np.float32).reshape(-1, DAB_FIELDS)
        blend_dabs(view, view.shape[1], view.shape[0], tips, dabs, over=True)
    return True
