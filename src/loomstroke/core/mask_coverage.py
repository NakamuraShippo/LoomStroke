"""Canonical mask-coverage semantics shared by every mask producer and consumer.

LoomStroke masks (layer masks, effect masks, and future SAM3.1 video / ComfyUI
masks) encode *coverage*: 0.0 hides the pixel, 1.0 shows it. The canonical
image representation is a grayscale ``Format_ARGB32_Premultiplied`` QImage with

    R = G = B = coverage, A = 255

so black hides, white shows, and gray is partial. Producers must normalize to
this form; consumers must not read a single channel directly.

Legacy documents may still contain masks that encode coverage in the alpha
channel or as premultiplied gray. Extraction therefore reads
``min(luminance(rgb), alpha)`` over the raw (premultiplied) channel values,
which maps every known legacy form to the same coverage:

    canonical gray  RGB=c,   A=255  -> c
    alpha-encoded   RGB=255, A=c    -> premultiplied to RGB=c, A=c -> c
    premultiplied   RGB=c,   A=c    -> c
"""

from __future__ import annotations

from typing import Any

import numpy as np
from PySide6.QtCore import QRect
from PySide6.QtGui import QImage

from loomstroke import engine


def _byte_rows(image: QImage) -> np.ndarray:
    height = image.height()
    bytes_per_line = image.bytesPerLine()
    # A mutable bits() access detaches shared images and changes cacheKey(),
    # even without a write, invalidating the renderer's mask caches.
    bits = image.constBits()
    if hasattr(bits, "setsize"):
        bits.setsize(bytes_per_line * height)
    return np.frombuffer(bits, dtype=np.uint8, count=bytes_per_line * height).reshape(
        height, bytes_per_line
    )


def _premultiplied(mask: QImage) -> QImage:
    """`mask` as premultiplied BGRA8 pixels: itself when it already holds them."""

    if mask.format() == QImage.Format.Format_ARGB32_Premultiplied:
        return mask
    return mask.convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)


# No caller is left in the application: the engine reads the pixels in place. The function
# stays as it was because tests/unit/test_mask_coverage_read_only.py pins its contract.
def _premultiplied_channels(mask: QImage) -> np.ndarray:
    """Return the mask's raw premultiplied BGRA bytes as an owned (h, w, 4) array."""

    converted = mask
    if converted.format() != QImage.Format.Format_ARGB32_Premultiplied:
        converted = converted.convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
    width, height = converted.width(), converted.height()
    # .copy() detaches from the QImage buffer: when *mask* needed a format
    # conversion, `converted` is a temporary whose buffer dies with this
    # frame, and a view into it would read freed memory.
    return _byte_rows(converted)[:, : width * 4].reshape(height, width, 4).copy()


def _coverage_into(mask: QImage, dest: Any, dest_stride: int) -> None:
    """Write min(luminance, alpha) of *mask* into *dest*, one byte per pixel.

    The engine computes it (``loomstroke.engine.mask_coverage``) with the float32
    luminance, term order and truncation of the NumPy expression this module used to
    evaluate; existing undo patches and tests pin those exact values.
    """

    pixels = _premultiplied(mask)
    # `pixels` is referenced until the engine returns: constBits() is a view of it.
    engine.mask_coverage(
        dest, dest_stride, pixels.constBits(), pixels.bytesPerLine(), mask.width(), mask.height()
    )


def _coverage_array(mask: QImage) -> np.ndarray:
    """Extract coverage as a (h, w) uint8 array via min(luminance, alpha)."""

    coverage = np.empty((mask.height(), mask.width()), dtype=np.uint8)
    _coverage_into(mask, coverage, mask.width())
    return coverage


