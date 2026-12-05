"""Vectorized NumPy fallback for signed inverse cage coordinates."""

from __future__ import annotations

import numpy as np
from numpy.typing import NDArray

from .selection_cage_maps import EDGE_TOLERANCE_SQUARED, SOURCE_TOLERANCE, CageResult

_Floats = NDArray[np.float64]


def _polygon_samples(
    dest: _Floats, x: _Floats, y: _Floats
) -> tuple[NDArray[np.bool_], NDArray[np.intp], _Floats]:
    """Classify pixel centers and find the nearest finite boundary segment."""
    inside = np.zeros(x.shape, bool)
    nearest = np.zeros(x.shape, np.intp)
    distance = np.full(x.shape, np.inf)
    for i, (ax, ay) in enumerate(dest):
        ex, ey = dest[(i + 1) % len(dest)] - dest[i]
        qx, qy = x - ax, y - ay
        if ey != 0:
            inside ^= ((qy < 0) != (qy < ey)) & (qx < qy * (ex / ey))
        u = np.clip((qx * ex + qy * ey) / (ex * ex + ey * ey), 0, 1)
        candidate = (qx - u * ex) ** 2 + (qy - u * ey) ** 2
        np.copyto(nearest, i, where=candidate < distance)
        np.minimum(distance, candidate, out=distance)
    return inside, nearest, distance


def _boundary_samples(
    source: _Floats,
    dest: _Floats,
    orientation: float,
    x: _Floats,
    y: _Floats,
    edge: NDArray[np.intp],
    on_edge: NDArray[np.bool_],
) -> tuple[_Floats, _Floats]:
    """Interpolate on the edge, then extend its tangent frame over the outer half pixel."""
    ends = (edge + 1) % len(dest)
    ex, ey = (dest[ends] - dest[edge]).T
    sx, sy = (source[ends] - source[edge]).T
    ax, ay = dest[edge].T
    px, py = source[edge].T
    qx, qy = x - ax, y - ay
    length = ex * ex + ey * ey
    parallel = (qx * ex + qy * ey) / length
    normal = np.where(on_edge, 0, orientation * (ex * qy - ey * qx) / length)
    parallel = np.where(on_edge, np.clip(parallel, 0, 1), parallel)
    return px + sx * parallel - sy * normal, py + sy * parallel + sx * normal


def _mean_value_samples(
    source: _Floats, dest: _Floats, x: _Floats, y: _Floats
) -> tuple[_Floats, _Floats, _Floats]:
    """Evaluate normalized signed MVC and their analytic inverse Jacobian."""
    total = np.zeros((3, x.size))
    derivative_x = np.zeros_like(total)
    derivative_y = np.zeros_like(total)
    first_x, first_y = dest[0]
    ax, ay = first_x - x, first_y - y
    ra = np.sqrt(ax * ax + ay * ay)
    ia = 1 / ra
    with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
        for i in range(len(dest)):
            j = (i + 1) % len(dest)
            ex, ey = dest[j] - dest[i]
            bx, by = dest[j, 0] - x, dest[j, 1] - y
            rb = np.sqrt(bx * bx + by * by)
            ib = 1 / rb
            cross = ax * ey - ay * ex
            dot = ax * bx + ay * by
            product = ra * rb
            positive = dot >= 0
            # cross / (ra*rb + dot). For obtuse angles compute the denominator
            # via (ra*rb + dot)*(ra*rb - dot) = cross² to avoid cancellation.
            sum_term = product + dot
            difference = product - dot
            denominator = np.where(positive, sum_term, cross * (cross / difference))
            tangent = cross / denominator
            dproduct_x = -(ax * ia * rb + bx * ib * ra)
            dproduct_y = -(ay * ia * rb + by * ib * ra)
            dt_x = np.where(
                positive,
                (-ey - tangent * (dproduct_x - ax - bx)) / sum_term,
                (dproduct_x + ax + bx + tangent * ey) / cross,
            )
            dt_y = np.where(
                positive,
                (ex - tangent * (dproduct_y - ay - by)) / sum_term,
                (dproduct_y + ay + by - tangent * ex) / cross,
            )
            # Each half angle contributes to the two vertices sharing its edge.
            for k, dx, dy, inverse in ((i, ax, ay, ia), (j, bx, by, ib)):
                point_x, point_y = source[k]
                weight = tangent * inverse
                nx = dt_x * inverse + weight * dx * inverse * inverse
                ny = dt_y * inverse + weight * dy * inverse * inverse
                for accumulator, value in ((total, weight), (derivative_x, nx), (derivative_y, ny)):
                    accumulator[0] += value
                    accumulator[1] += value * point_x
                    accumulator[2] += value * point_y
            ax, ay, ra, ia = bx, by, rb, ib
        scale, nx, ny = total
        mx, my = nx / scale, ny / scale
        dx_x = (derivative_x[1] - mx * derivative_x[0]) / scale
        dy_x = (derivative_x[2] - my * derivative_x[0]) / scale
        dx_y = (derivative_y[1] - mx * derivative_y[0]) / scale
        dy_y = (derivative_y[2] - my * derivative_y[0]) / scale
    return mx, my, dx_x * dy_y - dy_x * dx_y


