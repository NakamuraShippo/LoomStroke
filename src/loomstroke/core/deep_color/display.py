"""The 8-bit image a deep colour layer is shown with, made by the engine from its pixels."""

from __future__ import annotations

import weakref
from typing import Any

import numpy as np
from PySide6.QtGui import QImage

from loomstroke.engine.pixel_format import PixelFormat
from loomstroke.engine.tiles import tile_size

from .pixels import DeepColorPixels

# Above this share of the layer, one conversion of the bounding rectangle is cheaper.
_MANY_TILES = 64

# The ``cacheKey`` each display image had when it was last made from 16-bit pixels, by
# ``id`` of the image. An image changed since in any other way (a preview drawn into it,
# a cut) has another key: the screen then shows the image, not the 16-bit pixels.
_SHOWN: dict[int, tuple[weakref.ref[QImage], int]] = {}


def _mark_shown(image: QImage) -> None:
    identity = id(image)

    def forget(ref: weakref.ref[QImage]) -> None:
        if _SHOWN.get(identity, (None, 0))[0] is ref:
            del _SHOWN[identity]

    _SHOWN[identity] = (weakref.ref(image, forget), int(image.cacheKey()))


def shows_its_pixels(image: Any) -> bool:
    """``image`` is, as it is now, the display image made from its layer's 16-bit pixels."""
    entry = _SHOWN.get(id(image))
    return (
        isinstance(image, QImage)
        and entry is not None
        and entry[0]() is image
        and entry[1] == int(image.cacheKey())
    )


def share_shown(source: Any, copy: QImage) -> None:
    """``copy`` of a display image holds what ``source`` holds (a duplicated layer)."""
    if shows_its_pixels(source):
        _mark_shown(copy)


def display_image(pixels: DeepColorPixels) -> QImage:
    """A new premultiplied 8-bit image of the whole layer."""
    image = QImage(pixels.width, pixels.height, QImage.Format.Format_ARGB32_Premultiplied)
    if image.isNull() or image.bytesPerLine() != pixels.width * 4:
        raise MemoryError("The display image of the layer could not be allocated")
    _convert(pixels.layer(), 0, 0, pixels.width, pixels.height, image.bits())
    _mark_shown(image)
    return image


def _convert(layer: Any, x: int, y: int, width: int, height: int, target: Any) -> None:
    if layer.format == PixelFormat.RGBA32F.value:
        # Linear light, shown at exposure 0: sRGB, with everything above 1.0 white.
        layer.view_into(x, y, width, height, 1.0, target)
    else:
        layer.display_into(x, y, width, height, target)


def refresh_display(
    image: QImage, layer: Any, tiles: list[tuple[int, int]]
) -> tuple[int, int, int, int]:
    """Remake the given tiles (column, row) of a display image from the engine layer.

    Returns the rectangle (x, y, width, height) that holds every remade pixel.
    """
    if not tiles:
        return 0, 0, 0, 0
    width, height = image.width(), image.height()
    if (width, height) != (layer.width, layer.height) or image.bytesPerLine() != width * 4:
        raise ValueError("The display image does not match its layer")
    if image.format() != QImage.Format.Format_ARGB32_Premultiplied:
        raise ValueError("A display image is premultiplied ARGB32")
    step = tile_size()
    rows = np.frombuffer(image.bits(), np.uint8).reshape(height, width * 4)
    left = min(column for column, _ in tiles) * step
    top = min(row for _, row in tiles) * step
    right = min(width, (max(column for column, _ in tiles) + 1) * step)
    bottom = min(height, (max(row for _, row in tiles) + 1) * step)
    if len(tiles) > _MANY_TILES:
        _show(layer, rows, left, top, right - left, bottom - top)
    else:
        for column, row in tiles:
            x, y = column * step, row * step
            _show(layer, rows, x, y, min(step, width - x), min(step, height - y))
    _mark_shown(image)
    return left, top, right - left, bottom - top


def refresh_rectangle(image: QImage, layer: Any, x: int, y: int, width: int, height: int) -> None:
    """Remake one rectangle of a display image from the engine layer."""
    if (image.width(), image.height()) != (layer.width, layer.height):
        raise ValueError("The display image does not match its layer")
    if (
        image.format() != QImage.Format.Format_ARGB32_Premultiplied
        or image.bytesPerLine() != layer.width * 4
    ):
        raise ValueError("A display image is premultiplied ARGB32")
    rows = np.frombuffer(image.bits(), np.uint8).reshape(layer.height, layer.width * 4)
    _show(layer, rows, x, y, width, height)
    _mark_shown(image)


def _show(layer: Any, rows: np.ndarray, x: int, y: int, width: int, height: int) -> None:
    shown = np.empty((height, width * 4), np.uint8)
    _convert(layer, x, y, width, height, shown)
    rows[y : y + height, x * 4 : (x + width) * 4] = shown
