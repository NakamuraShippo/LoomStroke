"""Mask coverage in the engine, on planes of premultiplied BGRA8 pixels.

A plane is a buffer plus the distance of its rows in bytes; `QImage.bits()` with
`bytesPerLine()` is one. The coverage of a pixel is `min(luminance, alpha)` of its stored
bytes, with the float32 luminance `core/mask_coverage.py` has always used. The functions
release the interpreter and use the workers of the engine, so the buffers must not change
while a call runs.
"""

from __future__ import annotations

from typing import Any

from .loading import load_engine


def mask_coverage(
    dest: Any,
    dest_stride: int,
    source: Any,
    source_stride: int,
    width: int,
    height: int,
) -> None:
    """Write the coverage of `source` into `dest`, one byte per pixel.

    Bytes of `dest` between its rows are left as they are.
    """
    load_engine().mask_coverage(dest, dest_stride, source, source_stride, width, height)


def mask_normalize(pixels: Any, stride: int, width: int, height: int) -> None:
    """Rewrite a mask in place to its canonical form: the coverage as an opaque grey."""
    load_engine().mask_normalize(pixels, stride, width, height)
