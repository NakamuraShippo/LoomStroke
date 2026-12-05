"""Surface-conforming depth-map projection (Depth Wrap) for RGB raster selections."""

from __future__ import annotations

import math
from dataclasses import dataclass, field

import cv2
import numpy as np
from numpy.typing import NDArray

from .depth_surface import DepthSurfaceField

Bounds = tuple[int, int, int, int]
_Map = NDArray[np.float32]
_Mask = NDArray[np.bool_]
_MAX_BACKING_PIXELS = 100_000_000
_MIN_SCALE = 0.05
_MAX_SCALE = 16.0
_MAX_STRENGTH = 500
_MAX_PERSPECTIVE = 100
_CLIFF_DELTA = 0.15
_SURFACE_CLIFF = 0.045
_FRONT_OCCLUDE_TOL = 0.055
_BACK_DROP_TOL = 0.10
_MAX_CLIFF_STEP = 4.0
_MAX_LOCAL_GRID = 4096


@dataclass(frozen=True)
class DepthWrap:
    """Wrap a selected image onto a 3D surface defined by a depth map."""

    source_bounds: Bounds
    field: DepthSurfaceField = field(compare=False, repr=False)
    center: tuple[float, float] = (0.0, 0.0)
    scale_x: float = 1.0
    scale_y: float = 1.0
    rotation_deg: float = 0.0
    strength: int = 100
    perspective: int = 60
    clip_zero: bool = True
    tile: bool = False

    def __post_init__(self) -> None:
        cx, cy = float(self.center[0]), float(self.center[1])
        sx = min(max(_MIN_SCALE, float(self.scale_x)), _MAX_SCALE)
        sy = min(max(_MIN_SCALE, float(self.scale_y)), _MAX_SCALE)
        rot = float(self.rotation_deg) % 360.0
        if rot > 180.0:
            rot -= 360.0
        strength = min(max(0, int(self.strength)), _MAX_STRENGTH)
        perspective = min(max(0, int(self.perspective)), _MAX_PERSPECTIVE)
        object.__setattr__(self, "center", (cx, cy))
        object.__setattr__(self, "scale_x", sx)
        object.__setattr__(self, "scale_y", sy)
        object.__setattr__(self, "rotation_deg", rot)
        object.__setattr__(self, "strength", strength)
        object.__setattr__(self, "perspective", perspective)
        object.__setattr__(self, "clip_zero", bool(self.clip_zero))
        object.__setattr__(self, "tile", bool(self.tile))

    @classmethod
    def initial(
        cls,
        source_bounds: Bounds,
        surface: DepthSurfaceField,
        *,
        translation: tuple[float, float] = (0.0, 0.0),
        strength: int = 100,
        perspective: int = 60,
        clip_zero: bool = True,
        tile: bool = False,
    ) -> DepthWrap:
        x, y, width, height = source_bounds
        tx, ty = translation
        return cls(
            source_bounds=source_bounds,
            field=surface,
            center=(x + width * 0.5 + tx, y + height * 0.5 + ty),
            strength=strength,
            perspective=perspective,
            clip_zero=clip_zero,
            tile=tile,
        )

    @property
    def identity(self) -> bool:
        x, y, width, height = self.source_bounds
        same_center = math.isclose(self.center[0], x + width * 0.5, abs_tol=1e-6) and math.isclose(
            self.center[1], y + height * 0.5, abs_tol=1e-6
        )
        return (
            same_center
            and math.isclose(self.scale_x, 1.0, abs_tol=1e-6)
            and math.isclose(self.scale_y, 1.0, abs_tol=1e-6)
            and math.isclose(self.rotation_deg, 0.0, abs_tol=1e-6)
            and self.strength == 0
            and self.perspective == 0
            and not self.clip_zero
            and not self.tile
        )

    @property
    def valid(self) -> bool:
        _, _, width, height = self.source_bounds
        return (
            min(width, height) > 0
            and min(self.field.width, self.field.height) > 0
            and all(
                math.isfinite(v)
                for v in (*self.center, self.scale_x, self.scale_y, self.rotation_deg)
            )
        )

    def frame_corners(self) -> tuple[tuple[float, float], ...]:
        """Return the four corners of the placement guide frame in document coordinates."""
        _, _, width, height = self.source_bounds
        hw = width * self.scale_x * 0.5
        hh = height * self.scale_y * 0.5
        rad = math.radians(self.rotation_deg)
        cos_a, sin_a = math.cos(rad), math.sin(rad)
        cx, cy = self.center
        return tuple(
            (cx + lx * cos_a - ly * sin_a, cy + lx * sin_a + ly * cos_a)
            for lx, ly in ((-hw, -hh), (hw, -hh), (hw, hh), (-hw, hh))
        )

    @property
    def bounds(self) -> Bounds:
        if not self.valid:
            return (0, 0, 0, 0)
        fx, fy, fw, fh = self.field.bounds
        if self.tile:
            return (fx, fy, fw, fh)
        _, _, width, height = self.source_bounds
        # Foreground perspective can enlarge the decal up to ~3x relative to reference height.
        expand = 3.05 if self.perspective > 0 else 1.05
        hw = width * self.scale_x * 0.5 * expand
        hh = height * self.scale_y * 0.5 * expand
        rad = math.radians(self.rotation_deg)
        cos_a, sin_a = abs(math.cos(rad)), abs(math.sin(rad))
        rx = hw * cos_a + hh * sin_a + 2.0
        ry = hw * sin_a + hh * cos_a + 2.0
        cx, cy = self.center
        left = max(fx, math.floor(cx - rx))
        top = max(fy, math.floor(cy - ry))
        right = min(fx + fw, math.ceil(cx + rx))
        bottom = min(fy + fh, math.ceil(cy + ry))
        if right <= left or bottom <= top:
            return (0, 0, 0, 0)
        return (left, top, right - left, bottom - top)


