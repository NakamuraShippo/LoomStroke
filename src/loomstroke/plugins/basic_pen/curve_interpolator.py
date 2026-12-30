"""Centripetal Catmull-Rom interpolation of pen input, and even stamp placement along it.

Pen input arrives as a polyline of tablet packets. On a fast, tight curve the packets are
far apart and a straight segment between them shows as a corner. The curve here passes
through every packet; its centripetal parameterisation (alpha = 0.5) neither loops nor
overshoots at a sharp turn. The span between two packets is known once the packet after
it arrives, so the drawn stroke runs one packet behind the pen until the release, which
flushes the last span.

Pure Python: no Qt, so the geometry is tested on its own.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from itertools import pairwise

from ...host_api import StrokePoint

# Packets closer than this are one point: equal points would make a zero knot interval.
DUPLICATE_DISTANCE = 1e-6
# Largest distance, in canvas pixels, between the curve and the polyline that stands for it.
MAX_CHORD_ERROR = 0.25
_INITIAL_PIECES = 4
_MAX_DEPTH = 12


def _lerp(a: float, b: float, u: float) -> float:
    return a + (b - a) * u


def lerp_point(start: StrokePoint, end: StrokePoint, u: float, pos: tuple[float, float]):
    """A point at *pos* whose pressure, tilt and time lie *u* of the way from start to end."""
    tilt = end.tilt
    if start.tilt is not None and end.tilt is not None:
        tilt = (_lerp(start.tilt[0], end.tilt[0], u), _lerp(start.tilt[1], end.tilt[1], u))
    time = end.time
    if start.time is not None and end.time is not None:
        time = _lerp(start.time, end.time, u)
    return StrokePoint(
        pos=pos, pressure=_lerp(start.pressure, end.pressure, u), tilt=tilt, time=time
    )


def _xy(point: StrokePoint) -> tuple[float, float]:
    return float(point.pos[0]), float(point.pos[1])


class _Span:
    """Barry-Goldman evaluation of the centripetal curve between p1 and p2."""

    def __init__(self, p0, p1, p2, p3) -> None:
        self.p = (p0, p1, p2, p3)
        t1 = math.dist(p0, p1) ** 0.5
        t2 = t1 + math.dist(p1, p2) ** 0.5
        t3 = t2 + math.dist(p2, p3) ** 0.5
        self.t = (0.0, t1, t2, t3)

    def at(self, t: float) -> tuple[float, float]:
        p0, p1, p2, p3 = self.p
        t0, t1, t2, t3 = self.t

        def mix(a, b, ta, tb):
            w = (t - ta) / (tb - ta)
            return (a[0] + (b[0] - a[0]) * w, a[1] + (b[1] - a[1]) * w)

        a1 = mix(p0, p1, t0, t1)
        a2 = mix(p1, p2, t1, t2)
        a3 = mix(p2, p3, t2, t3)
        b1 = mix(a1, a2, t0, t2)
        b2 = mix(a2, a3, t1, t3)
        return mix(b1, b2, t1, t2)

    def polyline(self, tolerance: float) -> list[tuple[float, float]]:
        """Vertices from p1 to p2, split until each piece is within *tolerance* of the curve."""
        t1, t2 = self.t[1], self.t[2]
        knots = [t1 + (t2 - t1) * i / _INITIAL_PIECES for i in range(_INITIAL_PIECES + 1)]
        points = [self.p[1]] + [self.at(k) for k in knots[1:-1]] + [self.p[2]]
        vertices = [points[0]]
        for i in range(_INITIAL_PIECES):
            self._refine(knots[i], knots[i + 1], points[i], points[i + 1], tolerance, 0, vertices)
        return vertices

    def _refine(self, ta, tb, a, b, tolerance, depth, out) -> None:
        tm = (ta + tb) / 2
        m = self.at(tm)
        if depth < _MAX_DEPTH and _distance_to_segment(m, a, b) > tolerance:
            self._refine(ta, tm, a, m, tolerance, depth + 1, out)
            self._refine(tm, tb, m, b, tolerance, depth + 1, out)
            return
        out.append(b)


def _distance_to_segment(p, a, b) -> float:
    dx, dy = b[0] - a[0], b[1] - a[1]
    length2 = dx * dx + dy * dy
    if length2 <= 0.0:
        return math.dist(p, a)
    u = max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / length2))
    return math.dist(p, (a[0] + dx * u, a[1] + dy * u))


def _reflect(a: tuple[float, float], b: tuple[float, float]) -> tuple[float, float]:
    """The virtual point beyond *a*, opposite *b*: 2a - b."""
    return (2 * a[0] - b[0], 2 * a[1] - b[1])


class CentripetalCurveInterpolator:
    """Turn pen packets into polylines through them, one finished span at a time.

    ``begin`` takes the pen-down packet, ``push`` each later packet, ``finish`` ends the
    stroke. ``push`` and ``finish`` return the spans completed by that call, each a list
    of points from its first packet to its second, in order, whose pressure, tilt and time
    follow the arc length between the two packets.
    """

    def __init__(self, tolerance: float = MAX_CHORD_ERROR) -> None:
        self.tolerance = tolerance
        self._window: list[StrokePoint] = []
        self._count = 0

    def begin(self, point: StrokePoint) -> None:
        self._window = [point]
        self._count = 1

    def reset(self) -> None:
        self._window = []
        self._count = 0

    def push(self, point: StrokePoint) -> list[list[StrokePoint]]:
        if not self._window:
            self.begin(point)
            return []
        if math.dist(_xy(self._window[-1]), _xy(point)) < DUPLICATE_DISTANCE:
            return []
        self._window = [*self._window[-3:], point]
        self._count += 1
        if self._count == 3:
            p0, p1, p2 = (_xy(p) for p in self._window)
            return [self._span(_reflect(p0, p1), self._window[0], self._window[1], p2)]
        if self._count >= 4:
            q0, q1, q2, q3 = self._window
            return [self._span(_xy(q0), q1, q2, _xy(q3))]
        return []

    def finish(self) -> list[list[StrokePoint]]:
        window, count = self._window, self._count
        self.reset()
        if count < 2:
            return []
        if count == 2:
            start, end = window
            return [[start, end]]
        a, b, c = window[-3:]
        return [self._span(_xy(a), b, c, _reflect(_xy(c), _xy(b)))]

    def _span(self, p0, start: StrokePoint, end: StrokePoint, p3) -> list[StrokePoint]:
        vertices = _Span(p0, _xy(start), _xy(end), p3).polyline(self.tolerance)
        lengths = [0.0]
        for a, b in pairwise(vertices):
            lengths.append(lengths[-1] + math.dist(a, b))
        total = lengths[-1]
        span = []
        for vertex, length in zip(vertices, lengths, strict=True):
            u = length / total if total > 0 else 1.0
            span.append(lerp_point(start, end, u, vertex))
        span[0], span[-1] = start, end
        return span


def place_stamps(
    polyline: Sequence[StrokePoint], step: float, accumulator: float
) -> tuple[list[StrokePoint], float]:
    """Stamps every *step* pixels of arc length along *polyline*, carrying *accumulator*.

    The accumulator is the arc length drawn since the last stamp, as in the pen's straight
    interpolation; each stamp's pressure, tilt and time are interpolated along its edge.
    """
    stamps: list[StrokePoint] = []
    for start, end in pairwise(polyline):
        sx, sy = _xy(start)
        dx, dy = end.pos[0] - sx, end.pos[1] - sy
        distance = math.hypot(dx, dy)
        if distance <= 0:
            continue
        count = int((distance + accumulator) / step)
        for i in range(1, count + 1):
            u = (i * step - accumulator) / distance
            stamps.append(lerp_point(start, end, u, (sx + dx * u, sy + dy * u)))
        accumulator = accumulator + distance - count * step
    return stamps, accumulator
