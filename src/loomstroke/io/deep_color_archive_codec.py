"""16-bit layers of a `.lstroke 2.1.0` document, around the common layer/page manifest.

Each layer that holds pixels stores the rectangle around them as four 16-bit greyscale
PNG planes (red, green, blue, alpha; premultiplied, exactly as in memory). A layer without
`content` is fully transparent. The common raster payload of the layer is its 8-bit
display copy.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import jsonschema
import numpy as np

from loomstroke.core.deep_color.pixels import DeepColorPixels, format_of_mode

from .bounded_zip import read_zip_member, read_zip_prefix
from .deep_color_manifest_schema import DeepColorManifestSchema
from .native_cmyk_plane_codec import NativeCmykPlaneCodec

FORMAT_VERSION = "2.1.0"
_CHANNELS = "rgba"
_BITS = 16


def _layers(pages: Any) -> Iterator[tuple[str, Any]]:
    for page in pages:
        stack = list(reversed(page.layers))
        while stack:
            layer = stack.pop()
            yield page.id, layer
            stack.extend(reversed(layer.children))


def _member(page_id: str, layer_id: str, channel: str) -> str:
    key = hashlib.sha256(layer_id.encode()).hexdigest()[:32]
    return f"pages/{page_id}/deep/{key}_{channel}.png"


class DeepColorArchiveCodec:
    @classmethod
    def write(cls, folder: Path, pages: Any, manifest: dict[str, Any]) -> None:
        layers = list(_layers(pages))
        deep = [layer.deep_color for _, layer in layers if layer.deep_color is not None]
        if not deep:
            return
        if manifest.get("format_version") == "2.0.0":
            raise ValueError("A document cannot hold CMYK and deep colour layers together")
        mode = deep[0].mode_id
        entries = []
        for page_id, layer in layers:
            pixels = layer.deep_color
            if layer.layer_type == "raster" and pixels is None:
                raise ValueError("A deep colour document cannot contain an 8-bit raster payload")
            if pixels is None:
                continue
            if layer.layer_type != "raster" or pixels.mode_id != mode:
                raise ValueError("Deep colour layers must be raster layers of one mode")
            if layer.image.shape[:2] != (pixels.height, pixels.width):
                raise ValueError("Deep colour and display dimensions differ")
            entry = dict(
                page_id=page_id, layer_id=layer.id, width=pixels.width, height=pixels.height
            )
            bounds = pixels.content_bounds()
            if bounds is not None:
                entry["content"] = cls._write_content(folder, page_id, layer.id, pixels, bounds)
            entries.append(entry)
        manifest["format_version"] = FORMAT_VERSION
        manifest["deep_color"] = dict(mode=mode, layers=entries)
        cls.validate(manifest)

    @staticmethod
    def _write_content(
        folder: Path,
        page_id: str,
        layer_id: str,
        pixels: DeepColorPixels,
        bounds: tuple[int, int, int, int],
    ) -> dict[str, Any]:
        x, y, width, height = bounds
        values = pixels.read(x, y, width, height)
        planes = []
        for index, channel in enumerate(_CHANNELS):
            member = _member(page_id, layer_id, channel)
            output = folder / member
            output.parent.mkdir(parents=True, exist_ok=True)
            payload = NativeCmykPlaneCodec.encode(values[:, :, index])
            output.write_bytes(payload)
            planes.append(
                dict(channel=channel, member=member, sha256=hashlib.sha256(payload).hexdigest())
            )
        return dict(x=x, y=y, width=width, height=height, planes=planes)

    @staticmethod
    def validate(manifest: dict[str, Any]) -> None:
        schema = DeepColorManifestSchema.load()
        try:
            jsonschema.Draft202012Validator(schema).validate(manifest)
        except jsonschema.ValidationError as exc:
            raise ValueError(f"Deep colour manifest is invalid: {exc.message}") from exc

    @classmethod
    def common_manifest(cls, manifest: dict[str, Any]) -> dict[str, Any]:
        """The manifest as the v1 validator knows it."""
        if manifest.get("format_version") != FORMAT_VERSION:
            return manifest
        cls.validate(manifest)
        result = dict(manifest)
        result.pop("deep_color")
        result["format_version"] = "1.3.0"
        return result

    @classmethod
    def attach(cls, owner: Any, archive: Any, manifest: dict[str, Any], pages: Any) -> None:
        """Give every raster layer of `pages` its 16-bit pixels; a missing one is an error."""
        if manifest.get("format_version") != FORMAT_VERSION:
            return
        cls.validate(manifest)
        section = manifest["deep_color"]
        pixel_format = format_of_mode(section["mode"])
        listed = list(_layers(pages))
        layers = {(page_id, layer.id): layer for page_id, layer in listed}
        if len(layers) != len(listed):
            raise ValueError("Deep colour page/layer identifiers are not unique")
        seen: set[tuple[str, str]] = set()
        members: set[str] = set()
        page_ids = {page.id for page in pages}
        for entry in section["layers"]:
            key = (entry["page_id"], entry["layer_id"])
            if key in seen:
                raise ValueError("Duplicate deep colour layer descriptor")
            seen.add(key)
            if key[0] not in page_ids:
                continue  # Loading one page: the other pages stay encoded.
            layer = layers.get(key)
            if layer is None or layer.layer_type != "raster":
                raise ValueError("Deep colour descriptor does not identify a raster layer")
            width, height = entry["width"], entry["height"]
            if layer.image.shape[:2] != (height, width):
                raise ValueError("Deep colour and display dimensions differ")
            content = entry.get("content")
            if content is None:
                layer.deep_color = DeepColorPixels.transparent(pixel_format, width, height)
                continue
            layer.deep_color = cls._read_content(owner, archive, key, entry, content, members)
        if any(layer.layer_type == "raster" and layer.deep_color is None for _, layer in listed):
            raise ValueError("A deep colour raster payload is missing")

    @staticmethod
    def _read_content(
        owner: Any,
        archive: Any,
        key: tuple[str, str],
        entry: dict[str, Any],
        content: dict[str, Any],
        members: set[str],
    ) -> DeepColorPixels:
        x, y, width, height = (content[name] for name in ("x", "y", "width", "height"))
        if x + width > entry["width"] or y + height > entry["height"]:
            raise ValueError("Deep colour content lies outside its layer")
        decoded_bytes = width * height * len(_CHANNELS) * (_BITS // 8)
        owner._record_document_decode_budget("deep colour", decoded_bytes)
        planes = {}
        for plane in content["planes"]:
            channel, member = plane["channel"], plane["member"]
            if member != _member(key[0], key[1], channel) or channel in planes or member in members:
                raise ValueError("Deep colour plane path/order is inconsistent")
            members.add(member)
            try:
                info = archive.getinfo(member)
            except KeyError as exc:
                raise ValueError("Deep colour plane is missing from the archive") from exc
            if info.file_size > owner._MAX_LAYER_IMAGE_BYTES:
                raise ValueError("Encoded deep colour plane exceeds its budget")
            header = read_zip_prefix(archive, info, 33)
            if len(header) < 33 or header[24] != _BITS or header[25] != 0:
                raise ValueError("Deep colour PNG sample format mismatch")
            planes[channel] = NativeCmykPlaneCodec.decode(
                read_zip_member(archive, info, max_bytes=owner._MAX_LAYER_IMAGE_BYTES),
                width=width,
                height=height,
                bits=_BITS,
                digest=plane["sha256"],
            )
        values = np.stack([planes[channel] for channel in _CHANNELS], axis=2)
        return DeepColorPixels.from_array(
            values, width=entry["width"], height=entry["height"], origin=(x, y)
        )
