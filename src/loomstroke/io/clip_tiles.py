"""Decode the stored 256px raster tiles of a CLIP offscreen.

Reference measurements: https://github.com/wamsoft/clipparse/blob/master/docs/CLIP_FORMAT.md
"""

from __future__ import annotations

import sqlite3
import struct
import zlib
from dataclasses import dataclass
from typing import Protocol

import numpy as np

_TILE = 256
_PLANE_BYTES = _TILE * _TILE
_MAX_ATTRIBUTE = 2 * 1024 * 1024
_MAX_COMPRESSED_TILE = 1024 * 1024
_MAX_PIXELS = 128_000_000
_EXTERNAL_HEADER = struct.Struct(">Q40sQ")
_BEGIN = struct.pack(">I", 19) + "BlockDataBeginChunk".encode("utf-16be")
_END = struct.pack(">I", 17) + "BlockDataEndChunk".encode("utf-16be")
_BLOCK_HEADER = struct.Struct(">5I")
_MIN_RECORD = 4 + len(_BEGIN) + _BLOCK_HEADER.size + len(_END)
_FOOTERS = ("BlockStatus", "BlockCheckSum")


class ClipPlaneUnsupported(ValueError):
    """The offscreen has no decodable raster cache or uses another format."""


class _ClipInput(Protocol):
    db: sqlite3.Connection
    external_chunks: dict[int, tuple[int, int]]

    def read_at(self, offset: int, length: int) -> bytes: ...


@dataclass(frozen=True)
class _Plane:
    width: int
    height: int
    columns: int
    channels: int
    background: bytes
    blocks: tuple[int, ...]

    @property
    def raw_tile_bytes(self) -> int:
        return _PLANE_BYTES * (self.channels + 1)


def _section(attribute: bytes, start: int, size: int, name: str) -> bytes:
    signature = struct.pack(">I", len(name)) + name.encode("utf-16be")
    end = start + size
    if size < len(signature) or end > len(attribute) or not attribute.startswith(signature, start):
        raise ValueError("Invalid CLIP raster attributes")
    return attribute[start + len(signature) : end]


def _attribute_header(attribute: bytes) -> tuple[int, int, int, int]:
    if len(attribute) < 16:
        raise ValueError("Invalid CLIP raster attributes")
    base, parameters_size, color_size, blocks_size = struct.unpack_from(">4I", attribute)
    if base != 16 or base + parameters_size + color_size + blocks_size != len(attribute):
        raise ValueError("Invalid CLIP raster attribute lengths")
    return base, parameters_size, color_size, blocks_size


def _dimensions(parameters: bytes, max_pixels: int) -> tuple[int, int]:
    if len(parameters) < 8:
        raise ValueError("Truncated CLIP raster attributes")
    width, height = struct.unpack_from(">2I", parameters)
    if not (width and height and width * height <= max_pixels):
        raise ValueError("CLIP raster dimensions exceed the import budget")
    return width, height


def _attributes(attribute: bytes, max_pixels: int, *, mask: bool) -> _Plane:
    base, parameters_size, color_size, blocks_size = _attribute_header(attribute)
    parameters = _section(attribute, base, parameters_size, "Parameter")
    width, height = _dimensions(parameters, max_pixels)
    color_offset = base + parameters_size
    color = _section(attribute, color_offset, color_size, "InitColor")
    blocks = _section(attribute, color_offset + color_size, blocks_size, "BlockSize")
    if len(parameters) < 32 or len(color) < 20 or len(blocks) < 12:
        raise ValueError("Truncated CLIP raster attributes")
    cols, rows, order, alpha, channels, depth = struct.unpack_from(">6I", parameters, 8)
    mode = (order, alpha, channels, depth)
    accepted = {(1, 1, 0, 1)} if mask else {(33, 1, 4, 5), (17, 1, 1, 2)}
    if mode not in accepted:
        raise ClipPlaneUnsupported("This CLIP raster encoding is not supported")
    if cols != (width + _TILE - 1) // _TILE or rows != (height + _TILE - 1) // _TILE:
        raise ValueError("Invalid CLIP raster tile grid")
    marker, count, _ = struct.unpack_from(">3I", blocks)
    if marker != 12 or count != cols * rows or len(blocks) != 12 + 4 * count:
        raise ValueError("Invalid CLIP raster tile table")
    sizes = struct.unpack_from(f">{count}I", blocks, 12)
    if any(size < _MIN_RECORD for size in sizes):
        raise ValueError("Invalid CLIP raster tile size")
    color_marker, has_color, packed, extra, _ = struct.unpack_from(">5I", color)
    if color_marker != 20 or has_color not in (0, 1) or len(color) != 20 + extra * 4:
        raise ValueError("Invalid CLIP raster initialization")
    background = packed.to_bytes(4, "big") if has_color else bytes(4)
    return _Plane(width, height, cols, channels, background, sizes)