def mask_coverage_alpha8(mask: QImage) -> QImage:
    """Extract a mask's coverage as a ``Format_Alpha8`` QImage.

    This is the single compatibility read every consumer must use: renderers
    that clip through alpha (``CompositionMode_DestinationIn``, wgpu shaders
    sampling ``.a``) feed the returned image instead of the raw mask.
    ``Format_Alpha8`` inputs already are pure coverage and pass through.
    """

    if mask.format() == QImage.Format.Format_Alpha8:
        return mask
    width, height = mask.width(), mask.height()
    coverage = QImage(width, height, QImage.Format.Format_Alpha8)
    stride = coverage.bytesPerLine()
    bits = coverage.bits()
    if stride != width:
        # Rows are padded to four bytes. The engine writes the pixels only, and so does
        # QImage.fill(), so the padding is cleared here.
        np.frombuffer(bits, dtype=np.uint8).reshape(height, stride)[:, width:] = 0
    _coverage_into(mask, bits, stride)
    return coverage


def mask_coverage_array(mask: QImage) -> np.ndarray:
    """Return owned coverage pixels without QImage's scanline padding."""
    alpha8 = mask_coverage_alpha8(mask)
    return _byte_rows(alpha8)[:, : alpha8.width()].copy()


def mask_visible_pixels(mask: QImage, rect: QRect | None = None) -> np.ndarray:
    """Return nonzero coverage within an in-bounds rectangle of a mask."""
    region = mask.rect() if rect is None else rect
    x, y, width, height = region.getRect()
    image_format = mask.format()
    if image_format in (QImage.Format.Format_Alpha8, QImage.Format.Format_Grayscale8):
        return _byte_rows(mask)[y : y + height, x : x + width] != 0
    if image_format == QImage.Format.Format_ARGB32_Premultiplied:
        # For equal RGB channels, every positive gray survives the luminance
        # conversion as positive. Colored legacy masks need the full conversion.
        channels = _byte_rows(mask)[y : y + height, x * 4 : (x + width) * 4].reshape(
            height, width, 4
        )
        gray = channels[:, :, 0]
        if np.array_equal(gray, channels[:, :, 1]) and np.array_equal(gray, channels[:, :, 2]):
            return np.logical_and(gray, channels[:, :, 3])
    coverage = mask_coverage_alpha8(mask if rect is None else mask.copy(region))
    return _byte_rows(coverage)[:, :width] != 0


def normalize_mask_image(mask: QImage) -> None:
    """Rewrite *mask* in place into the canonical form (RGB=coverage, A=255).

    Producers that edit masks through ordinary painting (mask brush, eraser)
    call this after the edit so the stored mask never depends on
    premultiplied-alpha side effects. Only ARGB32-family images can be
    normalized in place; other formats are left untouched.
    """

    if mask.format() not in (
        QImage.Format.Format_ARGB32_Premultiplied,
        QImage.Format.Format_ARGB32,
        QImage.Format.Format_RGB32,
    ):
        return
    width, height = mask.width(), mask.height()
    if width == 0 or height == 0:
        return
    if mask.format() == QImage.Format.Format_ARGB32_Premultiplied:
        engine.mask_normalize(mask.bits(), mask.bytesPerLine(), width, height)
        return
    # The other two forms are read through their premultiplied bytes and take the result
    # as it is: an opaque grey is the same four bytes in all three.
    pixels = _premultiplied(mask)
    engine.mask_normalize(pixels.bits(), pixels.bytesPerLine(), width, height)
    bits = mask.bits()
    if hasattr(bits, "setsize"):
        bits.setsize(mask.bytesPerLine() * height)
    rows = np.frombuffer(bits, dtype=np.uint8).reshape(height, mask.bytesPerLine())
    rows[:, : width * 4] = _byte_rows(pixels)[:, : width * 4]


