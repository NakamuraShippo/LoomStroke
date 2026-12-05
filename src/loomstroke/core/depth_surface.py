"""Shared depth-surface field analysis and per-canvas layer link registry."""

from __future__ import annotations

import math
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

import cv2
import numpy as np
from numpy.typing import NDArray
from PySide6.QtCore import QRect
from PySide6.QtGui import QImage

from loomstroke.core.command_layer_access import _resolve_layer_by_id
from loomstroke.core.geometry import Affine2D
from loomstroke.core.raster_edit_geometry import RasterEditGeometry

_FloatMap = NDArray[np.float32]
_BoolMap = NDArray[np.bool_]
_CACHE_LIMIT = 8
_GRADIENT_CLIFF = 0.15
_MIN_BRUSH_SCALE = 0.25
_MAX_BRUSH_SCALE = 3.0
_MIN_FORESHORTEN = 0.22
_PERSPECTIVE_GAMMA = 2.2
_HEIGHT_RATIO = 1.2
_MIN_SURFACE_SCALE = 32.0
_FRONT_DEPTH_TOL = 0.055
_BACK_DEPTH_TOL = 0.085
_DEPTH_MASK_FEATHER = 0.02
_SLOPE_FOLLOW_TOL = 0.045
_STROKE_REF_CACHE_LIMIT = 16


@dataclass(frozen=True, slots=True)
class DepthBrushSample:
    """Local surface scale and foreshortening at one canvas coordinate."""

    height: float
    scale: float
    foreshorten: float
    angle_deg: float


@dataclass(frozen=True, eq=False)
class DepthSurfaceField:
    """Smoothed height field, valid mask, and surface gradients over a canvas."""

    bounds: tuple[int, int, int, int]
    heights: _FloatMap
    nonzero: _BoolMap
    grad_x: _FloatMap
    grad_y: _FloatMap
    ref_height: float
    surface_scale: float

    @property
    def width(self) -> int:
        return self.bounds[2]

    @property
    def height(self) -> int:
        return self.bounds[3]

    def effective_height(self, strength: float) -> float:
        """Convert percentage-like strength into pixel depth proportional to surface size."""
        return self.surface_scale * (max(0.0, float(strength)) / 100.0) * _HEIGHT_RATIO

    def brush_scale_for_height(self, value: float, perspective: float) -> float:
        gamma = _PERSPECTIVE_GAMMA * max(0.0, min(1.0, float(perspective)))
        raw = math.exp(gamma * (float(value) - self.ref_height))
        return max(_MIN_BRUSH_SCALE, min(_MAX_BRUSH_SCALE, raw))

    def perspective_step_map(self, heights: _FloatMap, perspective: float) -> _FloatMap:
        """Inverse of brush scale: deeper surfaces compress pattern coordinates."""
        gamma = np.float32(_PERSPECTIVE_GAMMA * max(0.0, min(1.0, float(perspective))))
        if gamma <= 0.0:
            return np.ones_like(heights, dtype=np.float32)
        scale = np.clip(
            np.exp(gamma * (heights - np.float32(self.ref_height)), dtype=np.float32),
            np.float32(_MIN_BRUSH_SCALE),
            np.float32(_MAX_BRUSH_SCALE),
        )
        return np.reciprocal(scale, dtype=np.float32)

    def height_at(self, x: float, y: float) -> float | None:
        ix = math.floor(x) - self.bounds[0]
        iy = math.floor(y) - self.bounds[1]
        if ix < 0 or iy < 0 or ix >= self.width or iy >= self.height:
            return None
        if not bool(self.nonzero[iy, ix]):
            return None
        return float(self.heights[iy, ix])

    def depth_band_mask(
        self,
        ref_height: float,
        rect: tuple[int, int, int, int],
        *,
        front_tol: float = _FRONT_DEPTH_TOL,
        back_tol: float = _BACK_DEPTH_TOL,
        feather: float = _DEPTH_MASK_FEATHER,
    ) -> _FloatMap:
        """Soft [0, 1] mask that occludes behind nearer surfaces and stops at background cliffs."""
        rx, ry, rw, rh = rect
        out = np.zeros((rh, rw), dtype=np.float32)
        if rw <= 0 or rh <= 0:
            return out
        fx, fy, fw, fh = self.bounds
        x0, y0 = max(rx, fx), max(ry, fy)
        x1, y1 = min(rx + rw, fx + fw), min(ry + rh, fy + fh)
        if x0 >= x1 or y0 >= y1:
            return out
        sub_h = self.heights[y0 - fy : y1 - fy, x0 - fx : x1 - fx]
        sub_nz = self.nonzero[y0 - fy : y1 - fy, x0 - fx : x1 - fx]
        inv_f = np.float32(1.0 / max(1e-4, feather))
        front_hi = np.float32(ref_height + front_tol + feather)
        back_lo = np.float32(ref_height - back_tol - feather)
        front_alpha = np.clip((front_hi - sub_h) * inv_f, np.float32(0.0), np.float32(1.0))
        back_alpha = np.clip((sub_h - back_lo) * inv_f, np.float32(0.0), np.float32(1.0))
        band = np.where(sub_nz, front_alpha * back_alpha, np.float32(0.0))
        out[y0 - ry : y1 - ry, x0 - rx : x1 - rx] = band
        return out

    def sample_brush(
        self,
        x: float,
        y: float,
        *,
        strength: float = 100.0,
        perspective: float = 0.6,
    ) -> DepthBrushSample | None:
        ix = math.floor(x) - self.bounds[0]
        iy = math.floor(y) - self.bounds[1]
        if ix < 0 or iy < 0 or ix >= self.width or iy >= self.height:
            return None
        if not bool(self.nonzero[iy, ix]):
            return None
        h = float(self.heights[iy, ix])
        scale = self.brush_scale_for_height(h, perspective)
        eff_height = self.effective_height(strength)
        gx = float(self.grad_x[iy, ix]) * eff_height
        gy = float(self.grad_y[iy, ix]) * eff_height
        slope_sq = gx * gx + gy * gy
        if slope_sq <= 1e-8:
            return DepthBrushSample(height=h, scale=scale, foreshorten=1.0, angle_deg=0.0)
        foreshorten = max(_MIN_FORESHORTEN, 1.0 / math.sqrt(1.0 + slope_sq))
        angle_deg = math.degrees(math.atan2(gy, gx))
        return DepthBrushSample(
            height=h,
            scale=scale,
            foreshorten=foreshorten,
            angle_deg=angle_deg,
        )


