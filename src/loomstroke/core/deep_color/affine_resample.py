"""Scale and turn selected 16-bit pixels with the kernels of the 8-bit transform (design F3).

The positions, footprints and tap weights are those of `transform_resample_reference`, the
definition the native 8-bit kernel follows; only the values are 16-bit. The native kernel takes
8-bit pixels and the engine is not changed, so this runs in NumPy. Bilinear, which the 8-bit
path samples on the GPU or with Qt, reads the same footprints with the triangle kernel.
"""

from __future__ import annotations

from functools import cache

import numpy as np
from numpy.typing import NDArray

from loomstroke.core.command_image_utils import _affine_bounds
from loomstroke.core.geometry import Affine2D
from loomstroke.core.selection_resample import affine_homography
from loomstroke.core.transform_resample_kernel import (
    MIN_COVERAGE,
    RES,
    ResampleKernel,
    kernel_radius,
    kernel_table,
)
from loomstroke.core.transform_resample_reference import _axis_weights, homography_points

_FULL = 65535
# Destination pixels evaluated together; bounds the temporary arrays.
_CHUNK = 16384

Sampled = tuple[NDArray[np.uint16], NDArray[np.uint8], tuple[int, int, int, int]]


@cache
def _kernel(kernel: ResampleKernel) -> tuple[NDArray[np.float32], float]:
    if kernel is not ResampleKernel.BILINEAR:
        return kernel_table(kernel), kernel_radius(kernel)
    table = np.maximum(0.0, 1.0 - np.arange(RES + 1, dtype=np.float64) / RES)
    result = table.astype(np.float32)
    result.flags.writeable = False
    return result, 1.0


