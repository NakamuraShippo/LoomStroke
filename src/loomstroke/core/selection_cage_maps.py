"""Prepare the fused double-precision cage sampler off the UI thread."""

from __future__ import annotations

import logging
import math
from collections.abc import Callable
from concurrent.futures import Executor, Future
from threading import Lock

import numpy as np
from numpy.typing import NDArray

_Doubles = NDArray[np.float64]
CageMaps = tuple[NDArray[np.float32], NDArray[np.float32], NDArray[np.bool_]]
CageResult = tuple[NDArray[np.float32], NDArray[np.float32], NDArray[np.bool_], int, int, int, int]
_Kernel = Callable[
    [_Doubles, _Doubles, _Doubles, float, float, float, int, int, int, int], CageResult
]
_RowGeometry = tuple[_Doubles, _Doubles, _Doubles, float, float, float, int, int]

SOURCE_TOLERANCE = 1e-6
EDGE_TOLERANCE_SQUARED = 1e-18
_preparation: Future[_Kernel | None] | None = None
_lock = Lock()
_parallel_range = range


def _polygon_sample(dest: _Doubles, x: float, y: float) -> tuple[bool, int, float]:
    inside, nearest, distance = False, 0, np.inf
    for i in range(len(dest)):
        j = (i + 1) % len(dest)
        ax, ay = dest[i]
        ex, ey = dest[j, 0] - ax, dest[j, 1] - ay
        qx, qy = x - ax, y - ay
        if ey != 0 and (qy < 0) != (qy < ey) and qx < qy * (ex / ey):
            inside = not inside
        u = min(max((qx * ex + qy * ey) / (ex * ex + ey * ey), 0.0), 1.0)
        dx, dy = qx - u * ex, qy - u * ey
        candidate = dx * dx + dy * dy
        if candidate < distance:
            nearest, distance = i, candidate
    return inside, nearest, distance


def _boundary_sample(
    source: _Doubles,
    dest: _Doubles,
    orientation: float,
    x: float,
    y: float,
    edge: int,
    on_edge: bool,
) -> tuple[float, float]:
    j = (edge + 1) % len(dest)
    ax, ay = dest[edge]
    ex, ey = dest[j, 0] - ax, dest[j, 1] - ay
    px, py = source[edge]
    sx, sy = source[j, 0] - px, source[j, 1] - py
    qx, qy = x - ax, y - ay
    length = ex * ex + ey * ey
    parallel = (qx * ex + qy * ey) / length
    if on_edge:
        return px + sx * min(max(parallel, 0.0), 1.0), py + sy * min(max(parallel, 0.0), 1.0)
    normal = orientation * (ex * qy - ey * qx) / length
    return px + sx * parallel - sy * normal, py + sy * parallel + sx * normal


def _mean_value_sample(
    source: _Doubles, dest: _Doubles, x: float, y: float
) -> tuple[float, float, float]:
    """Accumulate each angle's contributions to both vertices of its edge."""
    weight_sum = wx_sum = wy_sum = 0.0
    u_sum = ux_sum = uy_sum = 0.0
    v_sum = vx_sum = vy_sum = 0.0
    ax, ay = dest[0, 0] - x, dest[0, 1] - y
    ra = math.sqrt(ax * ax + ay * ay)
    ia = 1.0 / ra
    for i in range(len(dest)):
        j = (i + 1) % len(dest)
        ex, ey = dest[j, 0] - dest[i, 0], dest[j, 1] - dest[i, 1]
        bx, by = dest[j, 0] - x, dest[j, 1] - y
        rb = math.sqrt(bx * bx + by * by)
        ib = 1.0 / rb
        cross = ax * ey - ay * ex
        dot = ax * bx + ay * by
        product = ra * rb
        dproduct_x = -(ax * ia * rb + bx * ib * ra)
        dproduct_y = -(ay * ia * rb + by * ib * ra)
        # Evaluate cross / (ra*rb + dot), reconstructing the denominator for
        # obtuse angles. The caller handles exact vertices and boundary points.
        if dot >= 0:
            denominator = product + dot
            tangent = cross / denominator
            dx = (-ey - tangent * (dproduct_x - ax - bx)) / denominator
            dy = (ex - tangent * (dproduct_y - ay - by)) / denominator
        else:
            denominator = cross * (cross / (product - dot))
            tangent = cross / denominator
            dx = (dproduct_x + ax + bx + tangent * ey) / cross
            dy = (dproduct_y + ay + by - tangent * ex) / cross
        wa, wb = tangent * ia, tangent * ib
        dxa = dx * ia + wa * ax * ia * ia
        dxb = dx * ib + wb * bx * ib * ib
        dya = dy * ia + wa * ay * ia * ia
        dyb = dy * ib + wb * by * ib * ib
        px, py = source[i]
        qx, qy = source[j]
        weight_sum += wa + wb
        wx_sum += dxa + dxb
        wy_sum += dya + dyb
        u_sum += wa * px + wb * qx
        v_sum += wa * py + wb * qy
        ux_sum += dxa * px + dxb * qx
        uy_sum += dya * px + dyb * qx
        vx_sum += dxa * py + dxb * qy
        vy_sum += dya * py + dyb * qy
        ax, ay, ra, ia = bx, by, rb, ib
    mx, my = u_sum / weight_sum, v_sum / weight_sum
    du_dx, du_dy = (ux_sum - mx * wx_sum) / weight_sum, (uy_sum - mx * wy_sum) / weight_sum
    dv_dx, dv_dy = (vx_sum - my * wx_sum) / weight_sum, (vy_sum - my * wy_sum) / weight_sum
    return mx, my, du_dx * dv_dy - du_dy * dv_dx