def _raster_record(
    clip: _ClipInput, offset: int, length: int, index: int, plane: _Plane
) -> bytes | None:
    fixed = 4 + len(_BEGIN) + _BLOCK_HEADER.size
    header = clip.read_at(offset, fixed)
    if header[4 : 4 + len(_BEGIN)] != _BEGIN or int.from_bytes(header[:4], "big") != length:
        raise ValueError("Invalid CLIP raster tile header")
    tile, raw_size, width, height, filled = _BLOCK_HEADER.unpack_from(header, 4 + len(_BEGIN))
    if (tile, raw_size, width, height) != (index, plane.raw_tile_bytes, _TILE, _TILE):
        raise ValueError("Invalid CLIP raster tile geometry")
    if clip.read_at(offset + length - len(_END), len(_END)) != _END:
        raise ValueError("Invalid CLIP raster tile end")
    if filled == 0 and length == _MIN_RECORD:
        return None
    if filled != 1 or length <= _MIN_RECORD + 8:
        raise ValueError("Invalid CLIP raster tile content")
    size_fields = clip.read_at(offset + fixed, 8)
    section_size = int.from_bytes(size_fields[:4], "big")
    compressed = int.from_bytes(size_fields[4:], "little")
    if (
        section_size != compressed + 4
        or length != _MIN_RECORD + 8 + compressed
        or compressed > _MAX_COMPRESSED_TILE
    ):
        raise ValueError("Invalid compressed CLIP raster tile size")
    try:
        inflater = zlib.decompressobj()
        raw = inflater.decompress(clip.read_at(offset + fixed + 8, compressed), raw_size + 1)
    except zlib.error as exc:
        raise ValueError("Invalid compressed CLIP raster tile") from exc
    if len(raw) != raw_size or not inflater.eof or inflater.unused_data:
        raise ValueError("Invalid decompressed CLIP raster tile size")
    return raw


def _paste(output: np.ndarray, plane: _Plane, index: int, raw: bytes) -> None:
    y, x = (value * _TILE for value in divmod(index, plane.columns))
    region = output[y : y + _TILE, x : x + _TILE]
    height, width = region.shape[:2]
    alpha = np.frombuffer(raw, np.uint8, _PLANE_BYTES).reshape(_TILE, _TILE)
    if plane.channels == 0:
        region[:] = alpha[:height, :width]
        return
    if plane.channels == 1:
        gray = np.frombuffer(raw, np.uint8, _PLANE_BYTES, _PLANE_BYTES).reshape(_TILE, _TILE)
        region[..., :3] = gray[:height, :width, None]
    else:
        bgra = np.frombuffer(raw, np.uint8, offset=_PLANE_BYTES).reshape(_TILE, _TILE, 4)
        region[..., :3] = bgra[:height, :width, 2::-1]
    region[..., 3] = alpha[:height, :width]


