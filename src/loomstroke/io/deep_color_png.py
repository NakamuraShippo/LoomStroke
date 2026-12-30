"""Read and write 16-bit PNG files with Qt.

Pillow opens a 16-bit RGBA file as 8 bits and cannot write one. Qt reads and writes the
sixteen bits of every channel, and writes the resolution and the colour profile.
The file holds straight alpha and a deep colour layer is premultiplied; Qt converts both ways.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import numpy as np
from PySide6.QtCore import QByteArray
from PySide6.QtGui import QColorSpace, QImage, QImageReader

from loomstroke.core.deep_color.pixels import DeepColorPixels
from loomstroke.engine.pixel_format import PixelFormat

_SIGNATURE = b"\x89PNG\r\n\x1a\n"
# Zlib level 4. Slower settings took three times as long for the same size (8K, measured).
_QUALITY = 50
_INCH = 0.0254


class DeepColorPngError(ValueError):
    """The file cannot be read as, or the pixels cannot be written as, a 16-bit PNG."""


def is_sixteen_bit_png(path: Path) -> bool:
    """Whether the file starts as a PNG whose channels have sixteen bits."""
    try:
        with Path(path).open("rb") as stream:
            head = stream.read(25)
    except OSError:
        return False
    return len(head) == 25 and head[:8] == _SIGNATURE and head[12:16] == b"IHDR" and head[24] == 16


def read_png(
    path: Path, *, validate: Callable[[Path, int, int], None] | None = None
) -> DeepColorPixels:
    """The premultiplied pixels of the file.

    Gray and RGB files become RGBA. The resolution is not returned: Qt reports 96 dpi for a
    file that stores none, and an opened image takes the resolution of the application.
    """
    path = Path(path)
    reader = QImageReader(str(path), QByteArray(b"png"))
    size = reader.size()
    width, height = size.width(), size.height()
    if width < 1 or height < 1:
        raise DeepColorPngError(f"Not a readable PNG: {reader.errorString()}")
    if validate is not None:
        validate(path, width, height)
    megabytes = QImageReader.allocationLimit()
    if megabytes and width * height * 8 > megabytes * 1024 * 1024:
        raise DeepColorPngError(
            f"A 16-bit image of {width} x {height} pixels is larger than {megabytes} MiB"
        )
    image = reader.read()
    if image.isNull():
        raise DeepColorPngError(f"The PNG could not be decoded: {reader.errorString()}")
    image = image.convertToFormat(QImage.Format.Format_RGBA64_Premultiplied)
    if image.isNull() or image.bytesPerLine() != width * 8:
        raise MemoryError("The 16-bit image could not be converted")
    layer = DeepColorPixels.transparent(PixelFormat.RGBA16, width, height).layer()
    layer.write(0, 0, width, height, np.frombuffer(image.constBits(), np.uint8))
    return DeepColorPixels(PixelFormat.RGBA16, width, height, layer.snapshot())


def write_png(
    path: Path,
    pixels: DeepColorPixels,
    *,
    dpi: tuple[float, float] | None = None,
    icc: bytes | None = None,
) -> None:
    """Write the whole layer as one straight-alpha RGBA file of sixteen bits a channel."""
    if pixels.pixel_format is not PixelFormat.RGBA16:
        raise DeepColorPngError(f"A PNG cannot hold {pixels.pixel_format.value}")
    width, height = pixels.width, pixels.height
    image = QImage(width, height, QImage.Format.Format_RGBA64_Premultiplied)
    if image.isNull() or image.bytesPerLine() != width * 8:
        raise MemoryError("The 16-bit image could not be allocated")
    pixels.layer().read_into(0, 0, width, height, image.bits())
    image = image.convertToFormat(QImage.Format.Format_RGBA64)
    if image.isNull():
        raise MemoryError("The 16-bit image could not be converted")
    if dpi is not None:
        image.setDotsPerMeterX(round(dpi[0] / _INCH))
        image.setDotsPerMeterY(round(dpi[1] / _INCH))
    if icc:
        space = QColorSpace.fromIccProfile(QByteArray(icc))
        if not space.isValid():
            raise DeepColorPngError("Qt cannot embed this colour profile")
        image.setColorSpace(space)
    # PySide6 takes the format as text although its stubs ask for bytes.
    saved = image.save(str(path), "PNG", _QUALITY)  # type: ignore[call-overload]
    if not saved:
        raise DeepColorPngError(f"The PNG could not be written: {path}")
