"""
Flood fill implementation for raster layers.

Provides scanline flood fill with optional gap-closing preprocessing.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, cast

import numpy as np
from numpy.typing import NDArray

logger = logging.getLogger(__name__)

Span = tuple[int, int, int]


@dataclass(frozen=True)
class FloodFillResult:
    spans: list[Span]
    bounds: tuple[int, int, int, int] | None
    # With anti-aliasing: how much of each pixel of `bounds` the fill covers, 0..255.
    coverage: NDArray[Any] | None = None


def flood_fill_spans(
    reference: NDArray[Any],
    seed_x: int,
    seed_y: int,
    *,
    tolerance: int,
    gap_close_px: int,
    connectivity: int = 8,
    allowed: NDArray[Any] | None = None,
    photoshop: bool = True,
    anti_alias: bool = False,
) -> FloodFillResult:
    """Fill from the seed over the pixels similar to it.

    ``photoshop`` compares colours as Photoshop's paint bucket does (`photoshop_similarity`);
    otherwise every channel, alpha included, may differ by ``tolerance``. ``anti_alias`` adds
    Photoshop's soft edge (`photoshop_edge_coverage`) as ``coverage``. Photoshop's paint
    bucket is 4-connected. The reference is RGBA, red first.
    """
    if connectivity not in (4, 8):
        raise ValueError("Only 4- and 8-connectivity are supported")

    data = _ensure_rgba_uint8(reference)
    height, width = data.shape[:2]
    if seed_x < 0 or seed_y < 0 or seed_x >= width or seed_y >= height:
        return FloodFillResult([], None)

    tol = max(0, min(int(tolerance), 255))
    gap = max(0, int(gap_close_px))
    seed = data[seed_y, seed_x]

    similar = (
        _photoshop_similar_pixels(data, seed, tol)
        if photoshop
        else _similar_pixels(data, seed, tol)
    )
    fillable = _close_gaps(similar, gap) if gap > 0 else similar
    if allowed is not None:
        if allowed.shape != (height, width):
            raise ValueError("Fill coverage must have the same size as the reference.")
        fillable = fillable & (allowed > 0)

    if not fillable[seed_y, seed_x]:
        return FloodFillResult([], None)

    spans = _scanline_fill(fillable, seed_x, seed_y, connectivity)
    bounds = _bounds_from_spans(spans)
    if anti_alias and bounds is not None and seed[3] == 255:
        return _anti_aliased(data, seed, tol, spans, bounds, allowed)
    return FloodFillResult(spans, bounds)


def _anti_aliased(
    data: NDArray[Any],
    seed: NDArray[Any],
    tolerance: int,
    spans: list[Span],
    bounds: tuple[int, int, int, int],
    allowed: NDArray[Any] | None,
) -> FloodFillResult:
    """The fill of ``spans`` with Photoshop's soft edge, in the bounds one pixel wider."""
    height, width = data.shape[:2]
    x, y, w, h = bounds
    left, top = max(0, x - 1), max(0, y - 1)
    right, bottom = min(width, x + w + 1), min(height, y + h + 1)
    filled = np.zeros((bottom - top, right - left), dtype=bool)
    for row, x0, x1 in spans:
        filled[row - top, x0 - left : x1 - left + 1] = True
    window = data[top:bottom, left:right]
    # Photoshop was measured on opaque pixels only: others keep the hard edge.
    eligible = window[:, :, 3] == 255
    if allowed is not None:
        eligible &= allowed[top:bottom, left:right] > 0
    coverage = photoshop_edge_coverage(window, seed, tolerance, filled, eligible)
    rows, columns = np.nonzero(coverage)
    x0, y0 = int(columns.min()), int(rows.min())
    coverage = coverage[y0 : int(rows.max()) + 1, x0 : int(columns.max()) + 1]
    edge_spans = [
        (row + top + y0, x0_ + left + x0, x1_ + left + x0) for row, x0_, x1_ in _runs(coverage)
    ]
    edge_bounds = (left + x0, top + y0, coverage.shape[1], coverage.shape[0])
    return FloodFillResult(edge_spans, edge_bounds, coverage)


def _runs(mask: NDArray[Any]) -> list[Span]:
    """The runs of the pixels that are not zero, row by row."""
    runs: list[Span] = []
    for row, values in enumerate(mask):
        edges = np.diff(np.pad((values > 0).astype(np.int8), 1))
        starts, ends = np.flatnonzero(edges == 1), np.flatnonzero(edges == -1)
        runs.extend((row, int(a), int(b) - 1) for a, b in zip(starts, ends, strict=True))
    return runs


