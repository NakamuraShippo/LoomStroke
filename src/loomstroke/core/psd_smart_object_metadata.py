"""Store native Photoshop Smart Object records in the existing layer metadata."""

from __future__ import annotations

import hashlib
from base64 import b64decode, b64encode
from collections.abc import Mapping
from typing import Any

from PySide6.QtGui import QImage

from loomstroke.io.psd_smart_object import (
    MAX_SMART_OBJECT_AUX_BYTES,
    MAX_SMART_OBJECT_NATIVE_RASTER_BYTES,
    MAX_SMART_OBJECT_TAG_BYTES,
    SMART_OBJECT_AUX_TAGS,
    PsdSmartObject,
)
from loomstroke.io.psd_smart_object_link import MAX_SMART_OBJECT_LINK_BYTES
from loomstroke.io.psd_smart_object_preview import MAX_SMART_OBJECT_BYTES

from .command_layer_access import _layer_transform
from .geometry import Affine2D

SMART_OBJECT_METADATA = "loomstroke.psd.embedded_smart_object"


def _payload(metadata: Any) -> Mapping[str, Any] | None:
    value = metadata.get(SMART_OBJECT_METADATA) if isinstance(metadata, Mapping) else None
    return value if isinstance(value, Mapping) and value.get("version") == 1 else None


def has_smart_object(layer: Any) -> bool:
    metadata = getattr(layer, "metadata", None)
    return isinstance(metadata, Mapping) and SMART_OBJECT_METADATA in metadata


def smart_object_source_id(layer: Any) -> str | None:
    payload = _payload(getattr(layer, "metadata", None))
    source_id = payload.get("source_id") if payload is not None else None
    return source_id if isinstance(source_id, str) else None


def smart_object_raw_size(layer: Any) -> int:
    payload = _payload(getattr(layer, "metadata", None))
    if payload is None:
        return 0
    layer_tags = payload.get("tags")
    global_tags = payload.get("global_tags")
    layers = layer_tags.values() if isinstance(layer_tags, Mapping) else ()
    globals_ = global_tags.values() if isinstance(global_tags, Mapping) else ()
    return sum(
        len(value) * 3 // 4 - value[-2:].count("=")
        for value in (
            payload.get("contents"),
            payload.get("link"),
            payload.get("native_raster"),
            *layers,
            *globals_,
        )
        if isinstance(value, str)
    )


def _image_digest(image: QImage) -> str:
    image = image.convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
    return hashlib.sha256(image.constBits()).hexdigest()


def _integer_pair(value: Any) -> tuple[int, int]:
    if not isinstance(value, (tuple, list)) or len(value) != 2:
        raise ValueError("Invalid embedded PSD coordinate pair")
    x, y = value
    if type(x) is not int or type(y) is not int:
        raise ValueError("Invalid embedded PSD integer coordinate")
    return x, y


def _encode(raw: bytes) -> str:
    return b64encode(raw).decode("ascii")


