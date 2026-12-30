"""Inverse map of a placed cage mesh: each pixel center reads its triangle's affine map.

A pixel center lies in exactly one placed triangle. Every edge is evaluated from its lower
vertex index to its higher one, so the two triangles that share it compute the same value,
and a center exactly on the line belongs to the side that an infinitesimal shift by
``(e, e^2)`` would enter. Centers outside the mesh extend the nearest cage edge outwards,
as the mean value map does.

This is the reference of ``cage_injective_maps`` in native/loomstroke-core, which returns
the same maps, coverage and counts.
"""

from __future__ import annotations

import numpy as np
from numpy.typing import NDArray

from .selection_cage_maps import EDGE_TOLERANCE_SQUARED, SOURCE_TOLERANCE, CageResult
from .selection_cage_numpy import _boundary_samples, _pixel_maps, _polygon_samples, _support

_Floats = NDArray[np.float64]
_Indices = NDArray[np.int32]


def _edge_inside(
    a: NDArray[np.float64], b: NDArray[np.float64], forward: bool, px: _Floats, py: _Floats
) -> NDArray[np.bool_]:
    """Whether centers lie on the triangle's side of the edge from vertex ``a`` to ``b``.

    ``a`` has the lower vertex index; ``forward`` says that the triangle runs from ``a`` to
    ``b``, so that its interior is on the left.
    """
    dx, dy = b[0] - a[0], b[1] - a[1]
    value = dx * (py - a[1]) - dy * (px - a[0])
    tie = dy < 0 or (dy == 0 and dx > 0)
    inside: NDArray[np.bool_] = (
        (value > 0) | ((value == 0) & tie) if forward else (value < 0) | ((value == 0) & (not tie))
    )
    return inside


def _rasterize(
    rest: _Floats,
    placed: _Floats,
    triangles: _Indices,
    x0: float,
    y0: float,
    width: int,
    height: int,
) -> tuple[_Floats, _Floats, _Floats, NDArray[np.bool_]]:
    """Source position, inverse Jacobian determinant and coverage of each pixel center."""
    mx = np.zeros((height, width))
    my = np.zeros((height, width))
    det = np.ones((height, width))
    covered = np.zeros((height, width), bool)
    corners = placed[triangles]
    # One spare pixel on each side covers rounding of the centers against the corners.
    low = np.floor(corners.min(axis=1) - (x0 + 0.5, y0 + 0.5))
    high = np.ceil(corners.max(axis=1) - (x0 + 0.5, y0 + 0.5))
    col0 = np.maximum(low[:, 0], 0).astype(np.int64)
    col1 = np.minimum(high[:, 0], width - 1).astype(np.int64)
    row0 = np.maximum(low[:, 1], 0).astype(np.int64)
    row1 = np.minimum(high[:, 1], height - 1).astype(np.int64)
    for t in np.flatnonzero((col0 <= col1) & (row0 <= row1)):
        px = (x0 + 0.5) + np.arange(col0[t], col1[t] + 1, dtype=np.float64)[None, :]
        py = (y0 + 0.5) + np.arange(row0[t], row1[t] + 1, dtype=np.float64)[:, None]
        ids = triangles[t]
        hit = ~covered[row0[t] : row1[t] + 1, col0[t] : col1[t] + 1]
        for k in range(3):
            first, second = int(ids[k]), int(ids[(k + 1) % 3])
            low_id, high_id = min(first, second), max(first, second)
            hit &= _edge_inside(placed[low_id], placed[high_id], first < second, px, py)
        if not hit.any():
            continue
        a, b, c = placed[ids[0]], placed[ids[1]], placed[ids[2]]
        e1x, e1y, e2x, e2y = b[0] - a[0], b[1] - a[1], c[0] - a[0], c[1] - a[1]
        inverse = 1.0 / (e1x * e2y - e2x * e1y)
        ra, rb, rc = rest[ids[0]], rest[ids[1]], rest[ids[2]]
        r1x, r1y, r2x, r2y = rb[0] - ra[0], rb[1] - ra[1], rc[0] - ra[0], rc[1] - ra[1]
        rows, cols = np.nonzero(hit)
        qx = px[0, cols] - a[0]
        qy = py[rows, 0] - a[1]
        first_weight = (e2y * qx - e2x * qy) * inverse
        second_weight = (e1x * qy - e1y * qx) * inverse
        rows += row0[t]
        cols += col0[t]
        mx[rows, cols] = ra[0] + first_weight * r1x + second_weight * r2x
        my[rows, cols] = ra[1] + first_weight * r1y + second_weight * r2y
        det[rows, cols] = (r1x * r2y - r2x * r1y) * inverse
        covered[rows, cols] = True
    return mx.ravel(), my.ravel(), det.ravel(), covered.ravel()


def injective_maps_numpy(
    rest: _Floats,
    placed: _Floats,
    triangles: _Indices,
    source: _Floats,
    dest: _Floats,
    orientation: float,
    x0: float,
    y0: float,
    width: int,
    height: int,
    source_width: int,
    source_height: int,
) -> CageResult:
    """Map one region of document pixels to source positions through the placed mesh."""
    mx, my, det, covered = _rasterize(rest, placed, triangles, x0, y0, width, height)
    xs = np.arange(width, dtype=np.float64) + (x0 + 0.5)
    ys = np.arange(height, dtype=np.float64) + (y0 + 0.5)
    x, y = (axis.ravel() for axis in np.meshgrid(xs, ys))
    nearest = np.zeros(x.size, np.intp)
    open_ = ~covered
    if open_.any():
        _, edge, distance = _polygon_samples(dest, x[open_], y[open_])
        nearest[open_] = edge
        mx[open_], my[open_] = _boundary_samples(
            source, dest, orientation, x[open_], y[open_], edge, distance <= EDGE_TOLERANCE_SQUARED
        )
    finite = np.isfinite(mx) & np.isfinite(my)
    outside = covered & (
        ~finite
        | (mx < -SOURCE_TOLERANCE)
        | (mx > source_width + SOURCE_TOLERANCE)
        | (my < -SOURCE_TOLERANCE)
        | (my > source_height + SOURCE_TOLERANCE)
    )
    signed = orientation * det
    fold = covered & (signed <= 0)
    shrink = covered & (signed >= 4)
    affected = outside | fold | shrink
    if affected.any():
        nearest[affected] = _polygon_samples(dest, x[affected], y[affected])[1]
    marked = int(np.bitwise_or.reduce(np.left_shift(np.int64(1), nearest[affected]), initial=0))
    present = finite & ~outside & _support(mx, my, source_width, source_height)
    mx[~finite] = my[~finite] = -1.5
    return _pixel_maps(
        mx,
        my,
        present,
        height,
        width,
        int(outside.sum()),
        int(fold.sum()),
        int(shrink.sum()),
        marked,
    )
