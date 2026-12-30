"""Resample a committed selection transform with a high-quality kernel.

The transform paths call these helpers with the kernel chosen for the commit. Each one
returns None when it does not sample, and the caller keeps its bilinear sampling. Straight
(non-premultiplied) pixels are premultiplied for sampling and divided again afterwards, so
that transparent pixels lend no color to their neighbors.
"""

from __future__ import annotations

from collections.abc import Callable

import numpy as np
from numpy.typing import NDArray

from .geometry import Affine2D
from .transform_resample import ResampleSession
from .transform_resample_kernel import ResampleKernel
from .transform_resample_reference import GridMap, Homography, ResampleSource

Bounds = tuple[int, int, int, int]
Pixels = tuple[NDArray[np.uint8], NDArray[np.uint8]]
InverseMap = Callable[[Bounds], tuple[NDArray[np.float32], NDArray[np.float32], NDArray[np.bool_]]]

# A band of this many destination pixels bounds the per-pixel maps held at once.
BAND_PIXELS = 8 * 1024 * 1024
_ROWS = 1024


def high_quality(kernel: ResampleKernel | None) -> bool:
    return kernel is not None and kernel is not ResampleKernel.BILINEAR


def premultiply(rgba: NDArray[np.uint8]) -> NDArray[np.uint8]:
    """Round ``rgb * alpha / 255`` to the nearest level."""
    result = np.array(rgba, dtype=np.uint8, copy=True)
    for top in range(0, result.shape[0], _ROWS):
        rows = result[top : top + _ROWS]
        alpha = rows[..., 3:4].astype(np.uint16)
        rows[..., :3] = (rows[..., :3].astype(np.uint16) * alpha + 127) // 255
    return result


def unpremultiply(rgba: NDArray[np.uint8]) -> NDArray[np.uint8]:
    """Round ``rgb * 255 / alpha`` to the nearest level; transparent pixels are zero."""
    result = np.array(rgba, dtype=np.uint8, copy=True)
    for top in range(0, result.shape[0], _ROWS):
        rows = result[top : top + _ROWS]
        alpha = rows[..., 3:4].astype(np.uint32)
        value = (rows[..., :3].astype(np.uint32) * 255 + alpha // 2) // np.maximum(alpha, 1)
        rows[..., :3] = np.where(alpha > 0, np.minimum(value, 255), 0)
    return result


def _source(
    image: NDArray[np.uint8],
    mask: NDArray[np.uint8],
    *,
    premultiplied: bool,
    mask_mode: str,
    periodic_axis: str | None = None,
) -> ResampleSource:
    return ResampleSource(
        image if premultiplied else premultiply(image),
        mask,
        binary=mask_mode == "binary",
        periodic_x=periodic_axis in {"x", "xy"},
        periodic_y=periodic_axis in {"y", "xy"},
    )


def _finish(result: Pixels | None, premultiplied: bool) -> Pixels | None:
    if result is None or premultiplied:
        return result
    return unpremultiply(result[0]), result[1]


def resample_homography(
    image: NDArray[np.uint8],
    mask: NDArray[np.uint8],
    kernel: ResampleKernel,
    mapping: Homography,
    *,
    premultiplied: bool,
    mask_mode: str,
) -> Pixels | None:
    """Sample the destination of a projective map; None keeps the bilinear path."""
    if not high_quality(kernel):
        return None
    source = _source(image, mask, premultiplied=premultiplied, mask_mode=mask_mode)
    with ResampleSession(source, kernel) as session:
        return _finish(session(mapping), premultiplied)


def resample_bands(  # noqa: PLR0913 - the source, its kernel and the destination map
    image: NDArray[np.uint8],
    mask: NDArray[np.uint8],
    kernel: ResampleKernel,
    bounds: Bounds,
    inverse_map: InverseMap,
    *,
    premultiplied: bool,
    mask_mode: str,
    periodic_axis: str | None = None,
) -> Pixels | None:
    """Sample a per-pixel inverse map in row bands; None keeps the bilinear path.

    ``inverse_map`` returns source index positions for document-space bounds. Each band
    asks for one extra pixel on every side so that its footprints match the whole map.
    """
    if not high_quality(kernel):
        return None
    x, y, width, height = bounds
    rows = max(1, min(height, BAND_PIXELS // max(1, width)))
    color = np.zeros((height, width, 4), np.uint8)
    selection = np.zeros((height, width), np.uint8)
    source = _source(
        image, mask, premultiplied=premultiplied, mask_mode=mask_mode, periodic_axis=periodic_axis
    )
    with ResampleSession(source, kernel) as session:
        for top in range(0, height, rows):
            band = min(rows, height - top)
            map_x, map_y, inside = inverse_map((x - 1, y + top - 1, width + 2, band + 2))
            if not inside[1:-1, 1:-1].any():
                continue
            result = session(GridMap(map_x, map_y, inside, (1, 1, width, band)))
            if result is None:
                return None
            color[top : top + band], selection[top : top + band] = result
    return _finish((color, selection), premultiplied)


def homography_from_forward(
    matrix: NDArray[np.number], origin: tuple[int, int], size: tuple[int, int]
) -> Homography | None:
    """Invert a source-to-destination index map whose destination starts at ``origin``."""
    forward = np.array(matrix, dtype=np.float64)
    forward[0, :] -= float(origin[0]) * forward[2, :]
    forward[1, :] -= float(origin[1]) * forward[2, :]
    try:
        inverse = np.linalg.inv(forward)
    except np.linalg.LinAlgError:
        return None
    if not np.isfinite(inverse).all():
        return None
    values = tuple(float(value) for value in inverse.reshape(9))
    return Homography(values, int(size[0]), int(size[1]))  # type: ignore[arg-type]


def affine_homography(
    transform: Affine2D, origin: tuple[int, int], size: tuple[int, int]
) -> Homography | None:
    """Map destination pixel ``(i, j)`` from ``origin`` to its source index position.

    Pixel centers lie at ``+ 0.5`` in document space, as in the bilinear raster path.
    """
    inverse = transform.inverse()
    if inverse is None:
        return None
    cx, cy = origin[0] + 0.5, origin[1] + 0.5
    matrix = (
        inverse.a,
        inverse.b,
        inverse.a * cx + inverse.b * cy + inverse.tx - 0.5,
        inverse.c,
        inverse.d,
        inverse.c * cx + inverse.d * cy + inverse.ty - 0.5,
        0.0,
        0.0,
        1.0,
    )
    if not np.isfinite(matrix).all():
        return None
    return Homography(matrix, int(size[0]), int(size[1]))


def integer_translation(transform: Affine2D) -> bool:
    """A move by whole pixels copies the selection exactly with every kernel."""
    return (
        transform.a == 1.0
        and transform.b == 0.0
        and transform.c == 0.0
        and transform.d == 1.0
        and float(transform.tx).is_integer()
        and float(transform.ty).is_integer()
    )