def _cage_row(
    geometry: _RowGeometry,
    y: float,
    map_x: NDArray[np.float32],
    map_y: NDArray[np.float32],
    inside: NDArray[np.bool_],
) -> tuple[int, int, int, int]:
    source, dest, affine, affine_det, orientation, x0, source_width, source_height = geometry
    outside_count, fold_count, shrink_count, marked = 0, 0, 0, 0
    for col in range(len(map_x)):
        x = (x0 + 0.5) + col
        det, covered, nearest = 1.0, False, 0
        if affine.size != 0:
            mx = affine[0, 0] * x + affine[0, 1] * y + affine[0, 2]
            my = affine[1, 0] * x + affine[1, 1] * y + affine[1, 2]
            if affine_det <= 0 or affine_det >= 4:
                enclosed, nearest, distance = _polygon_sample(dest, x, y)
                covered = enclosed and distance > EDGE_TOLERANCE_SQUARED
                if covered:
                    det = affine_det
        else:
            enclosed, nearest, distance = _polygon_sample(dest, x, y)
            on_edge = distance <= EDGE_TOLERANCE_SQUARED
            covered = enclosed and not on_edge
            if covered:
                mx, my, det = _mean_value_sample(source, dest, x, y)
            else:
                mx, my = _boundary_sample(source, dest, orientation, x, y, nearest, on_edge)
        finite = math.isfinite(mx) and math.isfinite(my)
        outside = covered and (
            not finite
            or mx < -SOURCE_TOLERANCE
            or mx > source_width + SOURCE_TOLERANCE
            or my < -SOURCE_TOLERANCE
            or my > source_height + SOURCE_TOLERANCE
        )
        fold, shrink = det <= 0, det >= 4
        if outside or fold or shrink:
            outside_count += int(outside)
            fold_count += int(fold)
            shrink_count += int(shrink)
            marked |= 1 << nearest
        inside[col] = (
            finite
            and not outside
            and -0.5 < mx < source_width + 0.5
            and -0.5 < my < source_height + 0.5
        )
        map_x[col] = mx - 0.5 if finite else -2.0
        map_y[col] = my - 0.5 if finite else -2.0
    return outside_count, fold_count, shrink_count, marked


def _cage_maps(
    source: _Doubles,
    dest: _Doubles,
    affine: _Doubles,
    orientation: float,
    x0: float,
    y0: float,
    width: int,
    height: int,
    source_width: int,
    source_height: int,
) -> CageResult:
    map_x = np.empty((height, width), np.float32)
    map_y = np.empty_like(map_x)
    inside = np.empty((height, width), np.bool_)
    affine_det = 1.0
    if affine.size != 0:
        affine_det = affine[0, 0] * affine[1, 1] - affine[0, 1] * affine[1, 0]
    summary = np.empty((height, 4), np.int64)
    geometry = source, dest, affine, affine_det, orientation, x0, source_width, source_height
    if height >= 16 and height * width >= 32768 and not (affine.size and 0 < affine_det < 4):
        for row in _parallel_range(height):
            summary[row] = _cage_row(
                geometry, (y0 + 0.5) + row, map_x[row], map_y[row], inside[row]
            )
    else:
        for row in range(height):
            summary[row] = _cage_row(
                geometry, (y0 + 0.5) + row, map_x[row], map_y[row], inside[row]
            )
    outside_count, fold_count, shrink_count, marked = 0, 0, 0, 0
    for row in range(height):
        outside_count += summary[row, 0]
        fold_count += summary[row, 1]
        shrink_count += summary[row, 2]
        marked |= summary[row, 3]
    return map_x, map_y, inside, outside_count, fold_count, shrink_count, marked


def _prepare_kernel() -> _Kernel | None:
    try:
        from numba import config, njit, prange  # noqa: PLC0415
        from numba.extending import register_jitable  # noqa: PLC0415

        if config.DISABLE_JIT:
            return None
        for helper in (_polygon_sample, _boundary_sample, _mean_value_sample, _cage_row):
            register_jitable(helper)
        global _parallel_range  # noqa: PLW0603 - bind optional Numba's compiler intrinsic once
        _parallel_range = prange
        kernel = njit(cache=True, nogil=True, fastmath=False, parallel=True, error_model="numpy")(
            _cage_maps
        )
        quad = np.array(((0, 0), (1, 0), (1, 1), (0, 1)), dtype=np.float64)
        kernel(quad, quad, np.empty((0, 3)), 1.0, 0.0, 0.0, 256, 128, 1, 1)
        return kernel
    except Exception:
        logging.getLogger(__name__).debug("Cage acceleration unavailable", exc_info=True)
        return None


def prepare_map_kernel(pool: Executor) -> Future[_Kernel | None]:
    """Queue compilation once per process without blocking the preview."""
    global _preparation  # noqa: PLW0603 - one compiler job per process
    with _lock:
        if _preparation is None:
            _preparation = pool.submit(_prepare_kernel)
        return _preparation


def ready_map_kernel() -> _Kernel | None:
    preparation = _preparation
    return preparation.result() if preparation is not None and preparation.done() else None
