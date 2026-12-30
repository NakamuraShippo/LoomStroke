"""Replay captured pen geometry into detached native-ink regions."""

from types import SimpleNamespace
from typing import Any

from PySide6.QtCore import QRect

from .ink_stroke import NativeInkStroke
from .stroke_image import NativeStrokeImage
from .tool_space import is_placed


def render_native_stroke(
    canvas: Any,
    image: NativeStrokeImage,
    region: QRect,
    commands: list[Any],
    tips: dict[Any, Any],
    *,
    alpha_lock: bool,
) -> NativeStrokeImage:
    actual_layer = canvas._get_active_layer()
    placed = is_placed(actual_layer)
    layer = (
        actual_layer
        if placed
        else SimpleNamespace(
            image=image, native_cmyk=image, offset_x=region.x(), offset_y=region.y()
        )
    )
    stroke = NativeInkStroke()
    for command in commands:
        rendered = stroke.render(canvas, command, layer, tips=tips)
        if rendered is None:
            continue
        local, color, coverage = rendered
        if placed:
            local = local.translated(layer.offset_x - region.x(), layer.offset_y - region.y())
        overlap = local.intersected(QRect(0, 0, image.width(), image.height()))
        if overlap.isEmpty():
            continue
        if overlap != local:
            dx, dy = overlap.x() - local.x(), overlap.y() - local.y()
            coverage = coverage[dy : dy + overlap.height(), dx : dx + overlap.width()]
            color = color[dy : dy + overlap.height(), dx : dx + overlap.width()]
            local = overlap
        before = image.copy(local).snapshot()
        after = stroke.apply(command, local, before, color, coverage, alpha_lock=alpha_lock)
        image.paste(
            NativeStrokeImage(after.inks.copy(), after.alpha.copy(), after.profile),
            local.x(),
            local.y(),
        )
    return image