def read_raw_heights(
    image: QImage, offset: tuple[int, int], bounds: tuple[int, int, int, int]
) -> _FloatMap:
    """Read straight Rec.601 luminance times pixel alpha into [0, 1], zero outside."""
    x, y, width, height = bounds
    result = np.zeros((height, width), np.float32)
    local = QRect(x - offset[0], y - offset[1], width, height)
    overlap = local.intersected(image.rect())
    if not overlap.isEmpty():
        cropped = image if overlap == image.rect() else image.copy(overlap)
        rgba = cropped.convertToFormat(QImage.Format.Format_RGBA8888)
        rows = np.frombuffer(rgba.constBits(), dtype=np.uint8).reshape(
            rgba.height(), rgba.bytesPerLine()
        )
        pixels = rows[:, : rgba.width() * 4].reshape(rgba.height(), rgba.width(), 4)
        left, top = overlap.x() - local.x(), overlap.y() - local.y()
        destination = result[top : top + rgba.height(), left : left + rgba.width()]
        for start in range(0, rgba.height(), 128):
            block = pixels[start : start + 128]
            output = destination[start : start + 128]
            np.multiply(block[..., 0], np.float32(299), out=output)
            output += block[..., 1] * np.float32(587)
            output += block[..., 2] * np.float32(114)
            output /= np.float32(255_000)
            output *= block[..., 3] / np.float32(255)
    return result


def _smooth_nonzero_heights(raw: _FloatMap, nonzero: _BoolMap) -> _FloatMap:
    """Remove 8-bit quantization banding while preserving silhouettes and depth cliffs."""
    if not nonzero.any() or min(raw.shape) < 3:
        smoothed = raw.copy()
        smoothed.setflags(write=False)
        return smoothed
    # Bilateral filter keeps sharp depth cliffs (e.g. arm vs torso) intact while
    # smoothing gentle 1/255 staircases on curved surfaces.
    filtered = cv2.bilateralFilter(raw, d=5, sigmaColor=0.06, sigmaSpace=3.0)
    # Prevent background zeros from pulling silhouette borders down via normalized blending.
    mask_f = nonzero.astype(np.float32)
    num = cv2.GaussianBlur(filtered * mask_f, (5, 5), 1.2)
    den = cv2.GaussianBlur(mask_f, (5, 5), 1.2)
    smoothed = np.zeros_like(raw, dtype=np.float32)
    valid = nonzero & (den > 1e-4)
    smoothed[valid] = np.clip(num[valid] / den[valid], 0.0, 1.0)
    # Keep pixels near genuine depth cliffs close to the edge-preserving bilateral output.
    cliff_diff = np.abs(smoothed - filtered) > 0.08
    smoothed[cliff_diff & nonzero] = filtered[cliff_diff & nonzero]
    smoothed[~nonzero] = 0.0
    smoothed.setflags(write=False)
    return smoothed


