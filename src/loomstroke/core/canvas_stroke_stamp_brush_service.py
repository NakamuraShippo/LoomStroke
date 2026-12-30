"""Stamp brush application helpers for ``SimpleCanvasService``."""

from __future__ import annotations

from typing import Any

import numpy as np
from numpy.typing import NDArray
from PySide6.QtCore import QRect
from PySide6.QtGui import QImage

from loomstroke.core.abr_native_blend import try_blend_abr_dab
from loomstroke.core.brush_dab_compositor import BrushDabCompositor
from loomstroke.core.commands import (
    StampBrushCommand,
    _load_tip_mask,
    _qimage_to_numpy_view,
    _tone_color_for_pressure,
    _tone_params_from_brush,
)
from loomstroke.core.dab_mask_transform import DabMaskTransform
from loomstroke.core.dab_variation import DabVariation
from loomstroke.core.depth_surface import (
    DepthSurfaceField,
    resolve_linked_depth_field,
    resolve_stroke_depth_ref,
)
from loomstroke.core.depth_surface_paint import (
    clip_dab_alpha_to_depth,
    expand_bounds_for_depth_brush,
    warp_stamp_mask_for_depth,
)
from loomstroke.core.paper_texture_mask import PaperTextureMask
from loomstroke.core.pen_taper_model import point_width_scale
from loomstroke.core.pressure_stroke_point import point_opacity_scale, point_tone_pressure
from loomstroke.core.stroke_coverage import rgb_coverage
from loomstroke.engine.stroke import blend_stroke_dab