def transform_pixels(
    pixels: NDArray[np.uint16],
    mask: NDArray[np.uint8] | None,
    transform: Affine2D,
    *,
    kernel: ResampleKernel,
    binary: bool,
    page: tuple[int, int],
) -> Sampled | None:
    """The selected pixels where `transform` puts them on the page, cut to the page.

    `pixels` are premultiplied RGBA16 and `mask` their selection; `transform` maps their
    pixel corners to the page. Returns the premultiplied colour of each destination pixel,
    its selection and the rectangle of the page they cover; None when none lands on it.
    With no `mask` every pixel is taken whole and the edges keep 16-bit alpha: the colour is
    the weighted sum over the kernel's footprint, transparent outside the source, and the
    selection is 255 wherever something lands (a layer, 5-7d-3).
    """
    height, width = pixels.shape[:2]
    bounds = _affine_bounds(transform, width, height)
    if bounds is None:
        return None
    x, y, w, h = bounds
    right, bottom = min(x + w, page[0]), min(y + h, page[1])
    x, y = max(0, x), max(0, y)
    w, h = right - x, bottom - y
    if w <= 0 or h <= 0:
        return None
    mapping = affine_homography(transform, (x, y), (w, h))
    if mapping is None:
        return None
    table, radius = _kernel(ResampleKernel(kernel))
    colour = np.zeros((h * w, 4), np.uint16)
    selection = np.zeros(h * w, np.uint8)
    rows_per_chunk = max(1, _CHUNK // w)
    for top in range(0, h, rows_per_chunk):
        rows = range(top, min(h, top + rows_per_chunk))
        u, v, sx, sy = homography_points(mapping, rows)
        start = top * w
        part = slice(start, start + u.size)
        colour[part], selection[part] = _sample(
            pixels, mask, u, v, sx, sy, table, radius, binary=binary
        )
    return colour.reshape(h, w, 4), selection.reshape(h, w), (x, y, w, h)


def _sample(  # noqa: PLR0913 - the source, one band of points and the kernel
    pixels: NDArray[np.uint16],
    mask: NDArray[np.uint8] | None,
    u: NDArray[np.float64],
    v: NDArray[np.float64],
    sx: NDArray[np.float32],
    sy: NDArray[np.float32],
    table: NDArray[np.float32],
    radius: float,
    *,
    binary: bool,
) -> tuple[NDArray[np.uint16], NDArray[np.uint8]]:
    count = u.size
    colour_out = np.zeros((count, 4), np.uint16)
    mask_out = np.zeros(count, np.uint8)
    valid = np.isfinite(u) & np.isfinite(v) & (np.abs(u) < 2.0**30) & (np.abs(v) < 2.0**30)
    points = np.flatnonzero(valid)
    if not points.size:
        return colour_out, mask_out
    x0, wx, total_x = _axis_weights(u[points], sx[points], radius, table)
    y0, wy, total_y = _axis_weights(v[points], sy[points], radius, table)
    colour = np.zeros((points.size, 4), np.float32)
    selected = np.zeros(points.size, np.float32)
    for row, weight_y in enumerate(wy):
        row_colour = np.zeros((points.size, 4), np.float32)
        row_selected = np.zeros(points.size, np.float32)
        for column, weight_x in enumerate(wx):
            tap_colour, tap_selected = _taps(pixels, mask, x0 + column, y0 + row, binary)
            row_colour = row_colour + weight_x[:, None] * tap_colour
            row_selected = row_selected + weight_x * tap_selected
        colour = colour + weight_y[:, None] * row_colour
        selected = selected + weight_y * row_selected
    if mask is None:
        colour_out[points], mask_out[points] = _whole(colour, total_x * total_y)
    else:
        colour_out[points], mask_out[points] = _resolve(
            colour, selected, total_x * total_y, binary=binary
        )
    return colour_out, mask_out


def _taps(
    pixels: NDArray[np.uint16],
    mask: NDArray[np.uint8] | None,
    x: NDArray[np.int64],
    y: NDArray[np.int64],
    binary: bool,
) -> tuple[NDArray[np.float32], NDArray[np.float32]]:
    """Selected premultiplied colour and selection of each tap; zero outside the source."""
    height, width = pixels.shape[:2]
    present = (x >= 0) & (x < width) & (y >= 0) & (y < height)
    x, y = np.clip(x, 0, width - 1), np.clip(y, 0, height - 1)
    if mask is None:
        selected = present.astype(np.float32)
        return pixels[y, x].astype(np.float32) * selected[:, None], selected
    raw = mask[y, x]
    if binary:
        selected = (raw > 127).astype(np.float32)  # noqa: PLR2004
    else:
        selected = raw.astype(np.float32) / np.float32(255.0)
    selected = np.where(present, selected, np.float32(0.0))
    return pixels[y, x].astype(np.float32) * selected[:, None], selected


def _resolve(
    colour: NDArray[np.float32],
    selected: NDArray[np.float32],
    norm: NDArray[np.float32],
    *,
    binary: bool,
) -> tuple[NDArray[np.uint16], NDArray[np.uint8]]:
    """As the 8-bit reference resolves its sums, with 16-bit colour and an 8-bit selection."""
    with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
        coverage = selected / norm
        if binary:
            keep = (norm > 0) & (coverage >= np.float32(0.5))
            mask = np.where(keep, 255, 0).astype(np.uint8)
        else:
            level = np.clip(np.floor(coverage * np.float32(255.0) + np.float32(0.5)), 0, 255)
            keep = (norm > 0) & (coverage > np.float32(MIN_COVERAGE)) & (level > 0)
            mask = np.where(keep, level, 0).astype(np.uint8)
        resolved = np.floor(colour / selected[:, None] + np.float32(0.5))
    resolved = np.where(np.isfinite(resolved), resolved, 0)
    alpha = np.clip(resolved[:, 3], 0, _FULL)
    channels = np.minimum(np.clip(resolved[:, :3], 0, _FULL), alpha[:, None])
    out = np.concatenate((channels, alpha[:, None]), axis=1)
    return np.where(keep[:, None], out, 0).astype(np.uint16), mask


def _whole(
    colour: NDArray[np.float32], norm: NDArray[np.float32]
) -> tuple[NDArray[np.uint16], NDArray[np.uint8]]:
    """The weighted sum of whole pixels: premultiplied, so transparent outside the source."""
    with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
        resolved = np.floor(colour / norm[:, None] + np.float32(0.5))
    resolved = np.where(np.isfinite(resolved), resolved, 0)
    alpha = np.clip(resolved[:, 3], 0, _FULL)
    channels = np.minimum(np.clip(resolved[:, :3], 0, _FULL), alpha[:, None])
    out = np.concatenate((channels, alpha[:, None]), axis=1).astype(np.uint16)
    return out, np.where(alpha > 0, 255, 0).astype(np.uint8)


def shifted(transform: Affine2D, dx: int, dy: int) -> Affine2D:
    """`transform` of a source whose corner moved to (dx, dy) of the old one."""
    x, y = transform.apply(float(dx), float(dy))
    return Affine2D(transform.a, transform.b, transform.c, transform.d, x, y)
