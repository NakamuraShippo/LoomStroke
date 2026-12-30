"""Cage map that never folds: the source rectangle as a mesh placed without inverted triangles.

Smith and Schaefer, "Bijective Parameterization with Free Boundaries" (2015), and
Rabinovich et al., "Scalable Locally Injective Mappings" (2017). The mesh boundary follows
the destination cage edge by edge, and every triangle keeps a positive area, so the map is
one-to-one inside the cage: no pixel of the selection is read twice or folded over.

A cage whose destination is an affine image of its source keeps the exact affine path of
the mean value map. A cage whose source is not the rectangle's outline also uses the mean
value map. A destination that the solver cannot untangle is reported unsolved,
and the selection is not changed.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from typing import Any

import numpy as np
from numpy.typing import NDArray

from .selection_cage import Bounds, Cage, PreparedCage
from .selection_cage_maps import CageMaps, CageResult
from .selection_cage_mesh import build_cage_mesh
from .selection_cage_raster import injective_maps_numpy
from .selection_cage_slim import solve_cage_mesh
from .selection_cage_terms import band_order

_Floats = NDArray[np.float64]
_Indices = NDArray[np.int32]
_Solver = Callable[[_Floats, _Indices, _Indices, _Indices, _Floats, _Floats], tuple[_Floats, bool]]
_Maps = Callable[..., CageResult]


def traces_rectangle(source: _Floats, width: int, height: int) -> bool:
    """Whether the source polygon runs once around ``[0, width] x [0, height]``."""
    on_side = (
        (source[:, 0] == 0)
        | (source[:, 0] == width)
        | (source[:, 1] == 0)
        | (source[:, 1] == height)
    )
    inside = (
        (source[:, 0] >= 0)
        & (source[:, 0] <= width)
        & (source[:, 1] >= 0)
        & (source[:, 1] <= height)
    )
    if not np.all(on_side & inside):
        return False
    ends = np.roll(source, -1, axis=0)
    along = (source[:, 0] == ends[:, 0]) & np.isin(source[:, 0], (0, width))
    across = (source[:, 1] == ends[:, 1]) & np.isin(source[:, 1], (0, height))
    if not np.all(along | across):
        return False
    perimeter = np.abs(ends - source).sum()
    return math.isclose(float(perimeter), 2.0 * (width + height), rel_tol=1e-12)


def mean_value_placement(cage: _Floats, dest: _Floats, points: _Floats) -> _Floats:
    """Forward mean value coordinates of points strictly inside the convex source ``cage``.

    Smooth and exact on the cage edges, but it folds where the destination is too concave;
    the solver untangles those triangles.
    """
    offset = cage[None, :, :] - points[:, None, :]
    radius = np.hypot(offset[..., 0], offset[..., 1])
    following = np.roll(offset, -1, axis=1)
    cross = offset[..., 0] * following[..., 1] - offset[..., 1] * following[..., 0]
    dot = (offset * following).sum(axis=2)
    half_angle = cross / (radius * np.roll(radius, -1, axis=1) + dot)
    weight = (np.roll(half_angle, 1, axis=1) + half_angle) / radius
    weight /= weight.sum(axis=1, keepdims=True)
    placed: _Floats = weight @ dest
    return placed


def _native(name: str) -> Callable[..., Any] | None:
    from .paint_media.native import native_kernel  # noqa: PLC0415 - imports the stroke engines

    return native_kernel(name)


def _solver() -> _Solver:
    native = _native("cage_injective_solve")
    if native is None:
        return solve_cage_mesh

    def solve(*arguments: Any) -> tuple[_Floats, bool]:
        result = native(*arguments)
        # The extension declines arrays it cannot read in place.
        return solve_cage_mesh(*arguments) if result is None else result

    return solve


def _maps() -> _Maps:
    native = _native("cage_injective_maps")
    if native is None:
        return injective_maps_numpy

    def maps(*arguments: Any) -> CageResult:
        result = native(*arguments)
        return injective_maps_numpy(*arguments) if result is None else result

    return maps


class PreparedInjectiveCage(PreparedCage):
    """One worker's placed mesh. Diagnostics accumulate as in the mean value map."""

    def __init__(self, shape: Cage) -> None:
        super().__init__(shape)
        self.unsolved = False
        self._placed: _Floats | None = None
        if not self.valid or self._affine.size != 0:
            return
        width, height = self._width, self._height
        if not traces_rectangle(self._source, width, height):
            return
        mesh = build_cage_mesh(self._source, self._dest, width, height)
        triangles = mesh.triangles
        reference = mesh.rest
        if self._orientation < 0:
            # Solve the mirror image, which keeps the orientation of the destination.
            reference = np.column_stack((width - mesh.rest[:, 0], mesh.rest[:, 1]))
            triangles = np.ascontiguousarray(triangles[:, [0, 2, 1]])
        free = np.setdiff1d(np.arange(len(reference), dtype=np.int32), mesh.boundary)
        free = band_order(reference, free.astype(np.int32))
        # Mean value weights do not change under the mirror; place the rest positions.
        start = np.array(reference)
        start[free] = mean_value_placement(self._source, self._dest, mesh.rest[free])
        placed, solved = _solver()(reference, triangles, free, mesh.boundary, start, mesh.targets)
        if not solved:
            self.valid = False
            self.unsolved = True
            return
        self._rest = mesh.rest
        self._triangles = triangles
        self._placed = placed
        self._mesh_maps = _maps()

    def gpu_mesh(self) -> tuple[_Floats, _Floats, _Indices] | None:
        """Source positions, destination positions relative to the cage origin, and the
        triangles of the placed mesh; ``None`` when the mean value map is used."""
        if self._placed is None:
            return None
        return self._rest, self._placed, self._triangles

    def inverse_map(self, bounds: Bounds) -> CageMaps:
        if self._placed is None:
            return super().inverse_map(bounds)
        x, y, width, height = bounds
        mx, my, inside, outside, folds, shrinks, edges = self._mesh_maps(
            self._rest,
            self._placed,
            self._triangles,
            self._source,
            self._dest,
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
