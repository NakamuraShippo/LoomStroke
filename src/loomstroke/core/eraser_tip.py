"""The tip and flow of the raster eraser.

An eraser with a tip, or with a flow below 100%, sends the places of its dabs instead of
the path of its line. Each dab is the pen's dab of the same tip: the tip mask times the
flow and the pressure. The dabs pile up source-over in the stroke's erase coverage, and
the strength of the eraser is applied to that coverage once, like the pen's opacity.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, replace
from itertools import pairwise
from typing import Any

import numpy as np
from numpy.typing import NDArray
from PySide6.QtCore import QRect

from .command_types import BrushSettings
from .native_cmyk.stroke_coverage_dabs import press_dabs


@dataclass(frozen=True)
class EraserTipBrush(BrushSettings):
    """`size` is the diameter of the eraser, `dab_size` the radius of its dab."""

    dab_size: float = 5.0
    hardness_mode: str = "radial"
    round_tip: bool = True
    # An empty path is the round tip, softened by the hardness.
    tip_path: str = ""


def is_tip_erase(brush: Any) -> bool:
    return isinstance(brush, EraserTipBrush)


class TipDabs:
    """The shape of a stamp command that the dab helpers read."""

    def __init__(self, points: Sequence[Any], brush: EraserTipBrush) -> None:
        self.points = list(points)
        self.brush = brush
        self.tip_path = brush.tip_path
        self.hardness_mode = brush.hardness_mode


def dab_places(points: Sequence[Any], step: float) -> list[Any]:
    """Dabs every `step` pixels along `points` (StrokePoints), the first at the start.

    The pressure between two points is interpolated linearly, like the eraser tool's dabs.
    """
    step = max(1.0, float(step))
    if not points:
        return []
    dabs = [points[0]]
    carry = 0.0
    for last, point in pairwise(points):
        distance = math.hypot(point.x - last.x, point.y - last.y)
        if distance <= 0.0:
            continue
        count = int((distance + carry) / step)
        for index in range(1, count + 1):
            t = (index * step - carry) / distance
            dabs.append(
                replace(
                    point,
                    x=last.x + (point.x - last.x) * t,
                    y=last.y + (point.y - last.y) * t,
                    pressure=last.pressure + (point.pressure - last.pressure) * t,
                )
            )
        carry = carry + distance - count * step
    return dabs


def press_eraser_dabs(
    canvas: Any,
    view: NDArray[np.uint8],
    bounds: QRect,
    points: Sequence[Any],
    brush: EraserTipBrush,
) -> None:
    """Pile the dabs of `points` source-over into the coverage `view` of `bounds`."""
    command = TipDabs(points, brush)
    if press_dabs(canvas, view, bounds, command.points, command, {}):
        return
    flow = max(0.0, min(1.0, float(brush.flow)))
    tone = (np.zeros(3, np.float32), brush.tone_range, brush.tone_gamma, 255.0)
    cache: dict[int, NDArray[Any]] = {}
    for point in command.points:
        canvas._stroke_stamp_brush().apply_stamp_point(
            view=view,
            bounds=bounds,
            point=point,
            brush=brush,
            tip_path=brush.tip_path,
            tone_params=tone,
            alpha_scale=flow,
            alpha_cache=cache,
            selection_alpha=None,
            layer_offset_x=bounds.x(),
            layer_offset_y=bounds.y(),
            hardness_mode=brush.hardness_mode,
        )