def _compute_surface_gradients(
    heights: _FloatMap, nonzero: _BoolMap
) -> tuple[_FloatMap, _FloatMap]:
    """Compute surface slopes strictly inside continuous nonzero regions."""
    h, w = heights.shape
    gx = np.zeros((h, w), dtype=np.float32)
    gy = np.zeros((h, w), dtype=np.float32)
    if w >= 2:
        dx = heights[:, 1:] - heights[:, :-1]
        ok = nonzero[:, 1:] & nonzero[:, :-1] & (np.abs(dx) <= _GRADIENT_CLIFF)
        dx_valid = np.where(ok, dx, 0.0).astype(np.float32)
        count_x = np.zeros((h, w), dtype=np.float32)
        gx[:, :-1] += dx_valid
        gx[:, 1:] += dx_valid
        count_x[:, :-1] += ok
        count_x[:, 1:] += ok
        np.divide(gx, count_x, out=gx, where=count_x > 0)
    if h >= 2:
        dy = heights[1:, :] - heights[:-1, :]
        ok = nonzero[1:, :] & nonzero[:-1, :] & (np.abs(dy) <= _GRADIENT_CLIFF)
        dy_valid = np.where(ok, dy, 0.0).astype(np.float32)
        count_y = np.zeros((h, w), dtype=np.float32)
        gy[:-1, :] += dy_valid
        gy[1:, :] += dy_valid
        count_y[:-1, :] += ok
        count_y[1:, :] += ok
        np.divide(gy, count_y, out=gy, where=count_y > 0)
    gx.setflags(write=False)
    gy.setflags(write=False)
    return gx, gy


def build_depth_surface_field(
    raw_heights: _FloatMap, bounds: tuple[int, int, int, int]
) -> DepthSurfaceField:
    raw = np.ascontiguousarray(np.nan_to_num(raw_heights, nan=0.0), dtype=np.float32)
    np.clip(raw, 0.0, 1.0, out=raw)
    nonzero = np.ascontiguousarray(raw > 1e-4, dtype=bool)
    smoothed = _smooth_nonzero_heights(raw, nonzero)
    grad_x, grad_y = _compute_surface_gradients(smoothed, nonzero)
    ref_height = float(np.median(smoothed[nonzero])) if nonzero.any() else 0.5
    if nonzero.any():
        rows = np.flatnonzero(np.any(nonzero, axis=1))
        cols = np.flatnonzero(np.any(nonzero, axis=0))
        span = float(min(int(rows[-1] - rows[0] + 1), int(cols[-1] - cols[0] + 1)))
    else:
        span = float(min(bounds[2], bounds[3]))
    surface_scale = max(_MIN_SURFACE_SCALE, span)
    nonzero.setflags(write=False)
    return DepthSurfaceField(
        bounds=bounds,
        heights=smoothed,
        nonzero=nonzero,
        grad_x=grad_x,
        grad_y=grad_y,
        ref_height=ref_height,
        surface_scale=surface_scale,
    )


def resolve_depth_layer(
    canvas: Any,
    source_id: str | None,
    *,
    target: Any = None,
) -> tuple[Any, tuple[int, int]]:
    if source_id is None:
        raise ValueError("Choose a height layer before using Depth Wrap.")
    layer = _resolve_layer_by_id(canvas, source_id)
    if layer is None:
        raise ValueError("The height layer is not on this page.")
    if target is not None and (layer is target or source_id == getattr(target, "id", None)):
        raise ValueError("Choose a different layer for the height source.")
    image = getattr(layer, "image", None)
    if getattr(layer, "layer_type", None) != "raster" or not isinstance(image, QImage):
        raise ValueError("The height layer must be a raster layer.")
    try:
        mapping = RasterEditGeometry.capture(layer).mapping
        offset = round(mapping.tx), round(mapping.ty)
        if mapping != Affine2D.translation(*offset):
            raise ValueError
    except ValueError:
        raise ValueError(
            "The height layer requires integer-pixel placement with no rotation or scaling."
        ) from None
    return layer, offset


_FIELD_CACHE: OrderedDict[tuple[Any, ...], DepthSurfaceField] = OrderedDict()


