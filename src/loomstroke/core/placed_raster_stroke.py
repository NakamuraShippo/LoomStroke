"""Draw existing brush primitives into bounded patches of placed raster images."""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import QRect
from PySide6.QtGui import QColor, QImage, QPainter

from loomstroke.engine.stroke import merge_erase_coverage

from .canvas_command_commit_guard import CanvasCommandCommitGuard
from .channels.channel_pixel_policy import ChannelPixelPolicy
from .commands import StampBrushCommand
from .eraser_tip import TipDabs, is_tip_erase
from .placed_raster_stamp import stamp_placed_patch
from .raster_edit_geometry import RasterEditGeometry, edit_coverage
from .raster_region_command import mix_coverage, preserve_pixel_policy
from .raster_stroke_command import RasterStrokeCommand, current_placed_stroke
from .stroke_coverage import StrokeCoverage, flow_brush, stroke_opacity, stroke_state


def apply_placed_stroke(  # noqa: PLR0911 - reject invalid/empty edits before committing pixels
    canvas: Any, layer: Any, command: Any, bounds: QRect, *, erase: bool = False
) -> QRect | None:
    try:
        geometry = RasterEditGeometry.capture(layer)
    except ValueError:
        return None
    local = geometry.source_rect(bounds)
    if local.isEmpty():
        return None
    selection, _ = canvas._selection_clip_state()
    coverage = edit_coverage(canvas, layer, geometry, local, selection)
    if not coverage.any():
        return None
    before = layer.image.copy(local)
    after = _composite_patch(canvas, layer, command, geometry, local, before, coverage, erase=erase)
    if before == after:
        return None
    current = current_placed_stroke(canvas, layer, erase=erase)
    if current is not None:
        return (
            geometry.document_rect(local) if current.update(canvas, layer, local, after) else None
        )
    patch = RasterStrokeCommand(layer, erase=erase)
    patch.tiles = patch.prepare(layer, local, after)
    patch.local_dirty = local
    guard = CanvasCommandCommitGuard(canvas)
    try:
        if not patch.apply(canvas, refresh=False):
            return None
        canvas._record_history_command("Erase Stroke" if erase else "Paint Stroke", patch)
    except Exception:
        if patch._executed:
            guard.rollback(patch)
        raise
    return geometry.document_rect(local)


def _composite_patch(
    canvas, layer, command, geometry, local, before, clip, *, erase, stroke=None, tips=None
):
    opacity = (
        command.brush.opacity
        if erase or isinstance(command, StampBrushCommand)
        else stroke_opacity(command.brush)
    )
    key = ("placed", layer.id, geometry, erase, opacity)
    if stroke is None:
        stroke = stroke_state(canvas, key, lambda: StrokeCoverage(retain=canvas._in_transaction))
    coverage, original = stroke.read(local, ChannelPixelPolicy.pixels(before))
    if isinstance(command, StampBrushCommand):
        stamp_placed_patch(command, geometry, local, coverage, original, clip, tips)
    elif erase and is_tip_erase(command.brush):
        dabs = TipDabs(command.points, command.brush)
        stamp_placed_patch(dabs, geometry, local, coverage, original, clip, None)
    elif erase:
        segment = QImage(local.size(), QImage.Format.Format_ARGB32_Premultiplied)
        segment.fill(0)
        mask = _draw_patch(canvas, command, geometry, local, segment, erase=True, coverage=True)
        merge_erase_coverage(coverage, ChannelPixelPolicy.pixels(mask))
    else:
        painted = _draw_patch(
            canvas,
            command,
            geometry,
            local,
            ChannelPixelPolicy.image(coverage),
            erase=False,
            coverage=True,
        )
        coverage = ChannelPixelPolicy.pixels(painted)
    # Clip the complete stroke against the original pixels, including soft
    # selections and panel masks, so segment boundaries cannot darken them.
    base = ChannelPixelPolicy.image(original)
    after = ChannelPixelPolicy.image(stroke.finish(local, coverage, original, opacity, erase=erase))
    return preserve_pixel_policy(canvas, layer, base, mix_coverage(base, after, clip), erase=erase)


def _draw_patch(canvas, command, geometry, local, before, *, erase, coverage=False):
    after = before.copy().convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
    painter = QPainter(after)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setTransform(geometry.painter_transform(local))
    try:
        if erase:
            # Direct callers retain the existing destination-out primitive.
            # A stroke instead collects opaque geometry on a transparent patch.
            if not coverage:
                painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_DestinationOut)
            color = QColor(255, 255, 255, 255 if coverage else round(255 * command.brush.opacity))
            canvas._draw_erase_stroke(painter, command.points, command.brush.size, color=color)
        else:
            canvas._draw_paint_stroke(
                painter,
                command.points,
                flow_brush(command.brush) if coverage else command.brush,
                canvas._paint_color_from_brush(command.brush),
            )
    finally:
        painter.end()
    return after
