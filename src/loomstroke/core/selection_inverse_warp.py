"""Tile a document-space inverse map and resample the original selection once."""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol

import cv2
import numpy as np
from numpy.typing import NDArray

from .selection_clipboard import SelectionPayload
from .selection_projective import read_selection_pixels
from .selection_resample import high_quality, resample_bands
from .transform_resample_kernel import ResampleKernel

Bounds = tuple[int, int, int, int]
Raster = tuple[NDArray[np.uint8], NDArray[np.uint8], Bounds]

# Destination pixels per tile of the native sampler (an 8K cage: 1.36 -> 0.52 s).
_NATIVE_TILE_PIXELS = 1 << 20


def warp_backing_fits(*bounds: Bounds) -> bool:
    """Limit the complete backing (including space between a selection and its destination)."""
    left = min(rect[0] for rect in bounds)
    top = min(rect[1] for rect in bounds)
    right = max(rect[0] + rect[2] for rect in bounds)
    bottom = max(rect[1] + rect[3] for rect in bounds)
    return (
        min(left, top) >= -(2**31)
        and max(right, bottom) < 2**31
        and (right - left) * (bottom - top) <= 100_000_000
    )


def _tile_height(tile_width: int, native: bool) -> int:
    """Each tile maps its pixels in one call; small tiles spend an 8K map on per-call
    setup. NumPy's sampler keeps small tiles, whose temporaries stay in cache."""
    if native:
        return min(512, _NATIVE_TILE_PIXELS // tile_width)
    return min(128, 65536 // tile_width)


Sampler = Callable[
    [NDArray[np.float32], NDArray[np.float32], NDArray[np.bool_]],
    tuple[NDArray[np.uint8], NDArray[np.uint8]],
]


def _bilinear_sampler(
    image: NDArray[np.uint8],
    mask: NDArray[np.uint8],
    *,
    binary: bool,
    premultiplied: bool,
    periodic_axis: str | None,
) -> tuple[Sampler, bool]:
    """``_sample`` for each tile, and whether it runs natively (and takes large tiles).

    The native kernel returns the same bytes; a tile it declines uses ``_sample``.
    """

    def reference(
        mx: NDArray[np.float32], my: NDArray[np.float32], inside: NDArray[np.bool_]
    ) -> tuple[NDArray[np.uint8], NDArray[np.uint8]]:
        return _sample(
            image,
            mask,
            mx,
            my,
            inside,
            binary=binary,
            premultiplied=premultiplied,
            periodic_axis=periodic_axis,
        )

    from .paint_media.native import native_kernel  # noqa: PLC0415 - imports the stroke engines

    kernel = native_kernel("sample_selection_bilinear")
    if kernel is None:
        return reference, False
    # Copied once here when the rows are padded, rather than by every tile.
    pixels, coverage = np.ascontiguousarray(image), np.ascontiguousarray(mask)
    flags = (binary, premultiplied, periodic_axis in {"x", "xy"}, periodic_axis in {"y", "xy"})

    def native(
        mx: NDArray[np.float32], my: NDArray[np.float32], inside: NDArray[np.bool_]
    ) -> tuple[NDArray[np.uint8], NDArray[np.uint8]]:
        sampled = kernel(
            pixels,
            coverage,
            np.ascontiguousarray(mx, dtype=np.float32),
            np.ascontiguousarray(my, dtype=np.float32),
            np.ascontiguousarray(inside, dtype=bool),
            *flags,
        )
        return reference(mx, my, inside) if sampled is None else sampled

    return native, True


class InverseGeometry(Protocol):
    @property
    def valid(self) -> bool: ...

    @property
    def bounds(self) -> Bounds: ...

    def inverse_map(
        self, bounds: Bounds
    ) -> tuple[NDArray[np.float32], NDArray[np.float32], NDArray[np.bool_]]: ...


def _sample(
    image: NDArray[np.uint8],
    mask: NDArray[np.uint8],
    mx: NDArray[np.float32],
    my: NDArray[np.float32],
    inside: NDArray[np.bool_],
    *,
    binary: bool,
    premultiplied: bool,
    periodic_axis: str | None,
) -> tuple[NDArray[np.uint8], NDArray[np.uint8]]:
    height, width = mask.shape
    ix, iy = np.floor(mx).astype(np.int32), np.floor(my).astype(np.int32)
    fx, fy = mx - ix.astype(np.float32), my - iy.astype(np.float32)
    color = np.zeros((*mx.shape, 4), np.float32)
    coverage = np.zeros(mx.shape, np.float32)

    def source(
        x: NDArray[np.int32], y: NDArray[np.int32]
    ) -> tuple[NDArray[np.int32], NDArray[np.int32], NDArray[np.float32]]:
        valid = inside.copy()
        if periodic_axis in {"x", "xy"}:
            x = x % width
        else:
            valid &= (x >= 0) & (x < width)
            x = x.clip(0, width - 1)
        if periodic_axis in {"y", "xy"}:
            y = y % height
        else:
            valid &= (y >= 0) & (y < height)
            y = y.clip(0, height - 1)
        selected = mask[y, x]
        weight = (selected > 127).astype(np.float32) if binary else selected.astype(np.float32)
        if not binary:
            weight /= 255
        return x, y, weight * valid

    for dx, wx in ((0, 1 - fx), (1, fx)):
        for dy, wy in ((0, 1 - fy), (1, fy)):
            x, y, selected = source(ix + dx, iy + dy)
            weight = wx * wy * selected
            coverage += weight
            pixels = image[y, x].astype(np.float32)
            if not premultiplied:
                pixels[..., :3] *= pixels[..., 3:] / 255
            color += pixels * weight[..., None]

    if binary:
        _, _, nearest = source(np.rint(mx).astype(np.int32), np.rint(my).astype(np.int32))
        out_mask = nearest.astype(np.uint8) * 255
    else:
        np.divide(color, coverage[..., None], out=color, where=coverage[..., None] > 0)
        out_mask = np.rint(coverage * 255).clip(0, 255).astype(np.uint8)
    if not premultiplied:
        alpha = color[..., 3:]
        np.divide(color[..., :3] * 255, alpha, out=color[..., :3], where=alpha > 0)
    return np.rint(color).clip(0, 255).astype(np.uint8), out_mask


def warp_inverse_payload(
    payload: SelectionPayload,
    geometry: InverseGeometry,
    *,
    premultiplied: bool,
    mask_mode: str,
    canvas_size: tuple[int, int] | None = None,
    kernel: ResampleKernel = ResampleKernel.BILINEAR,
) -> Raster | None:
    if not geometry.valid:
        return None
    x, y, w, h = geometry.bounds
    if canvas_size is not None:
        right, bottom = min(x + w, canvas_size[0]), min(y + h, canvas_size[1])
        x, y = max(0, x), max(0, y)
        w, h = right - x, bottom - y
    if w <= 0 or h <= 0 or not warp_backing_fits(payload.bounds, (x, y, w, h)):
        return None
    periodic_axis = getattr(geometry, "periodic_axis", None)
    with read_selection_pixels(payload, premultiplied=premultiplied) as (image, mask):
        if image is None or mask is None or image.shape[:2] != mask.shape or 0 in mask.shape:
            return None
        if high_quality(kernel):
            sampled = resample_bands(
                image,
                mask,
                kernel,
                (x, y, w, h),
                geometry.inverse_map,
                premultiplied=premultiplied,
                mask_mode=mask_mode,
                periodic_axis=periodic_axis,
            )
            if sampled is not None:
                return sampled[0], sampled[1], (x, y, w, h)
        output = np.empty((h, w, 4), np.uint8)
        selection = np.empty((h, w), np.uint8)
        # A fully selected source can use OpenCV's native four-channel sampler.
        native = premultiplied and periodic_axis is None and max(mask.shape) < 32767
        native = native and cv2.minMaxLoc(mask)[0] == 255
        binary = mask_mode == "binary"
        sample, fast = _bilinear_sampler(
            image, mask, binary=binary, premultiplied=premultiplied, periodic_axis=periodic_axis
        )
        tile_width = min(w, 2048)
        tile_height = _tile_height(tile_width, native or fast)
        for row in range(0, h, tile_height):
            for col in range(0, w, tile_width):
                tw, th = min(tile_width, w - col), min(tile_height, h - row)
                mx, my, inside = geometry.inverse_map((x + col, y + row, tw, th))
                region = np.s_[row : row + th, col : col + tw]
                if not inside.any():
                    output[region] = 0
                    selection[region] = 0
                    continue
                if native:
                    # At a soft edge the mask accounts for coverage. Extend source
                    # colors through that edge so the compositor applies it once.
                    output[region] = cv2.remap(
                        image,
                        mx,
                        my,
                        cv2.INTER_LINEAR,
                        borderMode=cv2.BORDER_CONSTANT if binary else cv2.BORDER_REPLICATE,
                    )
                    sampled = cv2.remap(
                        mask, mx, my, cv2.INTER_NEAREST if binary else cv2.INTER_LINEAR
                    )
                    selection[region] = sampled * inside
                else:
                    output[region], selection[region] = sample(mx, my, inside)
                output[region][selection[region] == 0] = 0
        return output, selection, (x, y, w, h)
