"""Evaluate Photoshop's stored Smart Object warp and quilt meshes."""

from __future__ import annotations

from dataclasses import dataclass
from itertools import pairwise
from typing import Any

import cv2
import numpy as np
from numpy.polynomial.polynomial import polyder, polyval2d
from numpy.typing import NDArray

_UNSUPPORTED = "Unsupported Photoshop Smart Object warp."
_MAX_PATCHES = 36
_LINEAR = np.array(((1, 0), (-1, 1)), dtype=np.float64)
_CUBIC = np.array(((1, 0, 0, 0), (-3, 3, 0, 0), (3, -6, 3, 0), (-1, 3, -3, 1)), dtype=np.float64)
_BASIS = {2: _LINEAR, 4: _CUBIC}


@dataclass(frozen=True, slots=True)
class _WarpPatch:
    points: NDArray[np.float64]
    du: NDArray[np.float64]
    dv: NDArray[np.float64]
    target_min: NDArray[np.float64]
    target_max: NDArray[np.float64]
    source_min: tuple[float, float]
    source_max: tuple[float, float]


@dataclass(frozen=True, slots=True)
class SmartObjectWarp:
    """Bézier patches in the warped control mesh's enclosing rectangle."""

    patches: tuple[_WarpPatch, ...]


def parse_smart_object_warp(warp: Any, quilt: Any, size: tuple[int, int]) -> SmartObjectWarp | None:
    if quilt is not None:
        warp = quilt
    if warp is None:
        return None
    style = warp[b"warpStyle"].enum
    envelope = warp.get(b"customEnvelopeWarp")
    if quilt is None and style == b"warpNone" and envelope is None:
        _check_parameters(warp)
        return None
    if style != b"warpCustom" or envelope is None:
        raise ValueError(_UNSUPPORTED)
    _check_parameters(warp, size)
    order_x, order_y = warp[b"uOrder"].value, warp[b"vOrder"].value
    if any(type(order) is not int or order not in _BASIS for order in (order_x, order_y)):
        raise ValueError(_UNSUPPORTED)
    if quilt is None:
        columns, rows = order_x, order_y
        x_knots = y_knots = (0.0, 1.0)
    else:
        if (order_x, order_y) != (4, 4):
            raise ValueError(_UNSUPPORTED)
        columns, rows = _quilt_dimensions(warp)
        x_knots = _quilt_knots(envelope, b"quiltSliceX", columns, size[0])
        y_knots = _quilt_knots(envelope, b"quiltSliceY", rows, size[1])
    normalized = _normalized_mesh(envelope, columns, rows)
    patches = []
    for row, (top, bottom) in enumerate(pairwise(y_knots)):
        for column, (left, right) in enumerate(pairwise(x_knots)):
            patch = normalized[row * 3 : row * 3 + order_y, column * 3 : column * 3 + order_x]
            patches.append(_make_patch(patch, (left, top), (right, bottom)))
    if len({_orientation(patch) for patch in patches}) != 1:
        raise ValueError(_UNSUPPORTED)
    return SmartObjectWarp(tuple(patches))


def _check_parameters(warp: Any, size: tuple[int, int] | None = None) -> None:
    if any(
        getattr(warp.get(key), "value", 0) != 0
        for key in (b"warpValue", b"warpPerspective", b"warpPerspectiveOther")
    ):
        raise ValueError(_UNSUPPORTED)
    if size is not None:
        bounds = warp[b"bounds"]
        actual = [bounds[key].value for key in (b"Left", b"Top ", b"Rght", b"Btom")]
        if not np.allclose(actual, (0, 0, *size), rtol=0, atol=1e-6):
            raise ValueError(_UNSUPPORTED)