def capture_depth_surface_field(
    layer: Any,
    offset: tuple[int, int],
    bounds: tuple[int, int, int, int],
) -> DepthSurfaceField:
    image = layer.image
    key = (id(layer), image.cacheKey(), offset, bounds)
    cached = _FIELD_CACHE.get(key)
    if cached is not None:
        _FIELD_CACHE.move_to_end(key)
        return cached
    raw = read_raw_heights(image, offset, bounds)
    field = build_depth_surface_field(raw, bounds)
    _FIELD_CACHE[key] = field
    while len(_FIELD_CACHE) > _CACHE_LIMIT:
        _FIELD_CACHE.popitem(last=False)
    return field


# ---- Per-canvas in-memory depth source & layer link state ----


def empty_depth_surface_state() -> dict[str, Any]:
    """Allocate fresh page-local links and gesture state for a canvas replacement."""
    return {
        "_depth_surface_links": {},
        "_depth_surface_default_source": None,
        "_depth_stroke_refs": OrderedDict(),
        "_active_depth_merge_key": None,
    }


def _links_dict(canvas: Any) -> dict[str, str]:
    links = getattr(canvas, "_depth_surface_links", None)
    if not isinstance(links, dict):
        links = {}
        canvas._depth_surface_links = links
    return links


def set_default_depth_source(canvas: Any, depth_layer_id: str | None) -> None:
    if canvas is None:
        return
    canvas._depth_surface_default_source = depth_layer_id


def get_default_depth_source(canvas: Any) -> str | None:
    if canvas is None:
        return None
    value = getattr(canvas, "_depth_surface_default_source", None)
    return value if isinstance(value, str) and value else None


def set_layer_depth_link(canvas: Any, target_layer_id: str, depth_layer_id: str) -> None:
    if canvas is None or not target_layer_id or not depth_layer_id:
        return
    if target_layer_id == depth_layer_id:
        return
    _links_dict(canvas)[target_layer_id] = depth_layer_id


def clear_layer_depth_link(canvas: Any, target_layer_id: str) -> None:
    if canvas is None or not target_layer_id:
        return
    links = getattr(canvas, "_depth_surface_links", None)
    if isinstance(links, dict):
        links.pop(target_layer_id, None)


def get_layer_depth_link(canvas: Any, target_layer_id: str | None) -> str | None:
    if canvas is None or not target_layer_id:
        return None
    links = getattr(canvas, "_depth_surface_links", None)
    if not isinstance(links, dict):
        return None
    source_id = links.get(target_layer_id)
    if not isinstance(source_id, str) or not source_id:
        return None
    if _resolve_layer_by_id(canvas, source_id) is None:
        links.pop(target_layer_id, None)
        return None
    return source_id


def resolve_linked_depth_field(
    canvas: Any, target_layer: Any, canvas_size: tuple[int, int]
) -> DepthSurfaceField | None:
    """Fast lookup used on every stroke; returns None immediately if unlinked."""
    links = getattr(canvas, "_depth_surface_links", None) if canvas is not None else None
    target_id = getattr(target_layer, "id", None) if target_layer is not None else None
    source_id = (
        links.get(target_id) if isinstance(links, dict) and isinstance(target_id, str) else None
    )
    width, height = int(canvas_size[0]), int(canvas_size[1])
    if not source_id or width <= 0 or height <= 0:
        return None
    try:
        layer, offset = resolve_depth_layer(canvas, source_id, target=target_layer)
    except ValueError:
        return None
    return capture_depth_surface_field(layer, offset, (0, 0, width, height))


def resolve_stroke_depth_ref(
    canvas: Any,
    stroke_key: Any,
    field: DepthSurfaceField,
    coords: list[tuple[float, float]],
) -> float | None:
    """Lock the reference depth per stroke, following gentle slopes but never crossing cliffs."""
    if not coords:
        return None
    cache = getattr(canvas, "_depth_stroke_refs", None)
    if not isinstance(cache, OrderedDict):
        cache = OrderedDict()
        canvas._depth_stroke_refs = cache

    key = stroke_key if stroke_key is not None else id(coords)
    if stroke_key is not None and key in cache:
        ref = cache[key]
        cache.move_to_end(key)
        if ref is None:
            return None
        # Smoothly follow continuous slopes (e.g. angled walls) without jumping across cliffs.
        for x, y in coords:
            h = field.height_at(x, y)
            if h is not None and abs(h - ref) <= _SLOPE_FOLLOW_TOL:
                ref = h
        cache[key] = ref
        return ref

    first_h = field.height_at(coords[0][0], coords[0][1])
    if stroke_key is not None:
        cache[key] = first_h
        while len(cache) > _STROKE_REF_CACHE_LIMIT:
            cache.popitem(last=False)
    return first_h