def _ensure_rgba_uint8(reference: NDArray[Any]) -> NDArray[Any]:
    data = np.asarray(reference)
    if data.ndim != 3 or data.shape[2] not in (3, 4):
        raise ValueError("reference must be an HxWx3 or HxWx4 array")

    if data.dtype != np.uint8:
        data = np.clip(data, 0, 255).astype(np.uint8)

    if data.shape[2] == 3:
        height, width = data.shape[:2]
        alpha = np.full((height, width, 1), 255, dtype=np.uint8)
        data = np.concatenate([data, alpha], axis=2)

    return data


def _similarity_mask(reference: NDArray[Any], seed: NDArray[Any], tolerance: int) -> NDArray[Any]:
    ref_int = reference.astype(np.int16, copy=False)
    seed_int = seed.astype(np.int16, copy=False)
    diff = np.abs(ref_int - seed_int)
    dist = diff.max(axis=2)
    return cast("NDArray[Any]", dist <= tolerance)


def photoshop_similarity(
    reference: NDArray[Any], seed: NDArray[Any], tolerance: int
) -> NDArray[Any]:
    """The pixels that Photoshop's paint bucket takes as the seed's colour (RGBA, red first).

    Measured on Photoshop 27.5 over COM (2026-12-14): every colour channel within
    ``tolerance`` of the seed, and each difference R-G, G-B and B-R, halved and rounded down,
    within ``tolerance // 2`` of the seed's. Alpha is not compared: a transparent seed takes
    every transparent pixel and only those, any other seed no transparent pixel.
    """
    alpha = reference[:, :, 3]
    if int(seed[3]) == 0:
        return cast("NDArray[Any]", alpha == 0)
    pixels = reference[:, :, :3].astype(np.int16)
    wanted = seed[:3].astype(np.int16)
    similar = np.all(np.abs(pixels - wanted) <= tolerance, axis=2)
    half = tolerance // 2
    for a, b in _PAIRS:
        hue = (pixels[:, :, a] - pixels[:, :, b]) // 2 - (wanted[a] - wanted[b]) // 2
        similar &= np.abs(hue) <= half
    return cast("NDArray[Any]", similar & (alpha > 0))


# The colour differences that Photoshop compares, in its order: R-G, G-B and B-R.
_PAIRS = ((0, 1), (1, 2), (2, 0))


