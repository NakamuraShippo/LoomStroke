"""The pixel formats of engine layers. All are premultiplied."""

from __future__ import annotations

from enum import Enum


class PixelFormat(Enum):
    """Layout of one pixel in memory; the value is the name the engine knows it by.

    Each matches a QImage format, so a layer and an image exchange rows without conversion.
    """

    # Four bytes: blue, green, red, alpha (QImage.Format_ARGB32_Premultiplied).
    BGRA8 = "bgra8"
    # Four uint16 from 0 to 65535: red, green, blue, alpha (Format_RGBA64_Premultiplied).
    RGBA16 = "rgba16"
    # Four linear float32: red, green, blue, alpha (Format_RGBA32FPx4_Premultiplied).
    RGBA32F = "rgba32f"

    @property
    def bytes_per_channel(self) -> int:
        return _CHANNEL_BYTES[self]

    @property
    def bytes_per_pixel(self) -> int:
        return 4 * _CHANNEL_BYTES[self]


_CHANNEL_BYTES = {PixelFormat.BGRA8: 1, PixelFormat.RGBA16: 2, PixelFormat.RGBA32F: 4}
