"""Arc-length parameterization of an open, constant-width cubic ribbon."""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
from numpy.polynomial import polynomial as poly
from numpy.typing import NDArray

from .selection_mesh import _inverse_bilinear
from .selection_spine_fold import folded_cell_maps
from .vector_correction.arc_length_table import ArcLengthTable

Point = tuple[float, float]
Bounds = tuple[int, int, int, int]
_Floats = NDArray[np.float64]
_MAX_DEPTH = 10
_PIXEL_ERROR = 0.125
_SPEED_EPS = 1e-8


@dataclass(frozen=True)
class Spine:
    controls: tuple[Point, Point, Point, Point]
    width: int
    height: int
    vertical: bool
    half_width: float


def straight_spine(bounds: Bounds, vertical: bool | None = None) -> Spine:
    x, y, w, h = bounds
    if vertical is None:
        vertical = h > w
    if vertical:
        start, delta, half_width = (x + w / 2, float(y)), (0, h), w / 2
    else:
        start, delta, half_width = (float(x), y + h / 2), (w, 0), h / 2

    def point(t: float) -> Point:
        return start[0] + delta[0] * t, start[1] + delta[1] * t

    return Spine((start, point(1 / 3), point(2 / 3), point(1)), w, h, vertical, half_width)


def _cross(first: _Floats, second: _Floats) -> _Floats:
    return first[..., 0] * second[..., 1] - first[..., 1] * second[..., 0]


class _Cubic:
    def __init__(self, points: _Floats, half_width: float) -> None:
        self.origin = points[0]
        self.half_width = half_width
        # Power coefficients of velocity. Evaluate the position relative to p0
        # to keep precision when the shape is far from the document origin.
        edges = np.diff(points, axis=0)
        self.v0, self.v1, self.v2 = (
            3 * edges[0],
            6 * (edges[1] - edges[0]),
            3 * (edges[2] - 2 * edges[1] + edges[0]),
        )

    def sections(
        self, times: _Floats, *, incoming: bool = False
    ) -> tuple[_Floats, NDArray[np.bool_]]:
        t = times[..., None]
        centers = self.origin + t * (self.v0 + t * (self.v1 / 2 + t * self.v2 / 3))
        velocity = self.v0 + t * (self.v1 + t * self.v2)
        speed = np.linalg.norm(velocity, axis=-1)
        acceleration = self.v1 + 2 * t * self.v2
        turn = np.abs(_cross(velocity, acceleration)) * abs(self.half_width)
        stationary = speed <= _SPEED_EPS
        folded = stationary | (turn >= speed**3 * (1 - 1e-8))
        if stationary.any():
            # Use the one-sided Taylor tangent when a control coincides with
            # its anchor. A second-order zero has the same tangent on either side.
            limit = acceleration * np.where((t == 1) | incoming, -1, 1)
            limit = np.where(
                (np.linalg.norm(limit, axis=-1) <= _SPEED_EPS)[..., None], self.v2, limit
            )
            velocity = np.where(stationary[..., None], limit, velocity)
            speed = np.linalg.norm(velocity, axis=-1)
        offset = (self.half_width / np.maximum(speed, _SPEED_EPS))[..., None] * np.stack(
            (-velocity[..., 1], velocity[..., 0]), axis=-1
        )
        return np.stack((centers - offset, centers + offset), axis=-2), folded

    def strip_sections(self, times: _Floats) -> tuple[_Floats, NDArray[np.bool_]]:
        sections, folded = self.sections(times)
        # At a reversal the incoming and outgoing normals differ. Duplicate
        # that station so both adjacent strips retain their full width.
        if folded[1:-1].any():
            incoming, _ = self.sections(times, incoming=True)
            reversals = np.flatnonzero((incoming != sections).any(axis=(-1, -2)))
            reversals = reversals[(reversals > 0) & (reversals < len(times) - 1)]
            sections = np.insert(sections, reversals, incoming[reversals], axis=0)
            folded = np.insert(folded, reversals, True)
        return sections, folded

    def critical_times(self) -> _Floats:
        """Include curvature extrema and speed minima even in very short folds."""
        vx, vy = np.stack((self.v0, self.v1, self.v2)).T
        speed2 = poly.polyadd(poly.polymul(vx, vx), poly.polymul(vy, vy))
        dspeed2 = poly.polyder(speed2)
        turn = poly.polysub(poly.polymul(vx, poly.polyder(vy)), poly.polymul(vy, poly.polyder(vx)))
        # k = turn / speed2**1.5
        extrema = poly.polysub(
            2 * poly.polymul(poly.polyder(turn), speed2), 3 * poly.polymul(turn, dspeed2)
        )
        times = [0.0, 1.0]
        for equation in (dspeed2, extrema):
            for root in poly.polyroots(equation):
                if abs(root.imag) < 1e-7 and 0 < root.real < 1:
                    times.append(float(root.real))
        return np.unique(np.round(times, 10))

    def flatten(self) -> _Floats:
        """Bound the deviation of both rails at quarter, half and three-quarter points."""
        times = self.critical_times()
        for _depth in range(_MAX_DEPTH):
            a, b = times[:-1], times[1:]
            sections, _ = self.sections(times)
            fractions = np.array([0.25, 0.5, 0.75])
            probes = a[:, None] + (b - a)[:, None] * fractions
            actual, _ = self.sections(probes)
            linear = (
                sections[:-1, None]
                + np.diff(sections, axis=0)[:, None] * fractions[None, :, None, None]
            )
            error = np.max(np.linalg.norm(actual - linear, axis=-1), axis=(1, 2))
            split = error > _PIXEL_ERROR
            if not split.any():
                break
            times = np.sort(np.concatenate((times, probes[split, 1])))
        return times


