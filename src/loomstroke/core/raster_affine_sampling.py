"""Sample an affine placement at canvas pixel centers with GPU-style nearest sampling."""

import numpy as np
from PySide6.QtCore import QRect
from PySide6.QtGui import QImage


def sample_affine_region(
    source: QImage,
    inverse: tuple[float, float, float, float, float, float],
    region: QRect,
) -> QImage:
    """Return just the specified canvas region, with transparent pixels outside the source."""
    if source.isNull() or region.isEmpty():
        return QImage()
    format_ = QImage.Format.Format_ARGB32_Premultiplied
    if source.format() != format_:
        source = source.convertToFormat(format_)
        if source.isNull():
            return source
    result = QImage(region.size(), format_)
    if result.isNull():
        return result
    result.fill(0)
    source_width, source_height = source.width(), source.height()
    pixels = np.frombuffer(source.constBits(), np.uint32).reshape(source_height, -1)
    output = np.frombuffer(result.bits(), np.uint32).reshape(region.height(), -1)
    a, b, c, d, tx, ty = inverse
    x = np.arange(region.width(), dtype=np.float64) + (region.x() + 0.5)
    # Limit coordinate and index temporaries even when the region spans a large page.
    for start in range(0, region.height(), 64):
        stop = min(start + 64, region.height())
        y = np.arange(start, stop, dtype=np.float64)[:, None] + (region.y() + 0.5)
        local_x = a * x + b * y + tx
        local_y = c * x + d * y + ty
        # At a texel boundary nearest sampling selects the preceding texel.
        # Exactly half-pixel placement can still vary with GPU f32 rounding.
        inside = (
            (local_x >= 0) & (local_y >= 0) & (local_x <= source_width) & (local_y <= source_height)
        )
        # The GPU sampler clamps at the edges. At the near edge there
        # is no preceding texel, so coordinate zero selects index zero.
        texel_x = np.maximum(0, np.ceil(local_x[inside]).astype(np.int64) - 1)
        texel_y = np.maximum(0, np.ceil(local_y[inside]).astype(np.int64) - 1)
        output_rows = output[start:stop, : region.width()]
        output_rows[inside] = pixels[texel_y, texel_x]
    return result
