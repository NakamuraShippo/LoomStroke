"""Open a 16-bit or 32-bit image as a deep colour document, staged apart from the live one."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy as np

from loomstroke.engine.files import float_image_kind, read_float_image
from loomstroke.engine.pixel_format import PixelFormat
from loomstroke.io.deep_color_png import read_png
from loomstroke.io.file_io import ImageImportLimitError, ImageMetadata

from .buffer import DeepColorBuffer
from .display import display_image
from .pixels import DeepColorPixels

# 8192 x 8192 pixels of four 32-bit numbers take 1 GiB before any compression.
_MAX_FLOAT_FILE_BYTES = 2 * 1024 * 1024 * 1024


def prepare_png_stage(
    owner: Any, source: Path, prepare_raster: Callable[[tuple[Any, ImageMetadata]], Any]
) -> Any:
    """A staging canvas whose image layer holds the sixteen bits of the file.

    `prepare_raster` builds the same layers as for an 8-bit image, from a blank picture;
    the pixels and the display image made from them replace it.
    """
    pixels = read_png(source, validate=owner._file_io._validate_import_image)
    return _stage(pixels, 16, prepare_raster)


def is_float_image(source: Path) -> bool:
    """An EXR, a Radiance HDR or a TIFF of floating point numbers, by its contents."""
    return float_image_kind(source) is not None


def prepare_float_stage(
    owner: Any, source: Path, prepare_raster: Callable[[tuple[Any, ImageMetadata]], Any]
) -> Any:
    """The same for a 32-bit EXR, HDR or TIFF file, which the engine reads by itself."""
    size = source.stat().st_size
    if size > _MAX_FLOAT_FILE_BYTES:
        raise ImageImportLimitError(f"Image import rejected: the file has {size:,} bytes")
    layer = read_float_image(source, owner._file_io._MAX_IMPORTED_IMAGE_PIXELS)
    pixels = DeepColorPixels(PixelFormat.RGBA32F, layer.width, layer.height, layer.snapshot())
    return _stage(pixels, 32, prepare_raster)


def _stage(
    pixels: DeepColorPixels,
    bits: int,
    prepare_raster: Callable[[tuple[Any, ImageMetadata]], Any],
) -> Any:
    shown = display_image(pixels)
    metadata = ImageMetadata(width=pixels.width, height=pixels.height, channels=4, bit_depth=bits)
    blank = np.zeros((pixels.height, pixels.width, 4), np.uint8)
    stage = prepare_raster((blank, metadata))
    target = stage._get_active_layer()
    for layer in stage._layer_tree().flatten_layers():
        if layer.layer_type != "raster" or layer.image is None:
            raise ValueError("A deep colour image document holds raster layers only")
        if layer is target:
            layer.image = shown
            layer.deep_color = DeepColorBuffer(pixels)
        else:
            layer.deep_color = DeepColorBuffer(
                DeepColorPixels.transparent(
                    pixels.pixel_format, layer.image.width(), layer.image.height()
                )
            )
        layer.texture_version += 1
    stage._invalidate_layer_cache()
    stage._recompose()
    return stage
