"""Render into detached region images with the existing raster brush primitives."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, TypeAlias, cast

from PySide6.QtCore import QRect
from PySide6.QtGui import QImage, QPainter

from ..canvas_stroke_layer_paint_service import CanvasStrokeLayerPaintService
from ..canvas_stroke_stamp_brush_service import CanvasStrokeStampBrushService, scaled_tip
from ..canvas_stroke_target_service import selection_alpha_in_rect
from ..channels.channel_pixel_policy import ChannelPixelPolicy
from ..command_types import LayerTransform
from ..commands import StampBrushCommand, _qimage_to_numpy_view, _tone_params_from_brush
from ..native_cmyk.stroke_image import NativeStrokeImage
from ..native_cmyk.stroke_replay import render_native_stroke
from ..native_cmyk.tool_space import is_placed, stroke_region
from ..placed_raster_stroke import _composite_patch
from ..raster_edit_geometry import RasterEditGeometry, edit_coverage
from ..stroke_coverage import StrokeCoverage, flow_brush, stroke_opacity

StrokeImage: TypeAlias = QImage | NativeStrokeImage


def paste(target: StrokeImage, image: StrokeImage, x: int, y: int) -> None:
    if isinstance(target, NativeStrokeImage):
        target.paste(cast(NativeStrokeImage, image), x, y)
        return
    painter = QPainter(target)
    try:
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
        painter.drawImage(x, y, cast(QImage, image))
    finally:
        painter.end()


def crop(layer: Any, rect: QRect, *, mask: bool = False) -> StrokeImage:
    if not mask and getattr(layer, "native_cmyk", None) is not None:
        return NativeStrokeImage.crop(layer, rect)
    source = layer.layer_mask if mask else layer.image
    return cast(QImage, source.copy(rect.translated(-layer.offset_x, -layer.offset_y)))


def placed_rgb(layer: Any) -> bool:
    return (
        getattr(layer, "native_cmyk", None) is None
        and getattr(layer, "transform", None) not in (None, LayerTransform.identity())
        and not (layer.mask_edit_mode and layer.layer_mask is not None)
    )


def command_bounds(canvas: Any, cmd: Any) -> QRect | None:
    if isinstance(cmd, StampBrushCommand):
        bounds = canvas._compute_stamp_bounds(cmd.points, cmd.brush)
    else:
        bounds = canvas._compute_stroke_bounds(cmd.points, cmd.brush)
    layer = canvas._get_active_layer()
    if bounds is not None and placed_rgb(layer):
        clipped = canvas._apply_selection_clip(bounds)
        if clipped is None:
            return None
        local = RasterEditGeometry.capture(layer).source_rect(clipped)
        return None if local.isEmpty() else local.translated(layer.offset_x, layer.offset_y)
    if (
        bounds is not None
        and getattr(layer, "native_cmyk", None) is not None
        and not (layer.mask_edit_mode and layer.layer_mask is not None)
    ):
        if is_placed(layer):
            if isinstance(cmd, StampBrushCommand):
                bounds = canvas._compute_stamp_bounds(canvas._stamp_points(cmd), cmd.brush)
                if bounds is None:
                    return None
            local = stroke_region(layer, bounds)
            return None if local.isEmpty() else local
        bounds = bounds.intersected(
            QRect(layer.offset_x, layer.offset_y, layer.image.width(), layer.image.height())
        )
    return bounds


def stroke_pixel_bytes(layer: Any, *, mask: bool = False) -> int:
    native = getattr(layer, "native_cmyk", None)
    return 5 * native.inks.dtype.itemsize if native is not None and not mask else 4


def submit_live_stroke(canvas: Any, cmd: Any) -> bool:
    layer = canvas._get_active_layer()
    if (
        getattr(layer, "native_cmyk", None) is not None
        and not (layer.mask_edit_mode and layer.layer_mask is not None)
        and not canvas.channels().is_alpha(layer)
    ):
        return bool(canvas.native_cmyk().paint(cmd))
    submit = (
        canvas._submit_stamp_brush if isinstance(cmd, StampBrushCommand) else canvas._submit_paint
    )
    return bool(submit(cmd))


def render(
    canvas: Any,
    image: StrokeImage,
    region: QRect,
    commands: list[Any],
    tips: dict,
    *,
    alpha_lock: bool,
    mask: bool,
) -> StrokeImage:
    """No layer, history, or event mutations until every command has succeeded."""
    if isinstance(image, NativeStrokeImage):
        return render_native_stroke(canvas, image, region, commands, tips, alpha_lock=alpha_lock)
    active = canvas._get_active_layer()
    if not mask and placed_rgb(active):
        return _render_placed(canvas, active, image, region, commands, tips)
    layer = SimpleNamespace(image=image, alpha_lock=alpha_lock)
    # Taper can replay while the live transaction is still open. Never borrow
    # its coverage; the replay starts on a detached, pre-stroke patch.
    stroke = StrokeCoverage()
    paint = CanvasStrokeLayerPaintService(canvas)
    stamp = CanvasStrokeStampBrushService(canvas)
    selection, selection_bounds = canvas._selection_clip_state()
    selection_alpha, selection_origin = _region_selection_alpha(
        selection, selection_bounds, region, commands
    )
    for cmd in commands:
        bounds = command_bounds(canvas, cmd)
        if bounds is None:
            continue
        if selection_bounds is not None:
            bounds = bounds.intersected(selection_bounds)
        bounds = bounds.intersected(region)
        if bounds.isEmpty():
            continue
        local = bounds.translated(-region.x(), -region.y())
        saved = canvas._save_alpha(layer, local)
        view = _qimage_to_numpy_view(layer.image)
        if view is None:
            raise ValueError("Invalid Recontour image")
        patch = view[local.top() : local.bottom() + 1, local.left() : local.right() + 1]
        coverage, original = stroke.read(bounds, patch)
        clip = None
        if isinstance(cmd, StampBrushCommand):
            opacity = min(1.0, max(0.0, cmd.brush.opacity))
            if selection_alpha is not None:
                x = bounds.x() - selection_origin[0]
                y = bounds.y() - selection_origin[1]
                clip = selection_alpha[y : y + bounds.height(), x : x + bounds.width()]
            _replay_stamps(stamp, cmd, tips, bounds, coverage, original, opacity, clip)
        else:
            opacity = stroke_opacity(cmd.brush)
            target = SimpleNamespace(image=ChannelPixelPolicy.image(coverage))
            paint.paint_into_layer(
                layer=target,
                points=cmd.points,
                brush=flow_brush(cmd.brush),
                color=canvas._paint_color_from_brush(cmd.brush),
                offset_x=bounds.x(),
                offset_y=bounds.y(),
            )
            coverage = ChannelPixelPolicy.pixels(target.image)
            if selection is not None and selection_bounds is not None:
                clip = selection.copy(bounds)
        patch[:] = stroke.finish(bounds, coverage, original, opacity, mask=clip)
        canvas._restore_alpha(layer, local, saved)
        if mask:
            canvas._normalize_mask_to_grayscale(layer.image)
    return cast(QImage, layer.image)


def _render_placed(canvas, layer, image, region, commands, tips):
    geometry = RasterEditGeometry.capture(layer)
    selection, _ = canvas._selection_clip_state()
    stroke = StrokeCoverage()
    for cmd in commands:
        bounds = command_bounds(canvas, cmd)
        if bounds is None or not bounds.intersects(region):
            continue
        bounds = bounds.intersected(region)
        local = bounds.translated(-layer.offset_x, -layer.offset_y)
        patch = bounds.translated(-region.topLeft())
        clip = edit_coverage(canvas, layer, geometry, local, selection)
        after = _composite_patch(
            canvas,
            layer,
            cmd,
            geometry,
            local,
            image.copy(patch),
            clip,
            erase=False,
            stroke=stroke,
            tips=tips,
        )
        paste(image, after, patch.x(), patch.y())
    return image


def _replay_stamps(stamp, cmd, tips, bounds, coverage, original, opacity, clip) -> None:
    flow = min(1.0, max(0.0, cmd.brush.flow))
    alpha_cache = {
        size: scaled_tip(tip, cmd.brush, size, flow)
        for (path, hardness, size), tip in tips.items()
        if path == cmd.tip_path and hardness == cmd.brush.hardness
    }
    tone_params = _tone_params_from_brush(cmd.brush, white_level=255.0)
    for point in cmd.points:
        stamp.apply_stamp_point(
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
            backdrop=original,
            pickup_mask=clip,
            opacity=opacity,
        )


def _region_selection_alpha(
    selection: QImage | None,
    selection_bounds: QRect | None,
    region: QRect,
    commands: list[Any],
) -> tuple[Any, tuple[int, int]]:
    """Convert only the part of the selection that stamps in ``region`` can read.

    Every stamp is clipped to ``region`` and the selection bounds, so the rest of
    the mask is never read. Pen strokes clip with the mask image itself.
    """
    if selection is None or not any(isinstance(cmd, StampBrushCommand) for cmd in commands):
        return None, (0, 0)
    area = region if selection_bounds is None else region.intersected(selection_bounds)
    return selection_alpha_in_rect(selection, area)
