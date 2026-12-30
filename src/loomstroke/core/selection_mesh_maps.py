"""Fused float32 coordinate sampler for large mesh cells, with its Python reference."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import Executor

import numpy as np
from numpy.typing import NDArray

_Floats = NDArray[np.float32]
_Maps = tuple[_Floats, _Floats, NDArray[np.bool_]]
MeshMapKernel = Callable[
    [_Floats, _Floats, _Floats, np.float32, np.float32, np.float32, np.float32], _Maps
]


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
    This is the reference of the native kernel in native/loomstroke-core, which must
    return the same bits.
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
                # A double comparison, as in _inverse_bilinear: float32(1e-8) < 1e-8.
                if abs(float(quadratic)) < 1e-8:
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


def _native_kernel() -> MeshMapKernel | None:
    """Wrap the packaged kernel, or return None when this Python has no usable extension."""
    from .paint_media.native import native_kernel  # noqa: PLC0415 - imports the stroke engines

    cell_maps = native_kernel("mesh_cell_maps")
    if cell_maps is None:
        return None

    def kernel(
        dest: _Floats,
        x: _Floats,
        y: _Floats,
        source_x: np.float32,
        source_y: np.float32,
        width: np.float32,
        height: np.float32,
    ) -> _Maps:
        maps: _Maps | None = None
        if all(
            isinstance(array, np.ndarray) and array.dtype == np.float32 and array.ndim == 2
            for array in (dest, x, y)
        ):
            maps = cell_maps(dest, x, y, source_x, source_y, width, height)
        # The extension declines buffers it cannot read in place.
        if maps is None:
            return _cell_maps(dest, x, y, source_x, source_y, width, height)
        return maps

    return kernel


def prepare_map_kernel(pool: Executor) -> None:
    """Accept the idle-interval request of existing callers; the packaged kernel needs no work."""


def ready_map_kernel() -> MeshMapKernel | None:
    """Return the native sampler at once, or None so that the caller samples with NumPy."""
    return _native_kernel()
