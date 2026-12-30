"""The straight RGBA of a QImage as a NumPy array, as Qt converts it.

Saving, autosaving and several tools read every layer this way. Qt converts on the calling
thread and the result then has to be copied out of the QImage; for the format layers are
kept in, the engine writes the same bytes straight into the array on its workers.
"""

from __future__ import annotations

import sys
from functools import cache

import numpy as np
from numpy.typing import NDArray
from PySide6.QtGui import QImage

from loomstroke import engine

_PREMULTIPLIED = QImage.Format.Format_ARGB32_Premultiplied
_STRAIGHT = QImage.Format.Format_RGBA8888


def _converted_by_qt(image: QImage) -> NDArray[np.uint8]:
    converted = image.convertToFormat(_STRAIGHT)
    byte_length = converted.bytesPerLine() * converted.height()
    buffer = converted.bits()
    if hasattr(buffer, "setsize"):
        buffer.setsize(byte_length)
        data_view = buffer
    else:
        data_view = buffer if isinstance(buffer, memoryview) else memoryview(buffer)
    arr = np.frombuffer(data_view, dtype=np.uint8, count=byte_length).reshape(
        converted.height(), converted.bytesPerLine()
    )
    arr = arr[:, : converted.width() * 4]
    return arr.reshape(converted.height(), converted.width(), 4).copy()


@cache
def _qt_table() -> NDArray[np.uint8]:
    """What Qt makes of every channel value under every alpha: `[alpha, value]`.

    Qt's answer for a channel depends on that channel and the alpha alone, and is the same
    for the three channels (tests/unit/test_qimage_straight_rgba.py).
    """
    step = np.arange(256, dtype=np.uint8)
    pairs = QImage(256, 256, _PREMULTIPLIED)
    stored = np.frombuffer(pairs.bits(), np.uint8).reshape(256, 256, 4)
    stored[..., :3] = step[None, :, None]
    stored[..., 3] = step[:, None]
    table = np.ascontiguousarray(_converted_by_qt(pairs)[..., 0])
    table.flags.writeable = False
    return table


def straight_rgba(image: QImage) -> NDArray[np.uint8]:
    """`image.convertToFormat(Format_RGBA8888)` as a new `(height, width, 4)` array."""
    width, height = image.width(), image.height()
    if image.format() != _PREMULTIPLIED or sys.byteorder != "little" or not width * height:
        return _converted_by_qt(image)
    result = np.empty((height, width, 4), dtype=np.uint8)
    engine.straight_rgba(
        result, width * 4, image.constBits(), image.bytesPerLine(), width, height, _qt_table()
    )
    return result