def _strip_cells(sections: _Floats) -> tuple[_Floats, _Floats]:
    quads = np.stack((sections[:-1, 0], sections[1:, 0], sections[1:, 1], sections[:-1, 1]), axis=1)
    return quads, np.concatenate((quads.min(axis=1), quads.max(axis=1)), axis=1)


def _overlapping_cells(quads: _Floats, limits: _Floats) -> set[int]:
    """Sweep cell bounding boxes, then test convex polygons on their separating axes."""
    invalid: set[int] = set()
    active: list[int] = []
    for i in map(int, np.argsort(limits[:, 0])):
        left, top, _, bottom = limits[i]
        active = [j for j in active if limits[j, 2] >= left]
        candidates = [
            j for j in active if abs(j - i) > 1 and limits[j, 3] >= top and limits[j, 1] <= bottom
        ]
        if candidates:
            others = quads[candidates]
            first = np.broadcast_to(quads[i], others.shape)
            edges = np.concatenate(
                (np.roll(first, -1, axis=1) - first, np.roll(others, -1, axis=1) - others), axis=1
            )
            first_proj = _cross(edges[:, :, None], first[:, None])
            other_proj = _cross(edges[:, :, None], others[:, None])
            separate = (first_proj.max(axis=2) < other_proj.min(axis=2)) | (
                other_proj.max(axis=2) < first_proj.min(axis=2)
            )
            for j in np.asarray(candidates)[~separate.any(axis=1)]:
                invalid.update((int(i), int(j)))
        active.append(i)
    return invalid


