"""Vanishing-point-style direct painting onto layers linked to a depth surface."""

from __future__ import annotations

import math
from itertools import pairwise
from typing import Any, cast

import cv2
import numpy as np
from numpy.typing import NDArray
from PySide6.QtCore import QPointF, QRect, Qt
from PySide6.QtGui import QColor, QImage, QPainter

from loomstroke.core.commands import _qimage_to_numpy_view
from loomstroke.core.depth_surface import DepthBrushSample, DepthSurfaceField

_DEFAULT_PAINT_STRENGTH = 100.0
_DEFAULT_PAINT_PERSPECTIVE = 0.6
_MAX_DEPTH_BRUSH_SCALE = 3.0


def expand_bounds_for_depth_brush(
    bounds: QRect,
    brush: Any,
    canvas_size: tuple[int, int] | None = None,
) -> QRect:
    """Ensure stroke bounds cover perspective-enlarged foreground brush dabs."""
    size = max(1.0, float(getattr(brush, "size", 2.0)))
    pad = math.ceil(size * (_MAX_DEPTH_BRUSH_SCALE - 1.0) * 0.5) + 2
    expanded = bounds.adjusted(-pad, -pad, pad, pad)
    if canvas_size is not None and canvas_size[0] > 0 and canvas_size[1] > 0:
        expanded = expanded.intersected(QRect(0, 0, int(canvas_size[0]), int(canvas_size[1])))
    return expanded


def _iter_interpolated_samples(
    points: list[Any], base_size: float
) -> list[tuple[float, float, float, float, float]]:
    """Interpolate stroke points densely so elliptical surface dabs form smooth strokes."""
    out: list[tuple[float, float, float, float, float]] = []
    step = max(1.0, min(base_size * 0.2, 4.0))

    def unpack(pt: Any) -> tuple[float, float, float, float, float]:
        x = float(getattr(pt, "x", 0.0))
        y = float(getattr(pt, "y", 0.0))
        pressure = max(0.0, min(1.0, float(getattr(pt, "pressure", 1.0))))
        opacity_scale = max(0.0, min(1.0, float(getattr(pt, "opacity_scale", 1.0))))
        tone_pressure = max(0.0, min(1.0, float(getattr(pt, "tone_pressure", pressure))))
        return x, y, pressure, opacity_scale, tone_pressure

    unpacked = [unpack(pt) for pt in points]
    if not unpacked:
        return out
    out.append(unpacked[0])
    for prev, curr in pairwise(unpacked):
        dist = math.hypot(curr[0] - prev[0], curr[1] - prev[1])
        steps = max(1, math.ceil(dist / step))
        for idx in range(1, steps + 1):
            t = idx / steps
            out.append(
                (
                    prev[0] + (curr[0] - prev[0]) * t,
                    prev[1] + (curr[1] - prev[1]) * t,
                    prev[2] + (curr[2] - prev[2]) * t,
                    prev[3] + (curr[3] - prev[3]) * t,
                    prev[4] + (curr[4] - prev[4]) * t,
                )
            )
    return out


def _mask_qimage_to_depth_surface(
    image: QImage,
    field: DepthSurfaceField,
    bounds: QRect,
    ref_height: float | None,
) -> None:
    """Apply soft adaptive depth-band occlusion and silhouette clipping to a stroke buffer."""
    view = _qimage_to_numpy_view(image)
    if view is None:
        return
    h, w = view.shape[:2]
    if ref_height is not None:
        band = field.depth_band_mask(ref_height, (bounds.x(), bounds.y(), w, h))
        if float(band.max()) <= 0.0:
            view[...] = 0
            return
        if float(band.min()) < 1.0:
            scaled = view.astype(np.float32) * band[..., None]
            view[...] = np.clip(np.rint(scaled), 0, 255).astype(np.uint8)
        return
    fx, fy, fw, fh = field.bounds
    mask = np.zeros((h, w), dtype=bool)
    x0 = max(bounds.x(), fx)
    y0 = max(bounds.y(), fy)
    x1 = min(bounds.x() + w, fx + fw)
    y1 = min(bounds.y() + h, fy + fh)
    if x0 < x1 and y0 < y1:
        mask[y0 - bounds.y() : y1 - bounds.y(), x0 - bounds.x() : x1 - bounds.x()] = field.nonzero[
            y0 - fy : y1 - fy, x0 - fx : x1 - fx
        ]
    view[~mask] = 0


