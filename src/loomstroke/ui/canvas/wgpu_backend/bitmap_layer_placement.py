"""Place one layer in the compositor's existing full-frame bitmap fallback."""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import QRect, QRectF
from PySide6.QtGui import QImage, QPainter

from loomstroke.core.mask_coverage import mask_coverage_alpha8
from loomstroke.core.raster_affine_sampling import sample_affine_region

from .transform_processor import WgpuTransformProcessor


def paint_bitmap_layer(
    canvas: QImage,
    source: QImage,
    layer: Any,
    transform_processor: WgpuTransformProcessor,
    *,
    source_sized_mask: bool,
) -> None:
    mask = getattr(layer, "layer_mask", None) if getattr(layer, "mask_enabled", True) else None
    if (
        getattr(layer, "layer_type", "raster") in {"raster", "ai_effect"}
        and transform_processor._explicit_affine(layer) is not None
    ):
        region = transform_processor.compute_draw_region(
            layer,
            canvas_width=canvas.width(),
            canvas_height=canvas.height(),
            texture_width=source.width(),
            texture_height=source.height(),
        )
        if region is None or region.inverse_affine is None:
            return
        if mask is not None and source_sized_mask:
            format_ = QImage.Format.Format_ARGB32_Premultiplied
            source = (
                source.copy() if source.format() == format_ else source.convertToFormat(format_)
            )
            _apply_mask(source, mask)
            mask = None
        rect = QRect(*(int(value) for value in (*region.dest_origin, *region.dest_size)))
        placed = sample_affine_region(source, region.inverse_affine, rect)
        with QPainter(canvas) as painter:
            painter.drawImage(rect.topLeft(), placed)
    else:
        _paint_offset_bitmap(canvas, source, layer)
    if mask is not None:
        _apply_mask(canvas, mask)


def _paint_offset_bitmap(canvas: QImage, source: QImage, layer: Any) -> None:
    offset_x = int(getattr(layer, "offset_x", 0))
    offset_y = int(getattr(layer, "offset_y", 0))
    prescale = max(1, int(getattr(layer, "vector_raster_scale", 1) or 1))
    raster_origin = tuple(getattr(layer, "vector_raster_origin", (0, 0)) or (0, 0))
    with QPainter(canvas) as painter:
        if prescale != 1 or raster_origin != (0, 0):
            # Tight-region vector/text rasters occupy their logical canvas-space size.
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
            painter.drawImage(
                QRectF(
                    float(offset_x + raster_origin[0]),
                    float(offset_y + raster_origin[1]),
                    source.width() / prescale,
                    source.height() / prescale,
                ),
                source,
            )
        else:
            painter.drawImage(offset_x, offset_y, source)


def _apply_mask(image: QImage, mask: QImage) -> None:
    with QPainter(image) as painter:
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_DestinationIn)
        painter.drawImage(0, 0, mask_coverage_alpha8(mask))
