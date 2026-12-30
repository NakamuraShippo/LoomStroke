"""Document-space cage geometry for a rectangular raster selection."""

from __future__ import annotations

import math
from dataclasses import dataclass
from enum import StrEnum
from functools import cached_property

import numpy as np
from numpy.typing import NDArray

from .selection_cage_maps import CageMaps, ready_map_kernel
from .selection_cage_numpy import cage_maps_numpy

Point = tuple[float, float]
Bounds = tuple[int, int, int, int]


class CageMapping(StrEnum):
    """How the inside of a cage follows its edges. Values are stored in tool settings.

    Mean value coordinates are smooth but can fold a concave cage over itself; the fold-free
    map places a mesh of the selection without folds (selection_cage_injective).
    """

    FOLD_FREE = "Fold-Free"
    MEAN_VALUE = "Mean Value"


DEFAULT_CAGE_MAPPING = CageMapping.FOLD_FREE
# Listed in the tool options in this order.
CAGE_MAPPINGS = (CageMapping.FOLD_FREE, CageMapping.MEAN_VALUE)


def parse_cage_mapping(value: object) -> CageMapping:
    """A stored or typed mapping; anything unknown means the default."""
    for mapping in CAGE_MAPPINGS:
        if value == mapping.value:
            return mapping
    return DEFAULT_CAGE_MAPPING


def _cross(a: Point, b: Point, c: Point) -> float:
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def _area_twice(points: tuple[Point, ...]) -> float:
    return math.fsum(_cross(points[0], points[i], points[i + 1]) for i in range(1, len(points) - 1))


def _segments_touch(a: Point, b: Point, c: Point, d: Point) -> bool:
    if any(
        max(a[axis], b[axis]) < min(c[axis], d[axis])
        or max(c[axis], d[axis]) < min(a[axis], b[axis])
        for axis in range(2)
    ):
        return False
    return _cross(a, b, c) * _cross(a, b, d) <= 0 and _cross(c, d, a) * _cross(c, d, b) <= 0


@dataclass(frozen=True)
class Cage:
    source: tuple[Point, ...]
    destination: tuple[Point, ...]
    source_bounds: Bounds
    # Cages built in code keep the mean value map; the tool passes its setting.
    mapping: CageMapping = CageMapping.MEAN_VALUE

    @property
    def identity(self) -> bool:
        return self.source == self.destination

    @cached_property
    def valid(self) -> bool:
        n = len(self.destination)
        if not 4 <= n <= 32 or len(self.source) != n or min(self.source_bounds[2:]) <= 0:
            return False
        if not all(math.isfinite(v) for point in self.source + self.destination for v in point):
            return False
        points = self.destination
        if (
            len(set(points)) != n
            or len(set(self.source)) != n
            or _area_twice(points) == 0
            or _area_twice(self.source) == 0
        ):
            return False
        for i, a in enumerate(points):
            b, c = points[(i + 1) % n], points[(i + 2) % n]
            # Collinear subdivisions are valid. Backtracking overlaps the previous edge.
            if (
                _cross(a, b, c) == 0
                and (a[0] - b[0]) * (c[0] - b[0]) + (a[1] - b[1]) * (c[1] - b[1]) > 0
            ):
                return False
            for j in range(i + 2, n - (i == 0)):
                if _segments_touch(a, b, points[j], points[(j + 1) % n]):
                    return False
        return True

    def prepare(self) -> PreparedCage:
        return prepare_cage(self)