def paint_depth_surface_stroke(
    *,
    owner: Any,
    layer: Any,
    field: DepthSurfaceField,
    points: list[Any],
    brush: Any,
    color: QColor,
    bounds: QRect,
    local_bounds: QRect,
    selection_mask: QImage | None = None,
    ref_height: float | None = None,
    strength: float = _DEFAULT_PAINT_STRENGTH,
    perspective: float = _DEFAULT_PAINT_PERSPECTIVE,
) -> None:
    """Paint a stroke whose brush scale, foreshortening, and Z-clip follow the depth surface."""
    if bounds.width() <= 0 or bounds.height() <= 0:
        return
    _, base_size, base_alpha, base_rgb, tone_range, tone_gamma = (
        owner._prepare_paint_stroke_profile(brush, color)
    )
    samples = _iter_interpolated_samples(points, base_size)
    if not samples:
        return

    temp = QImage(bounds.size(), QImage.Format.Format_ARGB32_Premultiplied)
    temp.fill(Qt.GlobalColor.transparent)
    temp_painter = QPainter(temp)
    temp_painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    temp_painter.setPen(Qt.PenStyle.NoPen)
    drew_any = False
    try:
        for x, y, pressure, opacity_scale, tone_pressure in samples:
            surface = field.sample_brush(x, y, strength=strength, perspective=perspective)
            if surface is None:
                continue
            alpha = max(0, min(255, round(base_alpha * opacity_scale)))
            if alpha <= 0:
                continue
            tone = owner._paint_tone_color(
                base_rgb=base_rgb,
                pressure=tone_pressure,
                tone_range=tone_range,
                tone_gamma=tone_gamma,
            )
            tone.setAlpha(alpha)
            radius = max(0.5, base_size * max(0.05, pressure) * surface.scale * 0.5)
            minor = max(0.5, radius * surface.foreshorten)
            temp_painter.save()
            temp_painter.translate(x - bounds.x(), y - bounds.y())
            if abs(surface.angle_deg) > 1e-3:
                temp_painter.rotate(surface.angle_deg)
            temp_painter.setBrush(tone)
            temp_painter.drawEllipse(QPointF(0.0, 0.0), minor, radius)
            temp_painter.restore()
            drew_any = True
    finally:
        temp_painter.end()

    if not drew_any:
        return

    _mask_qimage_to_depth_surface(temp, field, bounds, ref_height)
    if selection_mask is not None:
        mask_patch = selection_mask.copy(bounds)
        owner._apply_selection_mask_to_image(temp, mask_patch)

    painter = QPainter(cast("QImage", layer.image))
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.drawImage(local_bounds.topLeft(), temp)
    painter.end()


def warp_stamp_mask_for_depth(
    mask: NDArray[np.float32],
    sample: DepthBrushSample,
) -> NDArray[np.float32]:
    """Scale and foreshorten a stamp brush tip mask to match the local 3D surface."""
    h, w = mask.shape[:2]
    if h == 0 or w == 0:
        return mask
    scale = float(sample.scale)
    foreshorten = float(sample.foreshorten)
    if abs(scale - 1.0) < 1e-3 and abs(foreshorten - 1.0) < 1e-3:
        return mask
    rad = math.radians(sample.angle_deg)
    cos_a, sin_a = math.cos(rad), math.sin(rad)
    # Forward linear map: R(angle) * diag(foreshorten * scale, scale) * R(-angle).
    sx = foreshorten * scale
    sy = scale
    a = sx * cos_a * cos_a + sy * sin_a * sin_a
    b = (sx - sy) * cos_a * sin_a
    c = b
    d = sx * sin_a * sin_a + sy * cos_a * cos_a
    max_dim = max(1, math.ceil(max(w, h) * scale) + 2)
    out_w = max_dim
    out_h = max_dim
    in_cx, in_cy = (w - 1) * 0.5, (h - 1) * 0.5
    out_cx, out_cy = (out_w - 1) * 0.5, (out_h - 1) * 0.5
    tx = out_cx - (a * in_cx + b * in_cy)
    ty = out_cy - (c * in_cx + d * in_cy)
    matrix = np.array([[a, b, tx], [c, d, ty]], dtype=np.float32)
    warped = cv2.warpAffine(
        mask.astype(np.float32, copy=False),
        matrix,
        (out_w, out_h),
        flags=cv2.INTER_LINEAR,
        borderMode=cv2.BORDER_CONSTANT,
        borderValue=0.0,
    )
    return np.clip(warped, 0.0, 1.0).astype(np.float32, copy=False)


def clip_dab_alpha_to_depth(
    alpha: NDArray[np.float32],
    field: DepthSurfaceField,
    x0: int,
    y0: int,
    x1: int,
    y1: int,
    *,
    ref_height: float | None = None,
) -> NDArray[np.float32]:
    """Multiply a stamp dab alpha patch by the depth surface band/nonzero mask."""
    if ref_height is not None:
        band = field.depth_band_mask(ref_height, (x0, y0, x1 - x0, y1 - y0))
        return alpha * band
    fx, fy, fw, fh = field.bounds
    mask = np.zeros((y1 - y0, x1 - x0), dtype=np.float32)
    cx0, cy0 = max(x0, fx), max(y0, fy)
    cx1, cy1 = min(x1, fx + fw), min(y1, fy + fh)
    if cx0 < cx1 and cy0 < cy1:
        mask[cy0 - y0 : cy1 - y0, cx0 - x0 : cx1 - x0] = field.nonzero[
            cy0 - fy : cy1 - fy, cx0 - fx : cx1 - fx
        ]
    return alpha * mask
