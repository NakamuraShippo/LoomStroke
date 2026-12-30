"""The arithmetic of a committed transform's resampling, in NumPy.

This is the definition the native kernel (``native/loomstroke-core/src/transform/resample.rs``)
follows bit for bit: positions and footprints in float64, tap weights and sums in float32,
each term in the order written here. The GPU shader follows the same steps in float32.

A destination pixel reads the source around ``(u, v)``, its position in source pixel indices
(pixel ``i`` has its center at ``i``). Its footprint widens the kernel by ``(sx, sy)``, the
source pixels covered by one destination step, so that a reduction averages instead of
skipping pixels. Colors are weighted by the selection: the result is the selected color
resampled, and its coverage is the resampled selection.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
from numpy.typing import NDArray

from .transform_resample_kernel import (
    MAX_SCALE,
    MIN_COVERAGE,
    RES,
    ResampleKernel,
    kernel_radius,
    kernel_table,
)

# Destination pixels evaluated together; bounds the temporary arrays.
_CHUNK = 16384


@dataclass(frozen=True, slots=True)
class ResampleSource:
    """Premultiplied pixels (``H x W x 4``) and their selection (``H x W``)."""

    image: NDArray[np.uint8]
    mask: NDArray[np.uint8]
    binary: bool = False
    periodic_x: bool = False
    periodic_y: bool = False


@dataclass(frozen=True, slots=True)
class Homography:
    """Destination pixel ``(i, j)`` reads source ``(h0 i + h1 j + h2, h3 i + h4 j + h5)``
    divided by ``h6 i + h7 j + h8``, for a ``width x height`` destination."""

    matrix: tuple[float, float, float, float, float, float, float, float, float]
    width: int
    height: int


@dataclass(frozen=True, slots=True)
class GridMap:
    """Per-pixel source positions. ``window`` ``(x, y, w, h)`` names the destination
    pixels inside the arrays; the pixels around it only shape the footprints at its edge."""

    map_x: NDArray[np.float32]
    map_y: NDArray[np.float32]
    inside: NDArray[np.bool_]
    window: tuple[int, int, int, int]


def _clamp_scale(scale: NDArray[np.float32]) -> NDArray[np.float32]:
    scale = np.where(scale >= np.float32(1.0), scale, np.float32(1.0))
    return np.where(scale > np.float32(MAX_SCALE), np.float32(MAX_SCALE), scale)


def homography_points(
    mapping: Homography, rows: range
) -> tuple[NDArray[np.float64], NDArray[np.float64], NDArray[np.float32], NDArray[np.float32]]:
    """Positions and footprints of the destination rows, flattened."""
    h0, h1, h2, h3, h4, h5, h6, h7, h8 = (float(value) for value in mapping.matrix)
    i = np.tile(np.arange(mapping.width, dtype=np.float64), len(rows))
    j = np.repeat(np.arange(rows.start, rows.stop, dtype=np.float64), mapping.width)
    with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
        den = h6 * i + h7 * j + h8
        u = (h0 * i + h1 * j + h2) / den
        v = (h3 * i + h4 * j + h5) / den
        du_di = (h0 - u * h6) / den
        du_dj = (h1 - u * h7) / den
        dv_di = (h3 - v * h6) / den
        dv_dj = (h4 - v * h7) / den
        sx = np.sqrt(du_di * du_di + du_dj * du_dj).astype(np.float32)
        sy = np.sqrt(dv_di * dv_di + dv_dj * dv_dj).astype(np.float32)
    return u, v, _clamp_scale(sx), _clamp_scale(sy)


def _difference(
    values: NDArray[np.float32], inside: NDArray[np.bool_], axis: int, default: float
) -> NDArray[np.float32]:
    """Forward difference where the next pixel is mapped, else backward, else ``default``."""
    forward = np.zeros_like(values)
    backward = np.zeros_like(values)
    has_forward = np.zeros(values.shape, dtype=bool)
    has_backward = np.zeros(values.shape, dtype=bool)
    if axis == 1:
        forward[:, :-1] = values[:, 1:] - values[:, :-1]
        has_forward[:, :-1] = inside[:, 1:]
        backward[:, 1:] = values[:, 1:] - values[:, :-1]
        has_backward[:, 1:] = inside[:, :-1]
    else:
        forward[:-1] = values[1:] - values[:-1]
        has_forward[:-1] = inside[1:]
        backward[1:] = values[1:] - values[:-1]
        has_backward[1:] = inside[:-1]
    fallback = np.where(has_backward, backward, np.float32(default))
    return np.where(has_forward, forward, fallback).astype(np.float32, copy=False)


def grid_points(
    mapping: GridMap,
) -> tuple[
    NDArray[np.float64],
    NDArray[np.float64],
    NDArray[np.float32],
    NDArray[np.float32],
    NDArray[np.bool_],
]:
    """Positions, footprints and validity of the window, flattened."""
    mx = np.asarray(mapping.map_x, dtype=np.float32)
    my = np.asarray(mapping.map_y, dtype=np.float32)
    inside = np.asarray(mapping.inside, dtype=bool)
    with np.errstate(invalid="ignore", over="ignore"):
        du_di = _difference(mx, inside, 1, 1.0)
        dv_di = _difference(my, inside, 1, 0.0)
        du_dj = _difference(mx, inside, 0, 0.0)
        dv_dj = _difference(my, inside, 0, 1.0)
        sx = np.sqrt(du_di * du_di + du_dj * du_dj)
        sy = np.sqrt(dv_di * dv_di + dv_dj * dv_dj)
    x, y, w, h = mapping.window
    region = np.s_[y : y + h, x : x + w]
    valid = inside[region] & np.isfinite(mx[region]) & np.isfinite(my[region])
    return (
        mx[region].astype(np.float64).ravel(),
        my[region].astype(np.float64).ravel(),
        _clamp_scale(sx[region]).ravel(),
        _clamp_scale(sy[region]).ravel(),
        valid.ravel(),
    )


def _axis_weights(
    position: NDArray[np.float64],
    scale: NDArray[np.float32],
    radius: float,
    table: NDArray[np.float32],
) -> tuple[NDArray[np.int64], list[NDArray[np.float32]], NDArray[np.float32]]:
    """First tap, the weight of each tap offset, and their float32 sum, per point."""
    spread = np.float64(radius) * scale.astype(np.float64)
    first = np.ceil(position - spread).astype(np.int64)
    last = np.floor(position + spread).astype(np.int64)
    count = last - first + 1
    weights: list[NDArray[np.float32]] = []
    total = np.zeros(position.shape, dtype=np.float32)
    size = len(table)
    # Table entries per source pixel of distance.
    reach = np.float32(RES) / scale
    for offset in range(int(count.max(initial=0))):
        distance = np.abs((first + offset - position).astype(np.float32))
        index = np.floor(distance * reach + np.float32(0.5)).astype(np.int64)
        used = (offset < count) & (index < size)
        weight = np.where(used, table[np.minimum(index, size - 1)], np.float32(0.0))
        weights.append(weight.astype(np.float32, copy=False))
        total = total + weights[-1]
    return first, weights, total


def _taps(
    source: ResampleSource, x: NDArray[np.int64], y: NDArray[np.int64]
) -> tuple[NDArray[np.float32], NDArray[np.float32]]:
    """Selected premultiplied color and selection of each tap; zero outside the source."""
    height, width = source.mask.shape
    present = np.ones(x.shape, dtype=bool)
    if source.periodic_x:
        x = np.mod(x, width)
    else:
        present &= (x >= 0) & (x < width)
    if source.periodic_y:
        y = np.mod(y, height)
    else:
        present &= (y >= 0) & (y < height)
    x = np.clip(x, 0, width - 1)
    y = np.clip(y, 0, height - 1)
    raw = source.mask[y, x]
    if source.binary:
        selected = (raw > 127).astype(np.float32)
    else:
        selected = raw.astype(np.float32) / np.float32(255.0)
    selected = np.where(present, selected, np.float32(0.0))
    color = source.image[y, x].astype(np.float32) * selected[:, None]
    return color, selected


def sample_points(
    source: ResampleSource,
    kernel: ResampleKernel,
    u: NDArray[np.float64],
    v: NDArray[np.float64],
    sx: NDArray[np.float32],
    sy: NDArray[np.float32],
    valid: NDArray[np.bool_],
) -> tuple[NDArray[np.uint8], NDArray[np.uint8]]:
    """Resample flattened destination points into ``(N x 4, N)`` color and selection."""
    count = u.shape[0]
    color_out = np.zeros((count, 4), dtype=np.uint8)
    mask_out = np.zeros(count, dtype=np.uint8)
    valid = valid & np.isfinite(u) & np.isfinite(v)
    valid &= (np.abs(u) < 2.0**30) & (np.abs(v) < 2.0**30)
    points = np.flatnonzero(valid)
    if points.size == 0:
        return color_out, mask_out
    table, radius = kernel_table(kernel), kernel_radius(kernel)
    for start in range(0, points.size, _CHUNK):
        chosen = points[start : start + _CHUNK]
        x0, wx, total_x = _axis_weights(u[chosen], sx[chosen], radius, table)
        y0, wy, total_y = _axis_weights(v[chosen], sy[chosen], radius, table)
        color = np.zeros((chosen.size, 4), dtype=np.float32)
        selected = np.zeros(chosen.size, dtype=np.float32)
        for row, weight_y in enumerate(wy):
            row_color = np.zeros((chosen.size, 4), dtype=np.float32)
            row_selected = np.zeros(chosen.size, dtype=np.float32)
            for column, weight_x in enumerate(wx):
                tap_color, tap_selected = _taps(source, x0 + column, y0 + row)
                row_color = row_color + weight_x[:, None] * tap_color
                row_selected = row_selected + weight_x * tap_selected
            color = color + weight_y[:, None] * row_color
            selected = selected + weight_y * row_selected
        color_out[chosen], mask_out[chosen] = _resolve(
            color, selected, total_x * total_y, binary=source.binary
        )
    return color_out, mask_out


def _resolve(
    color: NDArray[np.float32],
    selected: NDArray[np.float32],
    norm: NDArray[np.float32],
    *,
    binary: bool,
) -> tuple[NDArray[np.uint8], NDArray[np.uint8]]:
    with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
        coverage = selected / norm
        if binary:
            keep = (norm > 0) & (coverage >= np.float32(0.5))
            mask = np.where(keep, 255, 0).astype(np.uint8)
        else:
            level = np.floor(coverage * np.float32(255.0) + np.float32(0.5))
            level = np.where(level >= 0, level, 0)
            level = np.where(level <= 255, level, 255)
            keep = (norm > 0) & (coverage > np.float32(MIN_COVERAGE)) & (level > 0)
            mask = np.where(keep, level, 0).astype(np.uint8)
        resolved = np.floor(color / selected[:, None] + np.float32(0.5))
    alpha = np.where(resolved[:, 3] >= 0, resolved[:, 3], 0)
    alpha = np.where(alpha <= 255, alpha, 255)
    channels = np.where(resolved[:, :3] >= 0, resolved[:, :3], 0)
    channels = np.where(channels <= alpha[:, None], channels, alpha[:, None])
    out = np.concatenate((channels, alpha[:, None]), axis=1)
    out = np.where(keep[:, None], out, 0).astype(np.uint8)
    return out, mask


def resample_homography(
    source: ResampleSource, kernel: ResampleKernel, mapping: Homography
) -> tuple[NDArray[np.uint8], NDArray[np.uint8]]:
    width, height = mapping.width, mapping.height
    image = np.zeros((height, width, 4), dtype=np.uint8)
    mask = np.zeros((height, width), dtype=np.uint8)
    rows_per_chunk = max(1, _CHUNK // max(1, width))
    for top in range(0, height, rows_per_chunk):
        rows = range(top, min(height, top + rows_per_chunk))
        u, v, sx, sy = homography_points(mapping, rows)
        valid = np.ones(u.shape, dtype=bool)
        color, selected = sample_points(source, kernel, u, v, sx, sy, valid)
        image[rows.start : rows.stop] = color.reshape(len(rows), width, 4)
        mask[rows.start : rows.stop] = selected.reshape(len(rows), width)
    return image, mask


def resample_grid(
    source: ResampleSource, kernel: ResampleKernel, mapping: GridMap
) -> tuple[NDArray[np.uint8], NDArray[np.uint8]]:
    _, _, width, height = mapping.window
    u, v, sx, sy, valid = grid_points(mapping)
    color, selected = sample_points(source, kernel, u, v, sx, sy, valid)
    return color.reshape(height, width, 4), selected.reshape(height, width)