def _quilt_dimensions(warp: Any) -> tuple[int, int]:
    columns, rows = warp[b"deformNumCols"].value, warp[b"deformNumRows"].value
    if any(type(count) is not int or count < 4 or (count - 1) % 3 for count in (columns, rows)):
        raise ValueError(_UNSUPPORTED)
    if ((columns - 1) // 3) * ((rows - 1) // 3) > _MAX_PATCHES:
        raise ValueError(_UNSUPPORTED)
    return columns, rows


def _normalized_mesh(envelope: Any, columns: int, rows: int) -> NDArray[np.float64]:
    mesh = envelope[b"meshPoints"]
    x_values, y_values = mesh[b"Hrzn"], mesh[b"Vrtc"]
    if len(x_values) != rows * columns or len(y_values) != rows * columns:
        raise ValueError(_UNSUPPORTED)
    points = np.column_stack((tuple(x_values), tuple(y_values))).reshape(rows, columns, 2)
    if not np.isfinite(points).all():
        raise ValueError(_UNSUPPORTED)
    extent = np.ptp(points, axis=(0, 1))
    if np.any(extent < 1e-6) or np.any(np.abs(points) > 1e7):
        raise ValueError(_UNSUPPORTED)
    return (points - points.min(axis=(0, 1))) / extent


def _quilt_knots(envelope: Any, key: bytes, count: int, length: int) -> tuple[float, ...]:
    raw = envelope[key][key]
    if len(raw) != (count - 1) // 3 + 1 or length <= 0:
        raise ValueError(_UNSUPPORTED)
    knots = np.array(raw, dtype=np.float64)
    if not np.isfinite(knots).all() or abs(knots[0]) > 1 or abs(knots[-1] - length) > 1:
        raise ValueError(_UNSUPPORTED)
    # Photoshop can pad the two outside knots by a fraction of a source pixel.
    knots[0], knots[-1] = 0, length
    if np.any(np.diff(knots) <= 0):
        raise ValueError(_UNSUPPORTED)
    return tuple(knots / length)


def _make_patch(
    points: NDArray[np.float64],
    source_min: tuple[float, float],
    source_max: tuple[float, float],
) -> _WarpPatch:
    rows, columns = points.shape[:2]
    coeffs = np.einsum("ui,vj,jic->uvc", _BASIS[columns], _BASIS[rows], points)
    return _WarpPatch(
        coeffs,
        polyder(coeffs, axis=0),
        polyder(coeffs, axis=1),
        points.min(axis=(0, 1)),
        points.max(axis=(0, 1)),
        source_min,
        source_max,
    )


def _orientation(warp: _WarpPatch) -> int:
    samples = np.linspace(0, 1, 33)
    u, v = np.meshgrid(samples, samples)
    dx = polyval2d(u, v, warp.du)
    dy = polyval2d(u, v, warp.dv)
    determinant = dx[0] * dy[1] - dx[1] * dy[0]
    if np.all(determinant > 1e-5):
        return 1
    if np.all(determinant < -1e-5):
        return -1
    raise ValueError(_UNSUPPORTED)


def _invert_mesh(
    warp: _WarpPatch, x: NDArray[np.float64], y: NDArray[np.float64]
) -> tuple[NDArray[np.float64], NDArray[np.float64], NDArray[np.bool_]]:
    left, top = warp.target_min
    right, bottom = warp.target_max
    u = ((x - left) / (right - left)).clip(0, 1)
    v = ((y - top) / (bottom - top)).clip(0, 1)
    for _ in range(12):
        sx, sy = polyval2d(u, v, warp.points)
        dx, dy = sx - x, sy - y
        if np.max(np.maximum(np.abs(dx), np.abs(dy))) < 1e-6:
            break
        ux, uy = polyval2d(u, v, warp.du)
        vx, vy = polyval2d(u, v, warp.dv)
        determinant = ux * vy - uy * vx
        invertible = np.abs(determinant) > 1e-10
        step_u = np.divide(dx * vy - dy * vx, determinant, out=np.zeros_like(u), where=invertible)
        step_v = np.divide(dy * ux - dx * uy, determinant, out=np.zeros_like(v), where=invertible)
        u = np.clip(u - step_u.clip(-0.25, 0.25), -0.5, 1.5)
        v = np.clip(v - step_v.clip(-0.25, 0.25), -0.5, 1.5)
    sx, sy = polyval2d(u, v, warp.points)
    converged = (np.abs(sx - x) < 1e-5) & (np.abs(sy - y) < 1e-5)
    return u, v, converged


def _sample_coordinates(
    warp: SmartObjectWarp,
    target_x: NDArray[np.float64],
    target_y: NDArray[np.float64],
    within: NDArray[np.bool_],
    source_width: int,
    source_height: int,
) -> tuple[NDArray[np.float32], NDArray[np.float32]]:
    map_x = np.full(target_x.shape, -100, dtype=np.float32)
    map_y = np.full(target_y.shape, -100, dtype=np.float32)
    if len(warp.patches) == 1:
        u, v, solved = _invert_mesh(
            warp.patches[0], np.where(within, target_x, 0), np.where(within, target_y, 0)
        )
        covered = within & solved
        map_x[covered] = u[covered] * source_width - 0.5
        map_y[covered] = v[covered] * source_height - 0.5
        return map_x, map_y
    mapped = np.zeros(target_x.shape, dtype=np.bool_)
    for patch in warp.patches:
        left, top = patch.target_min - 1e-5
        right, bottom = patch.target_max + 1e-5
        inside_x = (target_x >= left) & (target_x <= right)
        inside_y = (target_y >= top) & (target_y <= bottom)
        candidates = np.flatnonzero(within & inside_x & inside_y)
        if not candidates.size:
            continue
        u, v, solved = _invert_mesh(patch, target_x.flat[candidates], target_y.flat[candidates])
        solved &= (u >= -1e-5) & (u <= 1 + 1e-5) & (v >= -1e-5) & (v <= 1 + 1e-5)
        indices = candidates[solved]
        left, top = patch.source_min
        right, bottom = patch.source_max
        sx = (left + u[solved].clip(0, 1) * (right - left)) * source_width - 0.5
        sy = (top + v[solved].clip(0, 1) * (bottom - top)) * source_height - 0.5
        x_diff = np.abs(map_x.flat[indices] - sx)
        y_diff = np.abs(map_y.flat[indices] - sy)
        # At a shared edge the two inverse maps must refer to the same source.
        if np.any(mapped.flat[indices] & ((x_diff > 0.5) | (y_diff > 0.5))):
            raise ValueError(_UNSUPPORTED)
        map_x.flat[indices] = sx
        map_y.flat[indices] = sy
        mapped.flat[indices] = True
    return map_x, map_y


def warp_preview(
    source: NDArray[np.float32],
    warp: SmartObjectWarp,
    inverse: NDArray[np.float64],
    size: tuple[int, int],
) -> NDArray[np.float32]:
    """Invert the mesh in bounded row stripes and remap premultiplied pixels."""
    width, height = size
    result = np.zeros((height, width, 4), dtype=np.float32)
    source_height, source_width = source.shape[:2]
    x = np.arange(width, dtype=np.float64)[None, :] + 0.5
    stripe = max(1, 32_768 // width)
    for top in range(0, height, stripe):
        bottom = min(top + stripe, height)
        y = np.arange(top, bottom, dtype=np.float64)[:, None] + 0.5
        denom = inverse[2, 0] * x + inverse[2, 1] * y + inverse[2, 2]
        within = np.abs(denom) > 1e-10
        safe = np.where(within, denom, 1.0)
        target_x = (inverse[0, 0] * x + inverse[0, 1] * y + inverse[0, 2]) / safe
        target_y = (inverse[1, 0] * x + inverse[1, 1] * y + inverse[1, 2]) / safe
        within &= (np.abs(target_x) < 2) & (np.abs(target_y) < 2)
        map_x, map_y = _sample_coordinates(
            warp, target_x, target_y, within, source_width, source_height
        )
        result[top:bottom] = cv2.remap(
            source, map_x, map_y, cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT
        )
    return result
