"""Scaling, turning and moving a 16-bit layer between pixels (Step 5-7d-3).

The 8-bit layer keeps such a transform beside its pixels and applies it when it is shown or
merged. A 16-bit layer resamples its pixels when the transform is committed, as Photoshop
does: the pixels are sampled with the kernel of the command (the selection tool's
interpolation, design F3), and the layer lies on the page by whole pixels again, so every
other 16-bit edit keeps working. The pixels that leave the page stay (design F2).
"""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import QRect

from loomstroke.core.command_image_utils import _affine_bounds
from loomstroke.core.command_layer_access import _layer_transform, _set_layer_transform
from loomstroke.core.command_types import Command, DirtyRegion, LayerTransform
from loomstroke.core.commands_layer_lookup import find_layer
from loomstroke.core.geometry import Affine2D
from loomstroke.engine.tiles import tile_size

from .affine_resample import shifted, transform_pixels
from .buffer import DeepColorBuffer
from .display import display_image
from .pixels import DeepColorPixels
from .placement import placed, restore_placed


class DeepColorLayerTransformCommand(Command):
    """The resampled layer: its pixels and where they lie, before and after."""

    def __init__(self, command: Any) -> None:
        super().__init__()
        self.command = command
        self._states: tuple[Any, Any] | None = None

    @property
    def retained_bytes(self) -> int:
        size = 0
        for pixels, image, *_ in self._states or ():
            bytes_per_pixel = int(pixels.pixel_format.bytes_per_pixel)
            size += pixels.layer().stored_tiles * tile_size() ** 2 * bytes_per_pixel
            size += int(image.sizeInBytes())
        return size

    def apply(self, canvas: Any) -> bool:
        if self._executed:
            return False
        layer = find_layer(canvas, self.command.layer_id)
        if layer is None:
            return False
        if self._states is None:
            before = placed(layer)
            page = (int(canvas._width), int(canvas._height))
            resample(layer, _target(layer, self.command), self.command.resample_kernel, page)
            self._states = (before, placed(layer))
        else:
            restore_placed(layer, self._states[1])
        self._finish(canvas, layer)
        return True

    def revert(self, canvas: Any) -> bool:
        if not self._executed or self._states is None:
            return False
        layer = find_layer(canvas, self.command.layer_id)
        if layer is None:
            return False
        restore_placed(layer, self._states[0])
        self._finish(canvas, layer)
        self._executed = False
        return True

    def _finish(self, canvas: Any, layer: Any) -> None:
        assert self._states is not None
        page = QRect(0, 0, int(canvas._width), int(canvas._height))
        changed = QRect()
        for pixels, _image, x, y, _transform in self._states:
            changed = changed.united(QRect(x, y, pixels.width, pixels.height))
        changed = changed.intersected(page)
        if changed.isEmpty():
            changed = page
        rect = (changed.x(), changed.y(), changed.width(), changed.height())
        self._dirty_region = DirtyRegion(*rect)
        self._executed = True


def _target(layer: Any, command: Any) -> Affine2D:
    """Where the command puts the layer's pixels, as `TransformLayerCommand.apply` does."""
    current = _layer_transform(layer)
    before = command.old_transform or current
    target: LayerTransform = command.new_transform.with_translation(
        current.tx + (command.new_transform.tx - before.tx),
        current.ty + (command.new_transform.ty - before.ty),
    )
    return target.to_affine()


def resample(layer: Any, transform: Affine2D, kernel: Any, page: tuple[int, int]) -> None:
    """Resample the 16-bit pixels of `layer` where `transform` puts them.

    Only the pixels that hold something are sampled. The new layer covers the page and the
    sampled pixels, and lies at its corner by whole pixels.
    """
    source = layer.deep_color.snapshot()
    content = source.content_bounds()
    sampled = None
    if content is not None:
        cx, cy, cw, ch = content
        moved = shifted(transform, cx, cy)
        bounds = _affine_bounds(moved, cw, ch)
        if bounds is not None:
            bx, by, bw, bh = bounds
            # Sampled into a rectangle of their own, so nothing is cut at the page edge.
            local = Affine2D(moved.a, moved.b, moved.c, moved.d, moved.tx - bx, moved.ty - by)
            pixels = source.read(cx, cy, cw, ch)
            result = transform_pixels(
                pixels, None, local, kernel=kernel, binary=False, page=(bw, bh)
            )
            if result is not None:
                ink, _, (x, y, _w, _h) = result
                sampled = (ink, bx + x, by + y)
    area = QRect(0, 0, *page)
    if sampled is not None:
        ink, x, y = sampled
        area = area.united(QRect(x, y, ink.shape[1], ink.shape[0]))
        pixels = DeepColorPixels.from_array(
            ink, width=area.width(), height=area.height(), origin=(x - area.x(), y - area.y())
        )
    else:
        pixels = DeepColorPixels.transparent(source.pixel_format, area.width(), area.height())
    layer.deep_color = DeepColorBuffer(pixels)
    layer.image = display_image(pixels)
    _set_layer_transform(layer, LayerTransform.translation(area.x(), area.y()))
    layer.texture_version = int(getattr(layer, "texture_version", 0)) + 1