def _validate_footers(clip: _ClipInput, position: int, end: int, count: int) -> None:
    for name in _FOOTERS:
        if position == end:
            return
        header = (
            struct.pack(">I", len(name))
            + name.encode("utf-16be")
            + struct.pack(">3I", 12, count, 4)
        )
        if position + len(header) + 4 * count > end:
            raise ValueError("Truncated CLIP raster footer")
        if clip.read_at(position, len(header)) != header:
            raise ValueError("Invalid CLIP raster footer")
        position += len(header) + 4 * count
    if position != end:
        raise ValueError("Unexpected CLIP raster data")


def _decode_external(clip: _ClipInput, plane: _Plane, external_id: str, output: np.ndarray) -> None:
    result = clip.db.execute(
        "SELECT Offset FROM ExternalChunk WHERE ExternalID = ? LIMIT 2", (external_id,)
    ).fetchall()
    if not result:
        if any(size != _MIN_RECORD for size in plane.blocks):
            raise ClipPlaneUnsupported("This CLIP layer does not contain its raster cache")
        return
    if len(result) != 1 or result[0][0] not in clip.external_chunks:
        raise ValueError("Invalid CLIP raster chunk reference")
    offset, length = clip.external_chunks[result[0][0]]
    if length < _EXTERNAL_HEADER.size:
        raise ValueError("Truncated CLIP raster chunk")
    name_length, name, data_length = _EXTERNAL_HEADER.unpack(
        clip.read_at(offset, _EXTERNAL_HEADER.size)
    )
    if (
        name_length != len(name)
        or name != external_id.encode("ascii")
        or data_length != length - _EXTERNAL_HEADER.size
        or sum(plane.blocks) > data_length
    ):
        raise ValueError("Invalid CLIP raster chunk")
    cursor = offset + _EXTERNAL_HEADER.size
    for index, size in enumerate(plane.blocks):
        raw = _raster_record(clip, cursor, size, index, plane)
        if raw is not None:
            _paste(output, plane, index, raw)
        cursor += size
    _validate_footers(clip, cursor, offset + length, len(plane.blocks))


def _offscreen_metadata(clip: _ClipInput, offscreen_id: int) -> tuple[bytes, bytes | str | None]:
    rows = clip.db.execute(
        "SELECT CASE WHEN length(Attribute) <= ? THEN Attribute END, "
        "CASE WHEN length(BlockData) = 40 THEN BlockData END "
        "FROM Offscreen WHERE MainId = ? LIMIT 2",
        (_MAX_ATTRIBUTE, offscreen_id),
    ).fetchall()
    if len(rows) != 1 or not isinstance(rows[0][0], bytes):
        raise ValueError("Invalid CLIP raster metadata")
    return rows[0][0], rows[0][1]


def read_clip_plane_size(clip: _ClipInput, offscreen_id: int) -> tuple[int, int]:
    """Read pixel dimensions without requiring a supported color mode or cached tiles."""
    attribute, _key = _offscreen_metadata(clip, offscreen_id)
    base, parameters_size, _color_size, _blocks_size = _attribute_header(attribute)
    return _dimensions(_section(attribute, base, parameters_size, "Parameter"), _MAX_PIXELS)


def read_clip_plane(
    clip: _ClipInput, offscreen_id: int, *, max_pixels: int, mask: bool = False
) -> tuple[np.ndarray, int]:
    """Read straight RGBA or grayscale coverage and the default coverage."""
    attribute, key = _offscreen_metadata(clip, offscreen_id)
    plane = _attributes(attribute, max_pixels, mask=mask)
    shape = (plane.height, plane.width) if mask else (plane.height, plane.width, 4)
    output = np.empty(shape, np.uint8)
    output[:] = plane.background[0] if mask else tuple(plane.background)
    if isinstance(key, bytes):
        try:
            key = key.decode("ascii")
        except UnicodeDecodeError as exc:
            raise ValueError("Invalid CLIP raster chunk name") from exc
    if key is not None:
        if not isinstance(key, str):
            raise ValueError("Invalid CLIP raster chunk name")
        _decode_external(clip, plane, key, output)
    elif any(size != _MIN_RECORD for size in plane.blocks):
        raise ClipPlaneUnsupported("This CLIP layer does not contain its raster cache")
    return output, plane.background[0 if mask else 3]
