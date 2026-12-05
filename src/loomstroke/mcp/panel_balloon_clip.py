"""Native body outline against the same panel geometry that defines the content clip."""

from __future__ import annotations

import math
from dataclasses import dataclass

from PySide6.QtGui import QTransform

from loomstroke.core.comic_panels.convex_clip import inset_polygon
from loomstroke.core.comic_panels.metadata import read_frame_layer
from loomstroke.core.comic_panels.models import Point, Rect
from loomstroke.plugins.comic_tools.balloon_objects import decorative_body_outline
from loomstroke.plugins.comic_tools.model import BalloonRecord


def _ink_rect(outline) -> Rect:
    path, radius = outline
    return path.boundingRect().adjusted(-radius, -radius, radius, radius).getRect()


def rect_inside_panel(body_rect, panel_rect) -> bool:
    """Whether the whole body lies inside the panel (half a pixel of tolerance)."""
    return (
        body_rect[0] >= panel_rect[0] - 0.5
        and body_rect[1] >= panel_rect[1] - 0.5
        and body_rect[0] + body_rect[2] <= panel_rect[0] + panel_rect[2] + 0.5
        and body_rect[1] + body_rect[3] <= panel_rect[1] + panel_rect[3] + 0.5
    )


def clamp_rect_to_panel(body_rect, panel_rect):
    if rect_inside_panel(body_rect, panel_rect):
        return tuple(body_rect)
    x, y, width, height = body_rect
    px, py, pw, ph = panel_rect
    x = px + (pw - width) / 2 if width > pw else min(max(x, px), px + pw - width)
    y = py + (ph - height) / 2 if height > ph else min(max(y, py), py + ph - height)
    return (x, y, width, height)


@dataclass(frozen=True)
class BalloonPanelClip:
    bounds: Rect
    inset: float = 0.0
    polygon: tuple[Point, ...] = ()

    @classmethod
    def from_state(cls, state, panel_id):
        record = state.panel_records.get(panel_id)
        frame = read_frame_layer(record.metadata) if record else None
        inset = frame.clip_inset_px if frame else 0.0
        region = state.panel_polygons.get(panel_id)
        polygon = inset_polygon(region.points, inset) if region else ()
        return cls(state.panel_rects[panel_id], inset, polygon)

    def _inner_rect(self):
        x, y, w, h = self.bounds
        return x + self.inset, y + self.inset, w - 2 * self.inset, h - 2 * self.inset

    def clamp(self, record: BalloonRecord):
        outline = decorative_body_outline(record)
        ink = _ink_rect(outline) if outline else record.body_rect
        x, y, _, _ = clamp_rect_to_panel(ink, self._inner_rect() if outline else self.bounds)
        bx, by, width, height = record.body_rect
        return (bx + (x - ink[0]), by + (y - ink[1]), width, height)

    def contains(self, record: BalloonRecord) -> bool:
        outline = decorative_body_outline(record)
        if outline is None:
            return rect_inside_panel(record.body_rect, self.bounds)
        if not self.polygon:
            return rect_inside_panel(_ink_rect(outline), self._inner_rect())
        path, radius = outline
        for a, b in zip(self.polygon, self.polygon[1:] + self.polygon[:1], strict=True):
            dx, dy = b[0] - a[0], b[1] - a[1]
            length = math.hypot(dx, dy)
            nx, ny = -dy / length, dx / length
            # Turn the inward edge normal into the X axis. Qt measures the exact
            # cubic extrema there, so an empty corner of the body's box never clips it.
            projected = QTransform(nx, -ny, ny, nx, 0, 0).map(path)
            if projected.boundingRect().left() - radius < nx * a[0] + ny * a[1] - 0.5:
                return False
        return True