def _decode(value: Any, limit: int) -> bytes:
    if not isinstance(value, str) or len(value) > 4 * ((limit + 2) // 3):
        raise ValueError("Invalid or oversized embedded PSD data")
    data = b64decode(value, validate=True)
    if len(data) > limit:
        raise ValueError("Oversized embedded PSD data")
    return data


def encode_smart_object(
    metadata: Mapping[str, Any] | None, smart_object: PsdSmartObject, image: QImage
) -> dict[str, Any]:
    native = {}
    if smart_object.link is not None:
        native["link"] = _encode(smart_object.link)
    if smart_object.cache_size is not None:
        native["cache_size"] = list(smart_object.cache_size)
    if smart_object.global_tags:
        native["global_tags"] = {
            tag.decode("ascii"): _encode(data) for tag, data in smart_object.global_tags
        }
    if smart_object.native_raster is not None:
        native["native_raster"] = _encode(smart_object.native_raster)
    return {
        **(metadata or {}),
        SMART_OBJECT_METADATA: {
            "version": 1,
            "source_id": smart_object.source_id,
            "source_name": smart_object.source_name,
            "origin": list(smart_object.origin),
            "size": list(smart_object.size),
            "contents": _encode(smart_object.contents),
            "tags": {tag.decode("ascii"): _encode(data) for tag, data in smart_object.tags},
            "image_sha256": _image_digest(image),
            **native,
        },
    }


def get_smart_object(layer: Any) -> PsdSmartObject | None:
    payload = _payload(getattr(layer, "metadata", None))
    if payload is None:
        return None
    try:
        source_id, source_name = payload["source_id"], payload["source_name"]
        if not (
            isinstance(source_id, str)
            and 0 < len(source_id) <= 128
            and isinstance(source_name, str)
            and 0 < len(source_name) <= 512
        ):
            return None
        tags, global_tags = _record_tags(payload)
        contents = _decode(payload["contents"], MAX_SMART_OBJECT_BYTES)
        link = _decode(payload["link"], MAX_SMART_OBJECT_LINK_BYTES) if "link" in payload else None
        native_raster = (
            _decode(payload["native_raster"], MAX_SMART_OBJECT_NATIVE_RASTER_BYTES)
            if "native_raster" in payload
            else None
        )
        size, cache_size = _record_sizes(payload)
        embedded_psd = link is None and contents[:6] in (b"8BPS\x00\x01", b"8BPS\x00\x02")
        external_link = bool(link) and not contents
        if not (embedded_psd or external_link):
            return None
        return PsdSmartObject(
            source_id=source_id,
            contents=contents,
            tags=tags,
            source_name=source_name,
            origin=_integer_pair(payload["origin"]),
            size=size,
            link=link,
            cache_size=cache_size,
            global_tags=global_tags,
            native_raster=native_raster,
        )
    except (KeyError, ValueError, TypeError):
        return None


def _record_tags(
    payload: Mapping[str, Any],
) -> tuple[tuple[tuple[bytes, bytes], ...], tuple[tuple[bytes, bytes], ...]]:
    tags, globals_ = payload["tags"], payload.get("global_tags", {})
    if not isinstance(tags, Mapping) or not 1 <= len(tags) <= 16:
        raise ValueError("Invalid Smart Object layer tags")
    if not isinstance(globals_, Mapping) or not len(globals_) <= 4:
        raise ValueError("Invalid Smart Object document tags")
    placement, auxiliary = MAX_SMART_OBJECT_TAG_BYTES, MAX_SMART_OBJECT_AUX_BYTES
    result = []
    for mapping in (tags, globals_):
        decoded = []
        for tag, data in mapping.items():
            if not isinstance(tag, str) or len(tag) != 4:
                raise ValueError("Invalid Smart Object tag name")
            key = tag.encode("ascii")
            if key in SMART_OBJECT_AUX_TAGS:
                raw = _decode(data, auxiliary)
                auxiliary -= len(raw)
            else:
                raw = _decode(data, placement)
                placement -= len(raw)
            decoded.append((key, raw))
        result.append(tuple(decoded))
    return result[0], result[1]


def _record_sizes(payload: Mapping[str, Any]) -> tuple[tuple[int, int], tuple[int, int] | None]:
    size = _integer_pair(payload["size"])
    cache_size = _integer_pair(payload["cache_size"]) if "cache_size" in payload else None
    if min(size) <= 0 or (cache_size is not None and min(cache_size) <= 0):
        raise ValueError("Invalid Photoshop Smart Object size")
    return size, cache_size


def smart_object_cache_matches(layer: Any, smart_object: PsdSmartObject) -> bool:
    payload = _payload(getattr(layer, "metadata", None))
    image = getattr(layer, "image", None)
    return (
        payload is not None
        and isinstance(image, QImage)
        and not image.isNull()
        and getattr(layer, "layer_type", None) == "raster"
        and getattr(layer, "native_cmyk", None) is None
        and layer.layer_mask is None
        and not layer.clipping
        and (image.width(), image.height()) == smart_object.raster_size
        and _layer_transform(layer).to_affine() == Affine2D.translation(*smart_object.origin)
        and payload.get("image_sha256") == _image_digest(image)
    )
