"""Join a CLIP ellipse and its tail into one editable ink outline."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence

from loomstroke.plugins.vector_tools.common import Anchor, VectorPath

from .model import BalloonRecord

_WIDTH_FACTOR = 1.1
CLIP_TAIL_CURVE_KEY = "clip_tail_curve"
Point = tuple[float, float]
TailSides = tuple[tuple[Point, ...], tuple[Point, ...]]


def imported_tail_parameters(
    rect: tuple[float, float, float, float],
    base: tuple[Point, Point],
    tip: Point,
    curve: tuple[Point, ...] = (),
) -> tuple[float, float, TailSides | None] | None:
    """Fit both attachments, and store curved edges relative to their chords."""
    x, y, width, height = rect
    rx, ry = width / 2, height / 2
    cx, cy = x + rx, y + ry
    tx, ty = (tip[0] - cx) / rx, (tip[1] - cy) / ry
    angle = math.atan2(ty, tx)
    if curve:
        middle = len(curve) // 2
        sides = (_spline_side(curve[: middle + 1]), _spline_side(curve[middle:][::-1]))
    else:
        sides = ((base[0], tip), (base[1], tip))
    attachments = []
    for side in sides:
        normalized = tuple(((px - cx) / rx, (py - cy) / ry) for px, py in side)
        crossing = _ellipse_crossing(normalized)
        if crossing is None:
            return None
        index, (ex, ey) = crossing
        offset = math.remainder(math.atan2(ey, ex) - angle, math.tau)
        edge = (cx + ex * rx, cy + ey * ry)
        attachments.append((offset, _relative_side(edge, tip, side[index:-1])))
    (left, first), (right, second) = sorted(attachments)
    if not 0.001 < right - left < math.pi:
        return None
    return (
        (right - left) / (2 * _WIDTH_FACTOR),
        (right + left) / (2 * math.tau),
        (first, second) if curve else None,
    )


def _ellipse_crossing(side: Sequence[Point]) -> tuple[int, Point] | None:
    for index, (px, py) in enumerate(side[1:], 1):
        if px * px + py * py <= 1:
            continue
        if any(x * x + y * y <= 1 for x, y in side[index + 1 :]):
            return None
        bx, by = side[index - 1]
        dx, dy = px - bx, py - by
        a = dx * dx + dy * dy
        b = bx * dx + by * dy
        # Solve the one outward crossing from the last inside sample.
        t = (-b + math.sqrt(max(0.0, b * b + a * (1 - bx * bx - by * by)))) / a
        return index, (bx + t * dx, by + t * dy)
    return None


def _spline_side(points: Sequence[Point]) -> tuple[Point, ...]:
    padded = (points[0], *points, points[-1])
    samples = []
    for index in range(len(points) - 1):
        p0, p1, p2, p3 = padded[index : index + 4]
        for step in range(12):
            t = step / 12
            samples.append(
                (
                    _catmull_rom(p0[0], p1[0], p2[0], p3[0], t),
                    _catmull_rom(p0[1], p1[1], p2[1], p3[1], t),
                )
            )
    return (*samples, points[-1])


def _catmull_rom(a: float, b: float, c: float, d: float, t: float) -> float:
    slope = c - a
    quadratic = 2 * a - 5 * b + 4 * c - d
    cubic = 3 * b - a - 3 * c + d
    return b + 0.5 * t * (slope + t * (quadratic + t * cubic))


def _relative_side(start: Point, end: Point, points: Sequence[Point]) -> tuple[Point, ...]:
    x, y = start
    dx, dy = end[0] - x, end[1] - y
    size = dx * dx + dy * dy
    if size <= 1e-12:
        return ()
    return tuple(
        (((px - x) * dx + (py - y) * dy) / size, ((py - y) * dx - (px - x) * dy) / size)
        for px, py in points
    )


def _read_side(side: object) -> tuple[Point, ...] | None:
    if not isinstance(side, (list, tuple)) or len(side) > 64:
        return None
    points: list[Point] = []
    for point in side:
        if (
            not isinstance(point, (list, tuple))
            or len(point) != 2
            or not all(type(v) in (int, float) and abs(v) <= 32 for v in point)
        ):
            return None
        points.append((point[0], point[1]))
    return tuple(points)


def clip_tail_curve(metadata: Mapping[str, object]) -> TailSides | None:
    raw = metadata.get(CLIP_TAIL_CURVE_KEY)
    if not isinstance(raw, (list, tuple)) or len(raw) != 2:
        return None
    first, second = map(_read_side, raw)
    return (first, second) if first is not None and second is not None else None


def _side_anchors(start: Point, end: Point, side: Sequence[Point]) -> list[Anchor]:
    x, y = start
    dx, dy = end[0] - x, end[1] - y
    return [
        Anchor((x + dx * along - dy * across, y + dy * along + dx * across))
        for along, across in side
    ]


def attached_ellipse_outline(record: BalloonRecord) -> VectorPath | None:
    x, y, width, height = record.body_rect
    if not record.tail.enabled or min(width, height) <= 0:
        return None
    rx, ry = width / 2, height / 2
    cx, cy = x + rx, y + ry
    px, py = record.tail.target
    tx, ty = (px - cx) / rx, (py - cy) / ry
    if tx * tx + ty * ty <= 1:
        return None
    center = math.atan2(ty, tx) + record.tail_base_offset * math.tau
    half = min(math.pi / 2, max(0.001, record.tail.width_ratio * _WIDTH_FACTOR))
    start, arc = center + half, math.tau - 2 * half
    segments = math.ceil(arc / (math.pi / 2))
    step = arc / segments
    handle = 4 / 3 * math.tan(step / 4)
    anchors = []
    for index in range(segments + 1):
        angle = start + index * step
        sin, cos = math.sin(angle), math.cos(angle)
        dx, dy = -rx * sin * handle, ry * cos * handle
        anchors.append(
            Anchor(
                (cx + rx * cos, cy + ry * sin),
                kind="smooth" if 0 < index < segments else "corner",
                h_in=(-dx, -dy) if index else None,
                h_out=(dx, dy) if index < segments else None,
            )
        )
    curve = clip_tail_curve(record.metadata)
    tip = record.tail.target
    if curve is not None:
        first = _side_anchors(anchors[-1].pos, tip, curve[0])
        second = _side_anchors(anchors[0].pos, tip, curve[1])
        return VectorPath(anchors=[*anchors, *first, Anchor(tip), *reversed(second)], closed=True)
    return VectorPath(anchors=[*anchors, Anchor(tip)], closed=True)