@dataclass(frozen=True, eq=False)
class SpineGeometry:
    shape: Spine
    centerline: tuple[Point, ...]
    invalid_segments: tuple[int, ...]
    stretch: float
    bounds: Bounds
    _quads: NDArray[np.float64]
    _limits: NDArray[np.float64]
    _arc: NDArray[np.float64]
    _folded_cells: NDArray[np.bool_]

    @property
    def valid(self) -> bool:
        return self.stretch > 0 and self.shape.half_width != 0 and min(self.bounds[2:]) > 0

    def gpu_cells(self) -> tuple[NDArray[np.float64], NDArray[np.float64]] | None:
        """Cell corners and arc stations of a strip whose cells neither fold nor overlap.

        Corner ``k`` of cell ``i`` sits at ``(u, v)`` = (0, 0), (1, 0), (1, 1), (0, 1);
        ``u`` runs from station ``i`` to ``i + 1``. ``None`` leaves the strip to the CPU,
        which resolves folds and overlaps per pixel.
        """
        if not self.valid or self.invalid_segments or self._folded_cells.any():
            return None
        return self._quads, self._arc

    def _band_limits(
        self, candidates: NDArray[np.intp], y: int, bottom: int
    ) -> tuple[_Floats, _Floats]:
        """Clip each edge against a horizontal slab before allocating its coordinate arrays."""
        quads = self._quads[candidates]
        following = np.roll(quads, -1, axis=1)
        a, b = quads[..., 1], following[..., 1]
        visible = (np.maximum(a, b) >= y) & (np.minimum(a, b) <= bottom)
        dy = b - a
        slope = np.divide(
            following[..., 0] - quads[..., 0], dy, out=np.zeros_like(dy), where=dy != 0
        )
        # Clamping each endpoint includes horizontal edges and fully contained edges.
        xa = quads[..., 0] + (a.clip(y, bottom) - a) * slope
        xb = following[..., 0] + (b.clip(y, bottom) - b) * slope
        return (
            np.min(np.where(visible, np.minimum(xa, xb), np.inf), axis=1),
            np.max(np.where(visible, np.maximum(xa, xb), -np.inf), axis=1),
        )

    def inverse_map(
        self, bounds: Bounds
    ) -> tuple[NDArray[np.float32], NDArray[np.float32], NDArray[np.bool_]]:
        """Map document pixel centers in one tile into cropped source pixel coordinates."""
        x, y, w, h = bounds
        map_x = np.full((h, w), -2.0, dtype=np.float32)
        map_y = np.full_like(map_x, -2)
        inside = np.zeros((h, w), dtype=bool)
        if not self.valid:
            return map_x, map_y, inside
        # Prefer stronger filter support; ties at crossings select the later
        # source station. The same rule applies to both roots of a folded cell.
        support = np.zeros_like(map_x)
        long_size = self.shape.height if self.shape.vertical else self.shape.width
        cross_size = self.shape.width if self.shape.vertical else self.shape.height
        left, top, right, bottom = self._limits.T
        candidates = np.flatnonzero((right > x) & (left < x + w) & (bottom > y) & (top < y + h))
        band_left, band_right = self._band_limits(candidates, y, y + h)
        # A fold can protrude beyond the four boundary edges of the cell.
        folded = self._folded_cells[candidates]
        band_left[folded], band_right[folded] = left[candidates[folded]], right[candidates[folded]]
        for i, low, high in zip(candidates, band_left, band_right, strict=True):
            if self._arc[i + 1] == self._arc[i]:
                continue
            x0, x1 = max(x, math.floor(low)), min(x + w, math.ceil(high))
            y0, y1 = max(y, math.floor(top[i])), min(y + h, math.ceil(bottom[i]))
            if x0 >= x1 or y0 >= y1:
                continue
            # Use the same cell-local origin in every tile so clipping or band
            # boundaries cannot change the float32 inverse solve.
            origin_x, origin_y = math.floor(left[i]), math.floor(top[i])
            corners = self._quads[i] - (origin_x, origin_y)
            xs = np.arange(x0 - origin_x, x1 - origin_x, dtype=np.float32)[None, :] + 0.5
            ys = np.arange(y0 - origin_y, y1 - origin_y, dtype=np.float32)[:, None] + 0.5
            maps = (
                folded_cell_maps(corners, xs, ys)
                if self._folded_cells[i]
                else (_inverse_bilinear(corners.astype(np.float32), xs, ys),)
            )
            dest = np.s_[y0 - y : y1 - y, x0 - x : x1 - x]
            for u, v, present in maps:
                along = np.float32(self._arc[i]) + u * np.float32(self._arc[i + 1] - self._arc[i])
                length_px, cross_px = along * long_size - 0.5, v * (cross_size + 1) - 1
                sx, sy = (
                    (cross_size - 1 - cross_px, length_px)
                    if self.shape.vertical
                    else (length_px, cross_px)
                )
                weight = np.clip(np.minimum(sx + 1, self.shape.width - sx), 0, 1) * np.clip(
                    np.minimum(sy + 1, self.shape.height - sy), 0, 1
                )
                if self.invalid_segments:
                    chosen = present & (weight > 0) & (weight >= support[dest])
                else:
                    chosen = present & (weight > support[dest])
                np.copyto(map_x[dest], sx, where=chosen)
                np.copyto(map_y[dest], sy, where=chosen)
                np.copyto(support[dest], weight, where=chosen)
                inside[dest] |= chosen
        return map_x, map_y, inside