def cage_maps_numpy(
    source: _Floats,
    dest: _Floats,
    affine: _Floats,
    orientation: float,
    x0: float,
    y0: float,
    width: int,
    height: int,
    source_width: int,
    source_height: int,
) -> CageResult:
    xs = np.arange(width, dtype=np.float64) + (x0 + 0.5)
    ys = np.arange(height, dtype=np.float64) + (y0 + 0.5)
    x, y = np.meshgrid(xs, ys)
    x, y = x.ravel(), y.ravel()
    if affine.size:
        (a, b, c), (d, e, f) = affine
        mx, my = a * x + b * y + c, d * x + e * y + f
        determinant = a * e - b * d
        if 0 < determinant < 4:
            return _pixel_maps(mx, my, _support(mx, my, source_width, source_height), height, width)
        interior, nearest, distance = _polygon_samples(dest, x, y)
        covered = interior & (distance > EDGE_TOLERANCE_SQUARED)
        det = np.where(covered, determinant, 1)
    else:
        interior, nearest, distance = _polygon_samples(dest, x, y)
        on_edge = distance <= EDGE_TOLERANCE_SQUARED
        covered = interior & ~on_edge
        mx = np.empty(x.size)
        my = np.empty(x.size)
        det = np.ones(x.size)
        mx[covered], my[covered], det[covered] = _mean_value_samples(
            source, dest, x[covered], y[covered]
        )
        boundary = ~covered
        mx[boundary], my[boundary] = _boundary_samples(
            source,
            dest,
            orientation,
            x[boundary],
            y[boundary],
            nearest[boundary],
            on_edge[boundary],
        )

    finite = np.isfinite(mx) & np.isfinite(my)
    outside = covered & (
        ~finite
        | (mx < -SOURCE_TOLERANCE)
        | (mx > source_width + SOURCE_TOLERANCE)
        | (my < -SOURCE_TOLERANCE)
        | (my > source_height + SOURCE_TOLERANCE)
    )
    fold, shrink = det <= 0, det >= 4
    affected = nearest[outside | fold | shrink]
    marked = int(np.bitwise_or.reduce(np.left_shift(np.int64(1), affected), initial=0))
    present = finite & ~outside & _support(mx, my, source_width, source_height)
    # Nonfinite locations have no source coordinate. Finite out-of-cage samples
    # retain the calculated coordinate in the map, with zero coverage.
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


def _support(mx: _Floats, my: _Floats, width: int, height: int) -> NDArray[np.bool_]:
    return (mx > -0.5) & (mx < width + 0.5) & (my > -0.5) & (my < height + 0.5)


def _pixel_maps(
    mx: _Floats,
    my: _Floats,
    present: NDArray[np.bool_],
    rows: int,
    cols: int,
    outside: int = 0,
    folds: int = 0,
    shrinks: int = 0,
    marked: int = 0,
) -> CageResult:
    return (
        (mx.reshape(rows, cols) - 0.5).astype(np.float32),
        (my.reshape(rows, cols) - 0.5).astype(np.float32),
        present.reshape(rows, cols),
        outside,
        folds,
        shrinks,
        marked,
    )