def photoshop_excess(pixels: NDArray[Any], seed: NDArray[Any], tolerance: int) -> NDArray[Any]:
    """How far past ``tolerance`` the RGB rows of ``pixels`` are from the seed, as Photoshop's
    soft edge measures it; at most 0 for a similar pixel."""
    pixels = pixels[..., :3].astype(np.int32)
    wanted = seed[:3].astype(np.int32)
    excess = np.abs(pixels - wanted).max(axis=-1) - tolerance
    for a, b in _PAIRS:
        hue = np.abs((pixels[..., a] - pixels[..., b]) // 2 - (wanted[a] - wanted[b]) // 2)
        excess = np.maximum(excess, 2 * (hue - tolerance // 2) - 1)
    return cast("NDArray[Any]", excess)


def photoshop_edge_coverage(
    reference: NDArray[Any],
    seed: NDArray[Any],
    tolerance: int,
    filled: NDArray[Any],
    eligible: NDArray[Any],
) -> NDArray[Any]:
    """The coverage 0..255 of a fill of ``filled`` with Photoshop's anti-aliasing.

    Measured on Photoshop 27.5 over COM (2026-12-14) with opaque 8-bit pixels, and equal to it
    in every pixel of 336 fills. The filled pixels take 255. Only the pixels next to them (of
    the eight around) are partly covered: each takes a step x = ceil(e * 127 / 256) from how
    far it is past the tolerance (`photoshop_excess`, e), and the coverage
    round(255 * (1 - x / H)). H, one width for the whole fill, is twice the weighted mean of
    the steps plus one, at most 127; a pixel weighs 2 when filled pixels lie above and below
    it, or on its left and right columns with none above or below, otherwise 1.

    A step of 0 or less (a similar pixel that touches the fill only at a corner) covers the
    pixel whole. Only ``eligible`` pixels take a soft edge.
    """
    height, width = filled.shape
    coverage = filled.astype(np.uint8) * np.uint8(255)
    padded = np.pad(filled, 1)

    def near(dy: int, dx: int) -> NDArray[Any]:
        return padded[1 + dy : 1 + dy + height, 1 + dx : 1 + dx + width]

    up, down, left, right = near(-1, 0), near(1, 0), near(0, -1), near(0, 1)
    left_column = near(-1, -1) | left | near(1, -1)
    right_column = near(-1, 1) | right | near(1, 1)
    edge = (up | down | left_column | right_column) & ~filled & eligible
    if not edge.any():
        return coverage
    steps = -((-(photoshop_excess(reference[edge], seed, tolerance) * 127)) // 256)
    double = (up & down) | (left_column & right_column & ~up & ~down)
    weights = 1 + double[edge].astype(np.int64)
    total, count = int((steps * weights).sum()), int(weights.sum())
    # 2 * ceil(mean - 1/2) + 1, in whole numbers: a mean of k + 1/2 gives 2k + 1.
    widest = max(1, min(2 * -(-(2 * total - count) // (2 * count)) + 1, 127))
    remaining = np.clip(widest - steps, 0, widest)
    coverage[edge] = ((2 * 255 * remaining + widest) // (2 * widest)).astype(np.uint8)
    return coverage


def photoshop_8bit(values: NDArray[Any]) -> NDArray[Any]:
    """16-bit samples as the 8-bit values that Photoshop compares in a 16-bit document.

    Photoshop holds 0..32768 (measured 2026-12-14): floor(v * 32768 / 65535), then
    round(v15 * 255 / 32768). It differs from (v + 128) // 257 by one at 254 values.
    """
    fifteen = values.astype(np.uint32) * 32768 // 65535
    return cast("NDArray[Any]", ((fifteen * 255 + 16384) // 32768).astype(np.uint8))


def _apply_gap_close(similar: NDArray[Any], radius: int) -> NDArray[Any]:
    boundary = ~similar
    closed = _erode(_dilate(boundary, radius), radius)
    return cast("NDArray[Any]", similar & ~closed)


try:
    from scipy.ndimage import binary_dilation, binary_erosion  # noqa: PLC0415

    _HAS_SCIPY = True
except ImportError:
    _HAS_SCIPY = False


def _dilate(mask: NDArray[Any], radius: int) -> NDArray[Any]:
    out = mask.astype(bool, copy=False)
    if _HAS_SCIPY:
        struct = np.ones((2 * radius + 1, 2 * radius + 1), dtype=bool)
        return cast("NDArray[Any]", binary_dilation(out, structure=struct, iterations=1))
    for _ in range(radius):
        padded = np.pad(out, 1, mode="constant", constant_values=False)
        out = (
            padded[:-2, :-2]
            | padded[:-2, 1:-1]
            | padded[:-2, 2:]
            | padded[1:-1, :-2]
            | padded[1:-1, 1:-1]
            | padded[1:-1, 2:]
            | padded[2:, :-2]
            | padded[2:, 1:-1]
            | padded[2:, 2:]
        )
    return out


def _erode(mask: NDArray[Any], radius: int) -> NDArray[Any]:
    if _HAS_SCIPY:
        out = mask.astype(bool, copy=False)
        struct = np.ones((2 * radius + 1, 2 * radius + 1), dtype=bool)
        return cast("NDArray[Any]", binary_erosion(out, structure=struct, iterations=1))
    return ~_dilate(~mask, radius)


def _native(name: str, *arguments: Any) -> Any | None:
    """Run one kernel of the packaged extension; None tells the caller to run its Python code.

    None covers a Python without a usable extension, arguments that the kernel declines and
    a kernel that raises, so a broken build degrades to Python instead of failing the fill.
    """
    from ..paint_media.native import native_kernel  # noqa: PLC0415 - imports the stroke engines

    kernel = native_kernel(name)
    if kernel is None:
        return None
    try:
        return kernel(*arguments)
    except Exception:
        logger.debug("Native %s failed; using Python", name, exc_info=True)
        return None


def _similar_pixels(data: NDArray[Any], seed: NDArray[Any], tolerance: int) -> NDArray[Any]:
    """Return ``_similarity_mask`` of an RGBA image, from the native kernel when it is usable."""
    similar = _native("similarity_mask", np.ascontiguousarray(data), seed.tolist(), tolerance)
    if similar is None:
        return _similarity_mask(data, seed, tolerance)
    return cast("NDArray[Any]", similar)


def _photoshop_similar_pixels(
    data: NDArray[Any], seed: NDArray[Any], tolerance: int
) -> NDArray[Any]:
    """Return `photoshop_similarity` of an RGBA image, from the native kernel when it is usable."""
    similar = _native(
        "photoshop_similarity_mask", np.ascontiguousarray(data), seed.tolist(), tolerance
    )
    if similar is None:
        return photoshop_similarity(data, seed, tolerance)
    return cast("NDArray[Any]", similar)


def _close_gaps(similar: NDArray[Any], radius: int) -> NDArray[Any]:
    """Return ``_apply_gap_close`` of a bool mask, from the native kernel when it is usable.

    The kernel reproduces the NumPy closing. scipy's erosion counts the outside of the image
    as empty, which gives another result within ``radius`` pixels of the edge, so a Python
    with scipy keeps the closing it had.
    """
    fillable = None
    if not _HAS_SCIPY:
        fillable = _native("apply_gap_close", np.ascontiguousarray(similar).view(np.uint8), radius)
    if fillable is None:
        return _apply_gap_close(similar, radius)
    return cast("NDArray[Any]", fillable)


def _scanline_fill(
    fillable: NDArray[Any], seed_x: int, seed_y: int, connectivity: int = 8
) -> list[Span]:
    """Collect the filled spans, preferring the native walk of the packaged extension.

    The pure-Python span walk below indexes the mask one pixel at a time, which
    costs roughly 330 ms per megapixel -- 0.7 s at 1080p and 2.7 s at 4K, well
    past the interactive budget. The Rust kernel does the same walk natively and
    returns the same spans in the same order, so it is a drop-in replacement;
    without a usable extension, or when the kernel fails, the Python walk runs.
    """
    spans = _scanline_fill_native(fillable, seed_x, seed_y, connectivity)
    if spans is None:
        return _scanline_fill_python(fillable, seed_x, seed_y, connectivity)
    return spans


def _scanline_fill_native(
    fillable: NDArray[Any], seed_x: int, seed_y: int, connectivity: int = 8
) -> list[Span] | None:
    """Return the spans from the native kernel, or None when the Python walk has to run."""
    if not (
        isinstance(fillable, np.ndarray) and fillable.ndim == 2 and fillable.dtype.kind in "biuf"
    ):
        return None
    # One byte per pixel, set where the Python walk's truth test passes.
    mask = fillable if fillable.dtype == np.bool_ else fillable != 0
    mask = np.ascontiguousarray(mask).view(np.uint8)
    spans = _native("scanline_fill", mask, int(seed_x), int(seed_y), connectivity == 8)
    return cast("list[Span] | None", spans)


def _scanline_fill_python(
    fillable: NDArray[Any], seed_x: int, seed_y: int, connectivity: int = 8
) -> list[Span]:
    height, width = fillable.shape
    visited = np.zeros_like(fillable, dtype=bool)
    spans: list[Span] = []
    stack: list[tuple[int, int]] = [(seed_x, seed_y)]

    while stack:
        x, y = stack.pop()
        if y < 0 or y >= height or x < 0 or x >= width:
            continue
        if visited[y, x] or not fillable[y, x]:
            continue

        x0 = x
        while x0 > 0 and fillable[y, x0 - 1] and not visited[y, x0 - 1]:
            x0 -= 1
        x1 = x
        while x1 < width - 1 and fillable[y, x1 + 1] and not visited[y, x1 + 1]:
            x1 += 1

        visited[y, x0 : x1 + 1] = True
        spans.append((y, x0, x1))

        for ny in (y - 1, y + 1):
            if ny < 0 or ny >= height:
                continue
            # Diagonal neighbours widen the scan by one pixel on each side.
            reach = 1 if connectivity == 8 else 0
            nx = x0 - reach
            nx_end = x1 + reach
            while nx <= nx_end:
                if 0 <= nx < width and fillable[ny, nx] and not visited[ny, nx]:
                    stack.append((nx, ny))
                    nx += 1
                    while nx <= nx_end and 0 <= nx < width:
                        if not fillable[ny, nx] or visited[ny, nx]:
                            break
                        nx += 1
                    continue
                nx += 1

    return spans


def _bounds_from_spans(spans: Iterable[Span]) -> tuple[int, int, int, int] | None:
    spans_list = list(spans)
    if not spans_list:
        return None
    min_x = min(span[1] for span in spans_list)
    max_x = max(span[2] for span in spans_list)
    min_y = min(span[0] for span in spans_list)
    max_y = max(span[0] for span in spans_list)
    return (min_x, min_y, max_x - min_x + 1, max_y - min_y + 1)


__all__ = ["FloodFillResult", "Span", "flood_fill_spans"]
