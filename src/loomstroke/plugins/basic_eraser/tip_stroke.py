"""The dabs of an eraser stroke with a tip, or with a flow below 100%.

The places of the dabs are fixed here, every `size * spacing` along the path, so that the
commands of one stroke never press the same dab twice. The round eraser at full flow keeps
its line coverage and does not come here.
"""

from __future__ import annotations

import math
from dataclasses import replace
from typing import Any

from ...core.eraser_tip import EraserTipBrush
from .eraser_tip_source import EraserTip, find_tip


def tip_brush(  # noqa: PLR0913 - the eraser's own settings
    size: float,
    opacity: float,
    hardness: float,
    spacing: float,
    flow: float,
    anti_alias: bool,
    tip: EraserTip | None,
) -> EraserTipBrush:
    """The brush of an eraser stroke with `tip` (None: the round tip) or a flow."""
    return EraserTipBrush(
        size=size,
        opacity=opacity,
        hardness=hardness,
        spacing=spacing,
        flow=flow,
        color=(255, 255, 255),
        anti_alias=anti_alias,
        dab_size=size / 2.0,
        hardness_mode=tip.hardness_mode if tip else "radial",
        round_tip=tip is None,
        tip_path=str(tip.path) if tip else "",
    )


class EraserTipStroke:
    def __init__(self, tool: Any) -> None:
        self._tool = tool
        self._last: Any = None
        self._carry = 0.0
        self._brush: EraserTipBrush | None = None

    def active(self) -> bool:
        settings = self._tool.settings
        return bool(settings.tip_id) or float(settings.flow) < 1.0

    def begin(self, point: Any) -> None:
        """The first dab lies where the stroke starts."""
        self._last = point
        self._carry = 0.0
        self._brush = self.make_brush()

    def add(self, point: Any) -> list[Any]:
        """The dabs from the previous input point up to `point`."""
        last, self._last = self._last, point
        if last is None:
            return [point]
        (x0, y0), (x1, y1) = last.pos, point.pos
        distance = math.hypot(x1 - x0, y1 - y0)
        if distance <= 0.0:
            return []
        step = max(1.0, float(self._tool.settings.size) * float(self._tool.settings.spacing))
        count = int((distance + self._carry) / step)
        dabs = []
        for index in range(1, count + 1):
            t = (index * step - self._carry) / distance
            dabs.append(
                replace(
                    point,
                    pos=(x0 + (x1 - x0) * t, y0 + (y1 - y0) * t),
                    pressure=last.pressure + (point.pressure - last.pressure) * t,
                )
            )
        self._carry = self._carry + distance - count * step
        return dabs

    def set_setting(self, key: str, value: Any) -> None:
        settings = self._tool.settings
        if key == "flow":
            try:
                number = float(value)
            except (TypeError, ValueError):
                return
            if math.isfinite(number):
                settings.flow = max(0.01, min(1.0, number))
        elif key == "tip_id":
            settings.tip_id = value if isinstance(value, str) else ""

    def brush(self) -> EraserTipBrush:
        if self._brush is None:
            self._brush = self.make_brush()
        return self._brush

    def make_brush(self) -> EraserTipBrush:
        settings = self._tool.settings
        return tip_brush(
            settings.size,
            settings.opacity,
            settings.hardness,
            settings.spacing,
            settings.flow,
            settings.anti_alias,
            find_tip(settings.tip_id),
        )