def prepare_spine(spine: Spine) -> SpineGeometry:
    controls = np.asarray(spine.controls, dtype=np.float64)
    if (
        controls.shape != (4, 2)
        or not np.isfinite(controls).all()
        or not math.isfinite(spine.half_width)
        or spine.width <= 0
        or spine.height <= 0
    ):
        raise ValueError("Invalid ribbon controls or source dimensions")
    cubic = _Cubic(controls, spine.half_width)
    times = cubic.flatten()
    sections, folded = cubic.strip_sections(times)
    quads, limits = _strip_cells(sections)
    centers = tuple(map(tuple, sections.mean(axis=1)))
    arc = ArcLengthTable.build(centers)
    # A valid strip has the same nonzero orientation at all four corners.
    edges = np.roll(quads, -1, axis=1) - quads
    turns = _cross(edges, np.roll(edges, -1, axis=1)) * np.sign(spine.half_width)
    bad = folded[:-1] | folded[1:] | (turns <= 1e-12).any(axis=1)
    invalid = set(np.flatnonzero(bad)) | _overlapping_cells(quads, limits)
    # Include the half-texel beyond each physical edge that a bilinear kernel
    # can still see. The added end sections have finite length and preserve the
    # exact arc parameterization of all interior stations.
    long_size = spine.height if spine.vertical else spine.width
    cross_size = spine.width if spine.vertical else spine.height
    offsets = (sections[:, 1] - sections[:, 0]) / (2 * cross_size)
    sections[:, 0] -= offsets
    sections[:, 1] += offsets
    cap_tangents = np.array((controls[1] - controls[0], controls[3] - controls[2]))
    stationary_caps = np.linalg.norm(cap_tangents, axis=1) <= _SPEED_EPS
    if stationary_caps.any():
        normals = (sections[[0, -1], 1] - sections[[0, -1], 0]) * np.sign(spine.half_width)
        cap_tangents[stationary_caps] = np.column_stack((normals[:, 1], -normals[:, 0]))[
            stationary_caps
        ]
    cap_length = arc.total / (2 * long_size)
    cap_delta = (
        cap_tangents
        * (cap_length / np.maximum(np.linalg.norm(cap_tangents, axis=1), _SPEED_EPS))[:, None]
    )
    sections = np.concatenate(
        ((sections[0] - cap_delta[0])[None], sections, (sections[-1] + cap_delta[1])[None])
    )
    quads, limits = _strip_cells(sections)
    padded_edges = np.roll(quads, -1, axis=1) - quads
    turns = _cross(padded_edges, np.roll(padded_edges, -1, axis=1))
    folded_cells = np.asarray(~((turns > 1e-12).all(axis=1) | (turns < -1e-12).all(axis=1)))
    # Strict support: a center exactly on the outer support limit reads zero.
    x0, y0 = np.floor(limits[:, :2].min(axis=0) - 0.5) + 1
    x1, y1 = np.ceil(limits[:, 2:].max(axis=0) - 0.5)
    return SpineGeometry(
        spine,
        centers,
        tuple(sorted(invalid)),
        arc.total / (spine.height if spine.vertical else spine.width),
        (int(x0), int(y0), int(x1 - x0), int(y1 - y0)),
        quads,
        limits,
        np.concatenate(([-0.5 / long_size], arc.ts(), [1 + 0.5 / long_size])),
        folded_cells,
    )
