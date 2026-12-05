"""Prepare a fused float32 coordinate sampler for large mesh cells off the UI thread."""

from __future__ import annotations

import logging
from collections.abc import Callable
from concurrent.futures import Executor, Future
from threading import Lock

import numpy as np
from numpy.typing import NDArray

_Floats = NDArray[np.float32]
_Maps = tuple[_Floats, _Floats, NDArray[np.bool_]]
MeshMapKernel = Callable[
    [_Floats, _Floats, _Floats, np.float32, np.float32, np.float32, np.float32], _Maps
]
_preparation: Future[MeshMapKernel | None] | None = None
_lock = Lock()


def _cell_maps(
    dest: _Floats,
    x: _Floats,
    y: _Floats,
    source_x: np.float32,
    source_y: np.float32,
    width: np.float32,
    height: np.float32,
) -> _Maps:
    """Fuse the equations of selection_mesh._inverse_bilinear and the source map.

    Keep float32 operation order, including the direct root for reflected or
    near-singular geometry. OpenCV still applies both original sampling filters.
    """
    a = dest[0]
    b, c = dest[1] - a, dest[3] - a
    d = a - dest[1] + dest[2] - dest[3]
    determinant = b[0] * c[1] - b[1] * c[0]
    quadratic = b[1] * d[0] - b[0] * d[1]
    affine = d[0] == 0 and d[1] == 0
    map_x = np.empty((y.size, x.size), dtype=np.float32)
    map_y = np.empty_like(map_x)
    inside = np.empty((y.size, x.size), dtype=np.bool_)
    minimum, maximum = np.float32(-1e-5), np.float32(1.00001)
    for row in range(y.size):
        qy = y[row, 0] - a[1]
        for col in range(x.size):
            qx = x[0, col] - a[0]
            constant = qx * c[1] - qy * c[0]
            numerator = b[0] * qy - b[1] * qx
            real = True
            if affine:
                u = constant / determinant
                v = numerator / determinant
            else:
                linear = qx * d[1] - qy * d[0] - determinant
                if abs(quadratic) < 1e-8:
                    u = -constant / linear if abs(linear) > np.float32(1e-8) else np.float32(-1)
                else:
                    discriminant = linear * linear - (np.float32(4) * quadratic) * constant
                    real = discriminant >= 0
                    root = np.copysign(np.sqrt(max(discriminant, np.float32(0))), -determinant)
                    denominator = -linear - root
                    if linear * determinant > 0:
                        u = (-linear + root) / (np.float32(2) * quadratic)
                    elif abs(denominator) > np.float32(1e-8):
                        u = np.float32(2) * constant / denominator
                    else:
                        u = np.float32(-1)
                denominator = determinant - quadratic * u
                v = (
                    numerator / denominator
                    if abs(denominator) > np.float32(1e-8)
                    else np.float32(-1)
                )
            inside[row, col] = real and minimum <= u <= maximum and minimum <= v <= maximum
            map_x[row, col] = source_x + u * width - np.float32(0.5)
            map_y[row, col] = source_y + v * height - np.float32(0.5)
    return map_x, map_y, inside


def _prepare_kernel() -> MeshMapKernel | None:
    try:
        from numba import config, njit  # noqa: PLC0415

        if config.DISABLE_JIT:
            return None
        kernel = njit(cache=True, nogil=True, fastmath=False, error_model="numpy")(_cell_maps)
        # Compile the same C-contiguous float32 signature passed by the row workers.
        quad = np.array(((0, 0), (1, 0), (1, 1), (0, 1)), dtype=np.float32)
        centers = np.full((1, 1), 0.5, dtype=np.float32)
        kernel(quad, centers, centers, np.float32(0), np.float32(0), np.float32(1), np.float32(1))
        return kernel
    except Exception:
        logging.getLogger(__name__).debug("Mesh acceleration unavailable", exc_info=True)
        return None


def prepare_map_kernel(pool: Executor) -> None:
    """Start compilation once when the preview controller reports an idle interval."""
    global _preparation  # noqa: PLW0603 - one compiler job per process
    with _lock:
        if _preparation is None:
            _preparation = pool.submit(_prepare_kernel)


def ready_map_kernel() -> MeshMapKernel | None:
    """Read the ready kernel without blocking the current frame."""
    preparation = _preparation
    return preparation.result() if preparation is not None and preparation.done() else None