@dataclass(frozen=True, eq=False)
class PreparedDepthWrap:
    bounds: Bounds
    _map_x: _Map
    _map_y: _Map
    _present: _Mask
    periodic_axis: str | None = None

    @property
    def valid(self) -> bool:
        return min(self.bounds[2:]) > 0

    def inverse_map(self, bounds: Bounds) -> tuple[_Map, _Map, _Mask]:
        x, y, width, height = bounds
        left, top, full_width, full_height = self.bounds
        x0, y0 = x - left, y - top
        if 0 <= x0 <= full_width - width and 0 <= y0 <= full_height - height:
            tile = np.s_[y0 : y0 + height, x0 : x0 + width]
            return self._map_x[tile], self._map_y[tile], self._present[tile]
        mx = np.full((height, width), -2.0, dtype=np.float32)
        my = mx.copy()
        present = np.zeros((height, width), dtype=bool)
        x1, y1 = max(0, x0), max(0, y0)
        x2, y2 = min(full_width, x0 + width), min(full_height, y0 + height)
        if x1 < x2 and y1 < y2:
            tile = np.s_[y1:y2, x1:x2]
            out = np.s_[y1 - y0 : y2 - y0, x1 - x0 : x2 - x0]
            mx[out], my[out], present[out] = (
                self._map_x[tile],
                self._map_y[tile],
                self._present[tile],
            )
        return mx, my, present


def _empty_prepared() -> PreparedDepthWrap:
    empty = np.empty((0, 0), np.float32)
    absent = np.empty((0, 0), bool)
    return PreparedDepthWrap((0, 0, 0, 0), empty, empty, absent)


