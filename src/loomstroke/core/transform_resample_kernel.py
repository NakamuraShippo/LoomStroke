"""Reconstruction kernels for committing a raster transform.

Every backend reads one table per kernel so that the CPU reference, the native kernel and
the GPU shader weigh taps with the same numbers. Entry ``i`` holds the kernel at ``i / RES``.
"""

from __future__ import annotations

import math
from enum import StrEnum
from functools import cache

import numpy as np
from numpy.typing import NDArray

# Table entries per unit of the kernel argument; positions round to the nearest entry.
RES = 1024
# A pixel never spreads its footprint over more than this many source pixels per axis.
# Taps grow with the square of the scale, so a folded mesh cannot stall a commit.
MAX_SCALE = 16.0
# Below this share of selected weight a destination pixel stays empty.
MIN_COVERAGE = 1.0 / 1024.0


class ResampleKernel(StrEnum):
    """Interpolation of a committed transform. Values are stored in tool settings."""

    BILINEAR = "Bilinear"
    CATMULL_ROM = "Catmull-Rom"
    LANCZOS3 = "Lanczos-3"
    MAGIC_KERNEL_SHARP = "Magic Kernel Sharp"


DEFAULT_KERNEL = ResampleKernel.LANCZOS3
# Listed in the tool options in this order.
KERNEL_CHOICES = (
    ResampleKernel.LANCZOS3,
    ResampleKernel.CATMULL_ROM,
    ResampleKernel.MAGIC_KERNEL_SHARP,
    ResampleKernel.BILINEAR,
)


def parse_kernel(value: object) -> ResampleKernel:
    """Read a stored setting; anything unknown uses the default kernel."""
    try:
        return ResampleKernel(str(value))
    except ValueError:
        return DEFAULT_KERNEL


def _catmull_rom(x: float) -> float:
    x = abs(x)
    if x < 1.0:
        return (1.5 * x - 2.5) * x * x + 1.0
    if x < 2.0:
        return ((-0.5 * x + 2.5) * x - 4.0) * x + 2.0
    return 0.0


def _lanczos3(x: float) -> float:
    x = abs(x)
    if x == 0.0:
        return 1.0
    if x >= 3.0:
        return 0.0
    px = math.pi * x
    return 3.0 * math.sin(px) * math.sin(px / 3.0) / (px * px)


def _magic(x: float) -> float:
    x = abs(x)
    if x <= 0.5:
        return 0.75 - x * x
    if x <= 1.5:
        return 0.5 * (x - 1.5) ** 2
    return 0.0


def _magic_kernel_sharp(x: float) -> float:
    # Costella's 2013 Magic Kernel Sharp: the quadratic B-spline convolved with the
    # sharpening taps [-1/4, 3/2, -1/4].
    return 1.5 * _magic(x) - 0.25 * (_magic(x - 1.0) + _magic(x + 1.0))


_DEFINITIONS = {
    ResampleKernel.CATMULL_ROM: (_catmull_rom, 2.0, True),
    ResampleKernel.LANCZOS3: (_lanczos3, 3.0, True),
    ResampleKernel.MAGIC_KERNEL_SHARP: (_magic_kernel_sharp, 2.5, False),
}


def kernel_radius(kernel: ResampleKernel) -> float:
    return _DEFINITIONS[kernel][1]


@cache
def kernel_table(kernel: ResampleKernel) -> NDArray[np.float32]:
    """Return the read-only weights of ``kernel`` at ``0, 1/RES, ...`` up to its radius."""
    function, radius, interpolating = _DEFINITIONS[kernel]
    count = math.ceil(radius * RES) + 1
    table = np.array([function(i / RES) for i in range(count)], dtype=np.float64)
    if interpolating:
        # Exact zeros at whole pixels let an unscaled, aligned transform copy pixels.
        table[0] = 1.0
        table[RES::RES] = 0.0
    result = table.astype(np.float32)
    result.flags.writeable = False
    return result
