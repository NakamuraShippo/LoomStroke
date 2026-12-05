"""Decode native Smart Filter caches and apply the independent filter mask."""

from __future__ import annotations

import warnings
from io import BytesIO
from typing import TYPE_CHECKING

import numpy as np
from PIL import Image
from psd_tools import PSDDecompressionWarning
from psd_tools.compression import decompress
from psd_tools.constants import Compression, Tag
from psd_tools.psd.filter_effects import FilterEffects
from psd_tools.psd.tagged_blocks import TaggedBlock

if TYPE_CHECKING:
    from numpy.typing import NDArray

    from .psd_smart_object import PsdSmartObject

MAX_SMART_OBJECT_NATIVE_RASTER_BYTES = 8 * 1024 * 1024
_MAX_FILTER_PIXELS = 128_000_000
_INVALID_RASTER = "PSD Smart Filter cache could not be rendered."
_CONFIG_KEYS = (Tag.SMART_OBJECT_LAYER_DATA1.value, Tag.SMART_OBJECT_LAYER_DATA2.value)
_FILTER_KEYS = (Tag.FILTER_EFFECTS2.value, Tag.FILTER_EFFECTS1.value, Tag.FILTER_EFFECTS3.value)


def encode_native_smart_object_raster(rgba: NDArray[np.uint8]) -> bytes:
    with BytesIO() as stream:
        Image.fromarray(rgba).save(stream, format="PNG")
        if stream.tell() > MAX_SMART_OBJECT_NATIVE_RASTER_BYTES:
            raise ValueError(_INVALID_RASTER)
        return stream.getvalue()


def decode_native_smart_object_raster(raw: bytes, size: tuple[int, int]) -> NDArray[np.uint8]:
    if not 0 < len(raw) <= MAX_SMART_OBJECT_NATIVE_RASTER_BYTES:
        raise ValueError(_INVALID_RASTER)
    try:
        with Image.open(BytesIO(raw), formats=["PNG"]) as image:
            if image.size != size or image.mode != "RGBA":
                raise ValueError(_INVALID_RASTER)
            return np.array(image, dtype=np.uint8)
    except (OSError, Image.DecompressionBombError) as error:
        raise ValueError(_INVALID_RASTER) from error


def _filter_config(obj: PsdSmartObject):
    raw = next(data for key, data in obj.tags if key in _CONFIG_KEYS)
    return TaggedBlock.frombytes(raw).data.data.get(b"filterFX")


def _visible_plane(channel, rectangle, origin, size, *, fill=0):
    top, left, bottom, right = rectangle
    width, height = right - left, bottom - top
    if not 0 < width * height <= _MAX_FILTER_PIXELS or min(width, height) <= 0:
        raise ValueError(_INVALID_RASTER)
    with warnings.catch_warnings():
        warnings.simplefilter("error", PSDDecompressionWarning)
        # Photoshop uses four-byte RLE row lengths in these records in both formats.
        raw = decompress(channel.data, Compression(channel.compression), width, height, 8, 2)
    decoded = np.frombuffer(raw, dtype=np.uint8).reshape(height, width)
    x, y = origin
    output = np.full((size[1], size[0]), fill, dtype=np.uint8)
    x0, y0 = max(x, left), max(y, top)
    x1, y1 = min(x + size[0], right), min(y + size[1], bottom)
    if x1 > x0 and y1 > y0:
        output[y0 - y : y1 - y, x0 - x : x1 - x] = decoded[
            y0 - top : y1 - top, x0 - left : x1 - left
        ]
    return output


def _premultiplied(image):
    pixels = image.astype(np.uint16)
    pixels[:, :, :3] = (pixels[:, :, :3] * pixels[:, :, 3:] + 127) // 255
    return pixels


def visible_smart_object_filter_raster(
    native_rgba: NDArray[np.uint8], obj: PsdSmartObject
) -> NDArray[np.uint8]:
    globals_ = dict(obj.global_tags)
    raw = next((globals_[key] for key in _FILTER_KEYS if key in globals_), None)
    if raw is None:
        return native_rgba
    filter_config = _filter_config(obj)
    if filter_config is None:
        return native_rgba
    mask_enabled = filter_config.get(b"filterMaskEnable")
    if not getattr(mask_enabled, "value", True):
        return native_rgba
    extend_with_white = getattr(filter_config.get(b"filterMaskExtendWithWhite"), "value", True)
    try:
        effects = FilterEffects.frombytes(raw[12:])
        (effect,) = effects
        extra = effect.extra
        if extra is None or not extra.is_written:
            if getattr(mask_enabled, "value", False) and not extend_with_white:
                raise ValueError(_INVALID_RASTER)
            return native_rgba
        if effect.depth != 8:
            raise ValueError(_INVALID_RASTER)
        size = obj.raster_size
        fill = 255 if extend_with_white else 0
        mask = _visible_plane(extra, extra.rectangle, obj.origin, size, fill=fill)
        if mask.min() == 255:
            return native_rgba
        before = np.stack(
            [
                _visible_plane(effect.channels[index], effect.rectangle, obj.origin, size)
                for index in (0, 1, 2, effect.max_channels + 1)
            ],
            axis=-1,
        )
    except (
        AttributeError,
        IndexError,
        OSError,
        PSDDecompressionWarning,
        TypeError,
        ValueError,
    ) as error:
        raise ValueError(_INVALID_RASTER) from error
    weight = mask[:, :, None].astype(np.uint16)
    mixed = (
        _premultiplied(before) * (255 - weight) + _premultiplied(native_rgba) * weight + 127
    ) // 255
    alpha = mixed[:, :, 3:]
    mixed[:, :, :3] = np.minimum(255, (mixed[:, :, :3] * 255 + alpha // 2) // np.maximum(1, alpha))
    visible = mixed.astype(np.uint8)
    visible[mask == 0] = before[mask == 0]
    visible[mask == 255] = native_rgba[mask == 255]
    return visible