def _integrate_surface_uv(
    heights: _Map,
    nonzero: _Mask,
    *,
    anchor_x: float,
    anchor_y: float,
    field: DepthSurfaceField,
    strength: float,
    perspective: float,
) -> tuple[_Map, _Map]:
    """Integrate 3D surface arc length outward from the anchor along u and v."""
    h, w = heights.shape
    step_scale = field.perspective_step_map(heights, perspective)

    if strength > 0.0 and w >= 2:
        dhx = heights[:, 1:] - heights[:, :-1]
        both = nonzero[:, 1:] & nonzero[:, :-1]
        dzx = np.where(both, dhx * np.float32(strength), np.float32(0.0))
        cliff = both & (np.abs(dhx) > np.float32(_CLIFF_DELTA))
        if cliff.any():
            dzx = np.where(cliff, np.clip(dzx, -_MAX_CLIFF_STEP, _MAX_CLIFF_STEP), dzx)
        arc_x = np.sqrt(np.float32(1.0) + dzx * dzx, dtype=np.float32)
        mid_scale_x = np.float32(0.5) * (step_scale[:, 1:] + step_scale[:, :-1])
        edge_x = mid_scale_x * arc_x
        u = np.zeros((h, w), dtype=np.float32)
        u[:, 1:] = np.cumsum(edge_x, axis=1, dtype=np.float32)
        u -= _sample_row_anchor(u, anchor_x)
    else:
        xs = np.arange(w, dtype=np.float32)
        if perspective > 0.0 and w >= 2:
            mid_scale_x = np.float32(0.5) * (step_scale[:, 1:] + step_scale[:, :-1])
            u = np.zeros((h, w), dtype=np.float32)
            u[:, 1:] = np.cumsum(mid_scale_x, axis=1, dtype=np.float32)
            u -= _sample_row_anchor(u, anchor_x)
        else:
            u = np.broadcast_to((xs - np.float32(anchor_x))[None, :], (h, w)).copy()

    if strength > 0.0 and h >= 2:
        dhy = heights[1:, :] - heights[:-1, :]
        both = nonzero[1:, :] & nonzero[:-1, :]
        dzy = np.where(both, dhy * np.float32(strength), np.float32(0.0))
        cliff = both & (np.abs(dhy) > np.float32(_CLIFF_DELTA))
        if cliff.any():
            dzy = np.where(cliff, np.clip(dzy, -_MAX_CLIFF_STEP, _MAX_CLIFF_STEP), dzy)
        arc_y = np.sqrt(np.float32(1.0) + dzy * dzy, dtype=np.float32)
        mid_scale_y = np.float32(0.5) * (step_scale[1:, :] + step_scale[:-1, :])
        edge_y = mid_scale_y * arc_y
        v = np.zeros((h, w), dtype=np.float32)
        v[1:, :] = np.cumsum(edge_y, axis=0, dtype=np.float32)
        v -= _sample_col_anchor(v, anchor_y)
    else:
        ys = np.arange(h, dtype=np.float32)
        if perspective > 0.0 and h >= 2:
            mid_scale_y = np.float32(0.5) * (step_scale[1:, :] + step_scale[:-1, :])
            v = np.zeros((h, w), dtype=np.float32)
            v[1:, :] = np.cumsum(mid_scale_y, axis=0, dtype=np.float32)
            v -= _sample_col_anchor(v, anchor_y)
        else:
            v = np.broadcast_to((ys - np.float32(anchor_y))[:, None], (h, w)).copy()

    return u, v


def _sample_row_anchor(grid: _Map, anchor_x: float) -> _Map:
    w = grid.shape[1]
    if w == 1:
        return grid[:, :1]
    clamped = max(0.0, min(float(w - 1), anchor_x))
    i0 = math.floor(clamped)
    i1 = min(w - 1, i0 + 1)
    frac = np.float32(clamped - i0)
    value = grid[:, i0] * (np.float32(1.0) - frac) + grid[:, i1] * frac
    if anchor_x < 0.0:
        value = value + np.float32(anchor_x)
    elif anchor_x > w - 1:
        value = value + np.float32(anchor_x - (w - 1))
    return value[:, None]


def _sample_col_anchor(grid: _Map, anchor_y: float) -> _Map:
    h = grid.shape[0]
    if h == 1:
        return grid[:1, :]
    clamped = max(0.0, min(float(h - 1), anchor_y))
    i0 = math.floor(clamped)
    i1 = min(h - 1, i0 + 1)
    frac = np.float32(clamped - i0)
    value = grid[i0, :] * (np.float32(1.0) - frac) + grid[i1, :] * frac
    if anchor_y < 0.0:
        value = value + np.float32(anchor_y)
    elif anchor_y > h - 1:
        value = value + np.float32(anchor_y - (h - 1))
    return value[None, :]