class CanvasStrokeStampBrushService:
    """Apply stamp brush strokes and per-point stamp pixels."""

    def __init__(self, owner: Any) -> None:
        self._owner = owner

    def apply_stamp_brush(  # noqa: PLR0911, PLR0912, PLR0915 - linear stamp commit flow
        self, cmd: StampBrushCommand
    ) -> QRect | None:
        """Apply stamp brush command to its target layer. Returns dirty rect or None."""
        owner = self._owner
        layer = owner._stamp_target_layer(cmd)
        if layer is None:
            return None

        points = owner._stamp_points(cmd)
        if not points:
            return None
        opacity = max(0.0, min(1.0, float(cmd.brush.opacity)))
        flow = max(0.0, min(1.0, float(cmd.brush.flow)))
        if opacity <= 0.0 or flow <= 0.0:
            return None

        target = owner._stroke_target()
        bounds = target.stamp_bounds(points, cmd.brush)
        depth_field, bounds = self._resolve_depth_stamp_bounds(layer, bounds, cmd.brush)
        if bounds is None:
            return None

        from .command_types import LayerTransform  # noqa: PLC0415
        from .placed_raster_stroke import apply_placed_stroke  # noqa: PLC0415

        if layer.transform != LayerTransform.identity() and not owner._mask_edit_flag:
            return apply_placed_stroke(owner, layer, cmd, bounds)
        depth_ref = self._resolve_depth_ref(depth_field, cmd, points)
        if depth_field is not None and depth_ref is None:
            return QRect(bounds)
        # Apply the selection once, to the accumulated mark within the final bounds.
        selection_alpha, selection_origin = target.selection_alpha_for_rect(bounds)
        owner._ensure_layer_image_bounds(layer, bounds)
        offset_x, offset_y = owner._layer_offset(layer)
        local_bounds = QRect(bounds)
        local_bounds.translate(-offset_x, -offset_y)

        deferred = owner._txn_try_defer_paint(layer, bounds, offset_x, offset_y)

        if not deferred:
            assert layer.image is not None
            before_patch = layer.image.copy(local_bounds)

        saved_alpha = owner._save_alpha(layer, local_bounds)
        from .comic_panels.stroke_upload import (  # noqa: PLC0415
            begin_blank_upload,
            finish_blank_upload,
        )

        initial_blank = begin_blank_upload(layer)
        channels = owner.channels() if hasattr(owner, "channels") else None
        channel_before = channels.capture(layer, local_bounds) if channels else None

        assert layer.image is not None
        if layer.image.format() != QImage.Format.Format_ARGB32_Premultiplied:
            layer.image = layer.image.convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
        view = _qimage_to_numpy_view(layer.image)
        if view is None:
            return None

        base_color, tone_range, tone_gamma, white_level = _tone_params_from_brush(
            cmd.brush,
            white_level=255.0,
        )
        x, y, w, h = local_bounds.getRect()
        patch = view[y : y + h, x : x + w]
        stroke = rgb_coverage(owner, layer, "stamp", opacity)
        coverage, original = stroke.read(bounds, patch)

        if selection_alpha is not None:
            sx = bounds.x() - selection_origin[0]
            sy = bounds.y() - selection_origin[1]
            selection_alpha = selection_alpha[sy : sy + h, sx : sx + w]
        alpha_cache: dict[int, NDArray[Any]] = {}
        tone_params = (base_color, tone_range, tone_gamma, white_level)
        for point in points:
            self.apply_stamp_point(
                view=coverage,
                bounds=bounds,
                point=point,
                brush=cmd.brush,
                tip_path=cmd.tip_path,
                tone_params=tone_params,
                alpha_scale=flow,
                alpha_cache=alpha_cache,
                selection_alpha=None,
                layer_offset_x=bounds.x(),
                layer_offset_y=bounds.y(),
                hardness_mode=cmd.hardness_mode,
                depth_field=depth_field,
                depth_ref=depth_ref,
                backdrop=original,
                pickup_mask=selection_alpha,
                opacity=opacity,
            )

        patch[:] = stroke.finish(bounds, coverage, original, opacity, mask=selection_alpha)
        owner._restore_alpha(layer, local_bounds, saved_alpha)
        if channels:
            channels.finish(layer, local_bounds, channel_before)
        layer.texture_version += 1
        finish_blank_upload(layer, bounds, initial_blank)

        if not deferred:
            assert layer.image is not None
            after_patch = layer.image.copy(local_bounds)
            metadata: dict[str, Any] = {"command": "stamp_brush"}
            if getattr(owner, "_mask_edit_flag", False):
                metadata["mask_edit"] = True
                owner._normalize_mask_to_grayscale(after_patch)
            owner._record_history_patch(
                "Stamp Brush",
                owner._history_patch_from_images(
                    layer.id,
                    QRect(bounds),
                    before_patch,
                    after_patch,
                    metadata,
                ),
            )
        owner._emit_layer_content_changed(layer, bounds, {"command": "stamp_brush"})
        return QRect(bounds)

    def _resolve_depth_stamp_bounds(
        self, layer: Any, bounds: QRect | None, brush: Any
    ) -> tuple[DepthSurfaceField | None, QRect | None]:
        owner = self._owner
        if bounds is None or owner._mask_edit_flag:
            return None, bounds
        depth_field = resolve_linked_depth_field(owner, layer, (owner._width, owner._height))
        if depth_field is None:
            return None, bounds
        expanded = expand_bounds_for_depth_brush(bounds, brush, (owner._width, owner._height))
        _, selection_bounds = owner._selection_clip_state()
        if selection_bounds is not None:
            expanded = expanded.intersected(selection_bounds)
        return depth_field, (None if expanded.isEmpty() else expanded)

    def _resolve_depth_ref(
        self,
        depth_field: DepthSurfaceField | None,
        cmd: StampBrushCommand,
        points: list[Any],
    ) -> float | None:
        if depth_field is None:
            return None
        coords = [xy for pt in points if (xy := self._owner._point_coordinates(pt)) is not None]
        return resolve_stroke_depth_ref(
            self._owner, getattr(cmd, "merge_key", None), depth_field, coords
        )

    def _prepare_depth_dab(
        self,
        alpha_base: NDArray[Any],
        coords: tuple[float, float],
        depth_field: DepthSurfaceField | None,
    ) -> NDArray[Any] | None:
        if depth_field is None:
            return alpha_base
        sample = depth_field.sample_brush(coords[0], coords[1])
        if sample is None:
            return None
        return warp_stamp_mask_for_depth(alpha_base, sample)

    def apply_stamp_point(  # noqa: PLR0912, PLR0915
        self,
        *,
        view: NDArray[Any],
        bounds: QRect,
        point: Any,
        brush: Any,
        tip_path: str,
        tone_params: tuple[NDArray[Any], float, float, float],
        alpha_scale: float,
        alpha_cache: dict[int, NDArray[Any]],
        selection_alpha: NDArray[Any] | None,
        layer_offset_x: int = 0,
        layer_offset_y: int = 0,
        hardness_mode: str | None = None,
        selection_alpha_origin: tuple[int, int] = (0, 0),
        depth_field: DepthSurfaceField | None = None,
        depth_ref: float | None = None,
        backdrop: NDArray[Any] | None = None,
        pickup_mask: NDArray[Any] | None = None,
        opacity: float = 1.0,
    ) -> None:
        coords = self._owner._point_coordinates(point)
        if coords is None:
            return

        taper = point_width_scale(point)
        if taper <= 0.0:
            return
        stamp_size = DabVariation.size(brush, point)
        alpha_base = alpha_cache.get(stamp_size)
        if alpha_base is None:
            mask = _load_tip_mask(
                tip_path,
                stamp_size,
                float(getattr(brush, "hardness", 1.0)),
                (
                    hardness_mode
                    if hardness_mode is not None
                    else getattr(brush, "hardness_mode", "radial")
                ),
            )
            if mask.size == 0:
                return
            alpha_base = scaled_tip(mask, brush, stamp_size, alpha_scale)
            alpha_cache[stamp_size] = alpha_base

        alpha_base = DabMaskTransform.rotate(alpha_base, getattr(point, "tip_angle", 0.0))
        warped = self._prepare_depth_dab(alpha_base, coords, depth_field)
        if warped is None:
            return
        alpha_base = warped
        origin_x = round(coords[0] - alpha_base.shape[1] / 2.0)
        origin_y = round(coords[1] - alpha_base.shape[0] / 2.0)
        x0 = max(origin_x, bounds.left())
        y0 = max(origin_y, bounds.top())
        x1 = min(origin_x + alpha_base.shape[1], bounds.right() + 1)
        y1 = min(origin_y + alpha_base.shape[0], bounds.bottom() + 1)
        if x0 >= x1 or y0 >= y1:
            return

        mx0 = x0 - origin_x
        my0 = y0 - origin_y
        mx1 = mx0 + (x1 - x0)
        my1 = my0 + (y1 - y0)

        mask_patch = alpha_base[my0:my1, mx0:mx1]
        alpha = mask_patch * point_opacity_scale(point)
        if depth_field is not None:
            alpha = clip_dab_alpha_to_depth(
                alpha, depth_field, x0, y0, x1, y1, ref_height=depth_ref
            )
        if selection_alpha is not None:
            ox, oy = selection_alpha_origin
            sel_patch = selection_alpha[y0 - oy : y1 - oy, x0 - ox : x1 - ox]
            alpha = alpha * sel_patch
        if alpha.max() <= 0.0:
            return
        if getattr(brush, "texture_strength", 0.0):
            alpha = alpha * PaperTextureMask.sample(
                x0,
                y0,
                x1 - x0,
                y1 - y0,
                scale=brush.texture_scale,
                strength=brush.texture_strength,
                seed=brush.variation_seed,
            )

        base_color, tone_range, tone_gamma, white_level = tone_params
        tone_color = _tone_color_for_pressure(
            base_color,
            tone_range,
            tone_gamma,
            white_level,
            point_tone_pressure(point),
        )
        tone_bgr = tone_color[[2, 1, 0]]
        dab_color = getattr(point, "dab_color", None)
        if dab_color is not None:
            tone_bgr = _tone_color_for_pressure(
                np.array(dab_color, dtype=np.float32),
                tone_range,
                tone_gamma,
                white_level,
                point_tone_pressure(point),
            )[[2, 1, 0]]
        lx0 = x0 - layer_offset_x
        ly0 = y0 - layer_offset_y
        lx1 = x1 - layer_offset_x
        ly1 = y1 - layer_offset_y
        self._accumulate_dab(
            view[ly0:ly1, lx0:lx1],
            alpha,
            tone_bgr,
            brush,
            pickup_mask=None if pickup_mask is None else pickup_mask[ly0:ly1, lx0:lx1],
            backdrop=None if backdrop is None else backdrop[ly0:ly1, lx0:lx1],
            opacity=opacity,
        )

    @staticmethod
    def _accumulate_dab(
        region_view, alpha, tone_bgr, brush, *, backdrop=None, opacity=1.0, pickup_mask=None
    ):
        mixing = getattr(brush, "color_mixing", 0.0)
        blend_stroke_dab(
            region_view,
            alpha,
            np.asarray(tone_bgr, dtype=np.float32),
            backdrop=backdrop if mixing else None,
            opacity=opacity,
            mixing=mixing,
            mask=pickup_mask if mixing else None,
        )

    @staticmethod
    def _composite_dab(region_view, alpha, tone_bgr, brush) -> None:
        """Compatibility primitive for the optional, additive ABR kernel."""
        if hasattr(brush, "color_mixing"):
            BrushDabCompositor.apply(region_view, alpha, tone_bgr, brush.color_mixing)
            return
        if try_blend_abr_dab(region_view, alpha, tone_bgr):
            return
        region = region_view[:, :, :3].astype(np.float32, copy=False)
        alpha3 = alpha[..., None]
        blended = region * (1.0 - alpha3) + tone_bgr * alpha3
        region_view[:, :, :3] = np.clip(blended, 0.0, 255.0)
        alpha_channel = region_view[:, :, 3].astype(np.float32, copy=False)
        alpha_channel = np.minimum(255.0, alpha_channel + alpha * 255.0)
        region_view[:, :, 3] = alpha_channel


def scaled_tip(mask, brush, stamp_size, alpha_scale):
    """Apply the same tip shape and flow to live and frozen brush tips."""
    if getattr(brush, "round_tip", False):
        yy, xx = np.mgrid[0:stamp_size, 0:stamp_size]
        radius = stamp_size / 2
        mask = mask * (((xx + 0.5 - radius) ** 2 + (yy + 0.5 - radius) ** 2) <= radius**2)
    return mask * alpha_scale