class PreparedCage:
    """One worker's geometry and diagnostics, accumulated as the sampler requests tiles."""

    def __init__(self, shape: Cage) -> None:
        self.valid = shape.valid
        self.outside_count = 0
        self.fold_count = 0
        self.shrink_count = 0
        self._marked_edges = 0
        self._kernel = ready_map_kernel() or cage_maps_numpy
        if not self.valid:
            self.bounds = (0, 0, 0, 0)
            return
        sx, sy, width, height = shape.source_bounds
        self._width, self._height = width, height
        self._source = np.asarray(shape.source, np.float64) - (sx, sy)
        self._origin = (float(shape.destination[0][0]), float(shape.destination[0][1]))
        self._dest = np.asarray(shape.destination, np.float64) - self._origin
        # Match the outward normals for boundary extrapolation, even after a reflection.
        # The inverse Jacobian retains its original sign.
        self._orientation = float(math.copysign(1, _area_twice(shape.source))) * math.copysign(
            1, _area_twice(shape.destination)
        )
        self._affine, pad = _affine_and_padding(self._source, self._dest, width, height)
        points = np.asarray(shape.destination, np.float64)
        low = np.floor(points.min(axis=0) - pad - 0.5) + 1
        high = np.ceil(points.max(axis=0) + pad - 0.5)
        self.bounds = (int(low[0]), int(low[1]), int(high[0] - low[0]), int(high[1] - low[1]))
        self.valid &= min(self.bounds[2:]) > 0

    @property
    def warning(self) -> bool:
        return self._marked_edges != 0

    def gpu_parameters(
        self,
    ) -> tuple[
        NDArray[np.float64],
        NDArray[np.float64],
        tuple[float, float],
        float,
        NDArray[np.float64] | None,
    ]:
        """Source and destination vertices, origin, orientation, and the affine map, if any."""
        affine = self._affine if self._affine.size != 0 else None
        return self._source, self._dest, self._origin, self._orientation, affine

    @property
    def invalid_segments(self) -> tuple[int, ...]:
        return tuple(i for i in range(32) if self._marked_edges & (1 << i))

    def inverse_map(self, bounds: Bounds) -> CageMaps:
        """Return cropped pixel coordinates, suppressing coverage over invalid source reads."""
        x, y, width, height = bounds
        if not self.valid:
            mx = np.full((height, width), -2.0, np.float32)
            return mx, mx.copy(), np.zeros((height, width), bool)
        mx, my, inside, outside, folds, shrinks, edges = self._kernel(
            self._source,
            self._dest,
            self._affine,
            self._orientation,
            x - self._origin[0],
            y - self._origin[1],
            width,
            height,
            self._width,
            self._height,
        )
        self.outside_count += outside
        self.fold_count += folds
        self.shrink_count += shrinks
        self._marked_edges |= edges
        return mx, my, inside


def _affine_and_padding(
    source: NDArray[np.float64], dest: NDArray[np.float64], width: int, height: int
) -> tuple[NDArray[np.float64], NDArray[np.float64]]:
    """MVC reproduces affine maps exactly; preserve their transformed half-pixel support."""
    corners = tuple(
        np.flatnonzero(np.all(source == corner, axis=1))
        for corner in ((0, 0), (width, 0), (0, height))
    )
    if all(len(index) == 1 for index in corners):
        origin, east, south = (dest[index[0]] for index in corners)
        forward = np.column_stack(((east - origin) / width, (south - origin) / height))
        if np.linalg.det(forward) != 0 and np.allclose(
            source @ forward.T + origin, dest, rtol=8 * np.finfo(np.float64).eps, atol=1e-9
        ):
            backward = np.linalg.inv(forward)
            affine = np.column_stack((backward, -backward @ origin))
            return affine, np.abs(forward).sum(axis=1) / 2
    source_length = np.linalg.norm(np.roll(source, -1, axis=0) - source, axis=1)
    dest_length = np.linalg.norm(np.roll(dest, -1, axis=0) - dest, axis=1)
    scale = np.divide(
        dest_length, source_length, out=np.zeros(len(source)), where=source_length > 0
    )
    # At an exterior corner, two orthogonal half pixels reach sqrt(2)/2 pixels.
    return np.empty((0, 3)), np.full(2, scale.max() / math.sqrt(2))


def prepare_cage(shape: Cage) -> PreparedCage:
    if shape.mapping == CageMapping.FOLD_FREE:
        # The injective cage extends PreparedCage, so it imports this module.
        from .selection_cage_injective import PreparedInjectiveCage  # noqa: PLC0415

        return PreparedInjectiveCage(shape)
    return PreparedCage(shape)