def _compute_uv_in_region(
    shape: DepthWrap,
    region: Bounds,
) -> tuple[_Map, _Map, _Mask]:
    rx, ry, rw, rh = region
    fx, fy, _, _ = shape.field.bounds
    cx, cy = shape.center
    # Pixel centers are at (x + 0.5, y + 0.5) in document coordinates.
    local_slice = np.s_[ry - fy : ry - fy + rh, rx - fx : rx - fx + rw]
    heights_region = shape.field.heights[local_slice]
    nonzero_region = shape.field.nonzero[local_slice]

    rad = math.radians(shape.rotation_deg)
    cos_a, sin_a = math.cos(rad), math.sin(rad)
    strength = shape.field.effective_height(shape.strength)
    if strength > 0.0 and nonzero_region.any():
        valid_h = heights_region[nonzero_region]
        local_span = float(np.percentile(valid_h, 95) - np.percentile(valid_h, 5))
        if 0.008 < local_span < 0.25:
            strength *= min(3.0, 0.25 / max(local_span, 0.05))
    perspective = float(shape.perspective) / 100.0

    # Pure flat shortcut (exact affine inverse map).
    if strength == 0.0 and perspective == 0.0:
        xs = (np.arange(rw, dtype=np.float32) + np.float32(rx + 0.5 - cx))[None, :]
        ys = (np.arange(rh, dtype=np.float32) + np.float32(ry + 0.5 - cy))[:, None]
        u = xs * np.float32(cos_a) + ys * np.float32(sin_a)
        v = -xs * np.float32(sin_a) + ys * np.float32(cos_a)
        return u, v, nonzero_region

    # Axis-aligned fast path (no rotation resampling needed).
    if abs(shape.rotation_deg) < 1e-4:
        u, v = _integrate_surface_uv(
            heights_region,
            nonzero_region,
            anchor_x=cx - (rx + 0.5),
            anchor_y=cy - (ry + 0.5),
            field=shape.field,
            strength=strength,
            perspective=perspective,
        )
        return u, v, nonzero_region

    # Rotated path: sample depth into a local rotated grid aligned with (u, v),
    # integrate surface arc length along those axes, then map back to canvas pixels.
    corners = (
        (rx + 0.5 - cx, ry + 0.5 - cy),
        (rx + rw - 0.5 - cx, ry + 0.5 - cy),
        (rx + rw - 0.5 - cx, ry + rh - 0.5 - cy),
        (rx + 0.5 - cx, ry + rh - 0.5 - cy),
    )
    rot_xs = [dx * cos_a + dy * sin_a for dx, dy in corners]
    rot_ys = [-dx * sin_a + dy * cos_a for dx, dy in corners]
    min_qx, max_qx = math.floor(min(rot_xs)) - 1, math.ceil(max(rot_xs)) + 1
    min_qy, max_qy = math.floor(min(rot_ys)) - 1, math.ceil(max(rot_ys)) + 1
    span_x = max(2, max_qx - min_qx + 1)
    span_y = max(2, max_qy - min_qy + 1)
    stride = max(1.0, max(span_x, span_y) / float(_MAX_LOCAL_GRID))
    gw = max(2, math.ceil(span_x / stride))
    gh = max(2, math.ceil(span_y / stride))

    qx = (np.arange(gw, dtype=np.float32) * np.float32(stride) + np.float32(min_qx))[None, :]
    qy = (np.arange(gh, dtype=np.float32) * np.float32(stride) + np.float32(min_qy))[:, None]
    sample_x = (cx + qx * np.float32(cos_a) - qy * np.float32(sin_a) - np.float32(fx + 0.5)).astype(
        np.float32
    )
    sample_y = (cy + qx * np.float32(sin_a) + qy * np.float32(cos_a) - np.float32(fy + 0.5)).astype(
        np.float32
    )
    rot_heights = cv2.remap(
        shape.field.heights,
        sample_x,
        sample_y,
        cv2.INTER_LINEAR,
        borderMode=cv2.BORDER_CONSTANT,
        borderValue=0.0,
    )
    rot_nonzero = (
        cv2.remap(
            shape.field.nonzero.astype(np.uint8),
            sample_x,
            sample_y,
            cv2.INTER_NEAREST,
            borderMode=cv2.BORDER_CONSTANT,
            borderValue=0,
        )
        > 0
    )
    u_grid, v_grid = _integrate_surface_uv(
        rot_heights,
        rot_nonzero,
        anchor_x=-min_qx / stride,
        anchor_y=-min_qy / stride,
        field=shape.field,
        strength=strength / stride,
        perspective=perspective,
    )
    if stride != 1.0:
        u_grid *= np.float32(stride)
        v_grid *= np.float32(stride)

    xs = (np.arange(rw, dtype=np.float32) + np.float32(rx + 0.5 - cx))[None, :]
    ys = (np.arange(rh, dtype=np.float32) + np.float32(ry + 0.5 - cy))[:, None]
    inv_stride = np.float32(1.0 / stride)
    back_x = (
        (xs * np.float32(cos_a) + ys * np.float32(sin_a) - np.float32(min_qx)) * inv_stride
    ).astype(np.float32)
    back_y = (
        (-xs * np.float32(sin_a) + ys * np.float32(cos_a) - np.float32(min_qy)) * inv_stride
    ).astype(np.float32)
    u = cv2.remap(u_grid, back_x, back_y, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
    v = cv2.remap(v_grid, back_x, back_y, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
    return u, v, nonzero_region


def _depth_surface_clip_mask(
    shape: DepthWrap,
    region: Bounds,
    nonzero: _Mask,
) -> _Mask:
    """Keep pixels connected to the anchor surface, occluding behind nearer objects."""
    if not shape.clip_zero:
        return np.ones(nonzero.shape, dtype=bool)
    anchor_h = shape.field.height_at(*shape.center)
    if anchor_h is None:
        return nonzero.copy()
    rx, ry, rw, rh = region
    fx, fy, _, _ = shape.field.bounds
    heights = shape.field.heights[ry - fy : ry - fy + rh, rx - fx : rx - fx + rw]
    ax = min(max(0, round(shape.center[0] - (rx + 0.5))), rw - 1)
    ay = min(max(0, round(shape.center[1] - (ry + 0.5))), rh - 1)

    # Count sharp depth cliffs crossed when walking outward from the anchor.
    cliff_x = np.zeros((rh, rw), dtype=np.int32)
    if rw >= 2:
        cx_edge = (np.abs(heights[:, 1:] - heights[:, :-1]) > np.float32(_SURFACE_CLIFF)).astype(
            np.int32
        )
        cum_x = np.zeros((rh, rw), dtype=np.int32)
        cum_x[:, 1:] = np.cumsum(cx_edge, axis=1)
        cliff_x = np.abs(cum_x - cum_x[:, ax : ax + 1])

    cliff_y = np.zeros((rh, rw), dtype=np.int32)
    if rh >= 2:
        cy_edge = (np.abs(heights[1:, :] - heights[:-1, :]) > np.float32(_SURFACE_CLIFF)).astype(
            np.int32
        )
        cum_y = np.zeros((rh, rw), dtype=np.int32)
        cum_y[1:, :] = np.cumsum(cy_edge, axis=0)
        cliff_y = np.abs(cum_y - cum_y[ay : ay + 1, :])

    # Continuous slopes (e.g. angled walls) cross 0 cliffs along either L-path from the anchor;
    # nearer objects and background drops sit behind a cliff and outside the anchor depth band.
    path_xy = cliff_x[ay : ay + 1, :] + cliff_y
    path_yx = cliff_y[:, ax : ax + 1] + cliff_x
    continuous = (path_xy == 0) | (path_yx == 0)
    within_band = (heights <= np.float32(anchor_h + _FRONT_OCCLUDE_TOL)) & (
        heights >= np.float32(anchor_h - _BACK_DROP_TOL)
    )
    not_occluded_front = heights <= np.float32(anchor_h + _FRONT_OCCLUDE_TOL)
    return nonzero & ((continuous & not_occluded_front) | within_band)


def prepare_depth_wrap(shape: DepthWrap) -> PreparedDepthWrap:
    """Build the inverse map projecting the selection onto the depth surface."""
    region = shape.bounds
    rx, ry, rw, rh = region
    if (
        min(rw, rh) <= 0
        or min(rx, ry) < -(2**31)
        or max(rx + rw, ry + rh) >= 2**31
        or rw * rh > _MAX_BACKING_PIXELS
    ):
        return _empty_prepared()

    _, _, sw, sh = shape.source_bounds
    u, v, nonzero = _compute_uv_in_region(shape, region)
    mx = u / np.float32(shape.scale_x) + np.float32((sw - 1) * 0.5)
    my = v / np.float32(shape.scale_y) + np.float32((sh - 1) * 0.5)
    surface_mask = _depth_surface_clip_mask(shape, region, nonzero)

    if shape.tile:
        mx = np.mod(mx, np.float32(sw))
        my = np.mod(my, np.float32(sh))
        present = surface_mask
    else:
        present = (
            (mx >= np.float32(-0.5))
            & (mx <= np.float32(sw - 0.5))
            & (my >= np.float32(-0.5))
            & (my <= np.float32(sh - 0.5))
            & surface_mask
        )

    rows = np.flatnonzero(np.any(present, axis=1))
    if not rows.size:
        return _empty_prepared()
    cols = np.flatnonzero(np.any(present, axis=0))
    y0, y1 = int(rows[0]), int(rows[-1]) + 1
    x0, x1 = int(cols[0]), int(cols[-1]) + 1
    tight_bounds = (rx + x0, ry + y0, x1 - x0, y1 - y0)
    sub = np.s_[y0:y1, x0:x1]
    return PreparedDepthWrap(
        tight_bounds,
        np.ascontiguousarray(mx[sub], dtype=np.float32),
        np.ascontiguousarray(my[sub], dtype=np.float32),
        np.ascontiguousarray(present[sub], dtype=bool),
        periodic_axis="xy" if shape.tile else None,
    )