def update_mask_coverage_alpha8(coverage: QImage, mask: QImage, rect: QRect) -> bool:
    """Rewrite *rect* of an Alpha8 coverage image from the pixels of *mask* there.

    *coverage* is what `mask_coverage_alpha8` returned for an earlier state of *mask*;
    *rect* must lie inside both. Returns False, with nothing written, when the two do not
    fit that description; the caller then computes the coverage of the whole mask.
    """

    if (
        mask.format() != QImage.Format.Format_ARGB32_Premultiplied
        or coverage.format() != QImage.Format.Format_Alpha8
        or (coverage.width(), coverage.height()) != (mask.width(), mask.height())
    ):
        return False
    x, y, width, height = rect.getRect()
    if width <= 0 or height <= 0:
        return True
    source_stride, dest_stride = mask.bytesPerLine(), coverage.bytesPerLine()
    source_start, dest_start = y * source_stride + x * 4, y * dest_stride + x
    source = memoryview(mask.constBits())[
        source_start : source_start + (height - 1) * source_stride + width * 4
    ]
    dest = memoryview(coverage.bits())[dest_start : dest_start + (height - 1) * dest_stride + width]
    engine.mask_coverage(dest, dest_stride, source, source_stride, width, height)
    return True


def normalize_mask_rect(mask: QImage, rect: QRect) -> bool:
    """Rewrite the pixels of *rect* into the canonical form, as `normalize_mask_image` does.

    *rect* must lie inside the mask. Returns False, with nothing written, for a mask that
    does not hold premultiplied pixels; such a mask is normalized whole.
    """

    if mask.format() != QImage.Format.Format_ARGB32_Premultiplied:
        return False
    x, y, width, height = rect.getRect()
    if width <= 0 or height <= 0:
        return True
    stride = mask.bytesPerLine()
    start = y * stride + x * 4
    rows = memoryview(mask.bits())[start : start + (height - 1) * stride + width * 4]
    engine.mask_normalize(rows, stride, width, height)
    return True


def coverage_to_mask_image(coverage: QImage | np.ndarray) -> QImage:
    """Build a canonical mask image from coverage values.

    *coverage* is either a ``Format_Alpha8`` QImage (any other format is
    reduced through :func:`mask_coverage_alpha8` first) or a (h, w) uint8
    numpy array.
    """

    if isinstance(coverage, QImage):
        alpha8 = mask_coverage_alpha8(coverage)
        if alpha8.format() != QImage.Format.Format_Alpha8:
            alpha8 = alpha8.convertToFormat(QImage.Format.Format_Alpha8)
        width = alpha8.width()
        height = alpha8.height()
        bits = alpha8.constBits()
        if hasattr(bits, "setsize"):
            bits.setsize(alpha8.bytesPerLine() * height)
        rows = np.frombuffer(bits, dtype=np.uint8, count=alpha8.bytesPerLine() * height)
        values = rows.reshape(height, alpha8.bytesPerLine())[:, :width]
    else:
        values = np.asarray(coverage, dtype=np.uint8)
        height, width = values.shape

    mask_data = np.empty((height, width, 4), dtype=np.uint8)
    mask_data[:, :, 0] = values
    mask_data[:, :, 1] = values
    mask_data[:, :, 2] = values
    mask_data[:, :, 3] = 255
    return QImage(
        mask_data.data,
        width,
        height,
        width * 4,
        QImage.Format.Format_ARGB32_Premultiplied,
    ).copy()


def alpha8_snapshot_rgba(mask: QImage) -> np.ndarray:
    """Encode pure coverage in the existing RGBA snapshot representation.

    White RGB with coverage in alpha survives premultiplication and keeps
    legacy readers which inspect alpha compatible. A normal Alpha8-to-RGBA
    conversion yields black RGB, incorrectly hiding every covered pixel.
    """
    if mask.format() != QImage.Format.Format_Alpha8:
        raise ValueError("snapshot conversion requires an Alpha8 coverage mask")
    rows = np.frombuffer(mask.constBits(), np.uint8).reshape(mask.height(), mask.bytesPerLine())
    result = np.full((mask.height(), mask.width(), 4), 255, np.uint8)
    result[:, :, 3] = rows[:, : mask.width()]
    return result


__all__ = [
    "alpha8_snapshot_rgba",
    "coverage_to_mask_image",
    "mask_coverage_alpha8",
    "mask_coverage_array",
    "mask_visible_pixels",
    "normalize_mask_image",
]
