"""Where the pixels of a 16-bit layer lie on the page (Step 5-7c, design F2).

A 16-bit layer moves by whole pixels, as the 8-bit one does: its pixels and its display copy
keep their size and lie at the layer's offset, and the pixels that leave the page stay. After
a move the layer is widened with transparency until it covers the page again, so a stroke, a
fill or a paste can reach every pixel of the page without the layer changing size, and the
Undo steps of its tiles stay valid. A layer that does not lie like this is refused.
"""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import QRect

from loomstroke.core.command_layer_access import _layer_transform, _set_layer_transform

from .buffer import DeepColorBuffer
from .display import display_image
from .pixels import DeepColorPixels


def whole_pixel_offset(layer: Any) -> tuple[int, int] | None:
    """The offset of a layer that is moved by whole pixels only; None for any other."""
    transform = _layer_transform(layer)
    x, y = int(layer.offset_x), int(layer.offset_y)
    if (transform.scale_x, transform.scale_y, transform.rotation) != (1.0, 1.0, 0.0):
        return None
    if (transform.tx, transform.ty) != (x, y):
        return None
    return x, y


def layer_rect(layer: Any) -> QRect:
    """The rectangle of the page the layer's pixels lie on."""
    deep = layer.deep_color
    return QRect(int(layer.offset_x), int(layer.offset_y), deep.width, deep.height)


def lies_on_page(layer: Any, page: tuple[int, int]) -> bool:
    """True when the 16-bit pixels of `layer` can be edited where they lie.

    They are moved by whole pixels only, as large as the display copy, and cover the page.
    """
    deep = getattr(layer, "deep_color", None)
    image = getattr(layer, "image", None)
    if deep is None or image is None or whole_pixel_offset(layer) is None:
        return False
    if (image.width(), image.height()) != (deep.width, deep.height):
        return False
    return layer_rect(layer).contains(QRect(0, 0, *page))


def local(layer: Any, x: int, y: int) -> tuple[int, int]:
    """A point of the page in the layer's pixels."""
    return x - int(layer.offset_x), y - int(layer.offset_y)


def page_view(layer: Any, page: tuple[int, int]) -> Any:
    """An engine layer of the page's size with the pixels of `layer` where they lie."""
    from .geometry import reframe  # noqa: PLC0415

    deep = layer.deep_color
    x, y = int(layer.offset_x), int(layer.offset_y)
    if (x, y) == (0, 0) and (deep.width, deep.height) == page:
        return deep.tiles
    return reframe(deep.snapshot(), page[0], page[1], x, y).layer()


def cover_page(layer: Any, page: tuple[int, int]) -> bool:
    """Widen the layer with transparency until it covers the page. True: it was widened.

    The pixels keep their place on the page; the offset and the translation follow the new
    corner, and the display copy is made again from the 16-bit pixels.
    """
    from .geometry import reframe  # noqa: PLC0415

    deep = getattr(layer, "deep_color", None)
    if deep is None:
        return False
    rect = layer_rect(layer)
    wanted = rect.united(QRect(0, 0, *page))
    if wanted == rect:
        return False
    pixels = reframe(
        deep.snapshot(),
        wanted.width(),
        wanted.height(),
        rect.x() - wanted.x(),
        rect.y() - wanted.y(),
    )
    layer.deep_color = DeepColorBuffer(pixels)
    layer.image = display_image(pixels)
    _set_layer_transform(layer, _layer_transform(layer).with_translation(wanted.x(), wanted.y()))
    layer.texture_version = int(getattr(layer, "texture_version", 0)) + 1
    return True


def settle(layer: Any, page: tuple[int, int]) -> None:
    """After Image Size: the layer lies at its scaled offset again and covers the page.

    The offset was rounded to a whole pixel while the translation kept the exact product.
    """
    x, y = int(layer.offset_x), int(layer.offset_y)
    _set_layer_transform(layer, _layer_transform(layer).with_translation(x, y))
    cover_page(layer, page)


def placed(layer: Any) -> tuple[DeepColorPixels, Any, int, int, Any]:
    """What `restore_placed` puts back: the pixels, the display copy and where they lie."""
    return (
        layer.deep_color.snapshot(),
        layer.image,
        int(layer.offset_x),
        int(layer.offset_y),
        layer.transform,
    )


def restore_placed(layer: Any, state: tuple[DeepColorPixels, Any, int, int, Any]) -> None:
    pixels, image, x, y, transform = state
    layer.deep_color = DeepColorBuffer(pixels)
    layer.image = image
    layer.offset_x, layer.offset_y = x, y
    layer.transform = transform
    layer.transform_version = int(getattr(layer, "transform_version", 0)) + 1
    layer.texture_version = int(getattr(layer, "texture_version", 0)) + 1
