"""Decode the rectangular frame records verified in Clip Studio Paint 5.1 files."""

from __future__ import annotations

import math
import struct
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .clip_container import ClipContainer


class ClipFrameUnsupported(ValueError):
    """A frame needs a renderer beyond the known rectangular format."""


@dataclass(frozen=True, slots=True)
class FrameRect:
    left: float
    top: float
    right: float
    bottom: float
    radius: float


_FRAME_HEADER_SIZE = 100
_CORNER_SIZE = 88
_FRAME_RECORD_SIZE = _FRAME_HEADER_SIZE + 4 * _CORNER_SIZE
_EXTERNAL_HEADER_SIZE = 56
_MAX_FRAME_RECORDS = 2048
_FRAME_SIGNATURE = (100, 76, 88, 88, 4, 0x1118)
_FRAME_STYLE = struct.pack(">6IdII", 0, 0, 0, 0xFFFFFFFF, 0xFFFFFFFF, 0xFFFFFFFF, 1.0, 1, 1040)
_CORNER_STYLE = struct.pack(">I7f", 3, 1, 1, 0, 0, 1, 1, 1)
_CORNER_FLAGS = struct.pack(">3I", 0, 1, 0)
_EXTERNAL_PREFIX = b"extrnlid"


def read_clip_frame(
    clip: ClipContainer, vector_id: int, *, canvas_id: int, layer_id: int
) -> tuple[FrameRect, ...]:
    """Follow the verified frame folder's vector reference without scanning the file."""
    rows = clip.db.execute(
        """SELECT VectorData FROM main.VectorObjectList
        WHERE MainId = ? AND CanvasId = ? AND LayerId = ? LIMIT 2""",
        (vector_id, canvas_id, layer_id),
    ).fetchall()
    if len(rows) != 1:
        raise ClipFrameUnsupported("CLIP frame has no unique vector record")
    (key,) = rows[0]
    if (
        not isinstance(key, bytes)
        or len(key) != 40
        or not key.startswith(_EXTERNAL_PREFIX)
        or any(value not in b"0123456789ABCDEF" for value in key[8:])
    ):
        raise ClipFrameUnsupported("CLIP frame has an unsupported vector reference")

    offsets = clip.db.execute(
        "SELECT Offset FROM main.ExternalChunk WHERE ExternalID = ? LIMIT 2",
        (key.decode("ascii"),),
    ).fetchall()
    if len(offsets) != 1 or offsets[0][0] not in clip.external_chunks:
        raise ClipFrameUnsupported("CLIP frame vector data is missing")
    start, size = clip.external_chunks[offsets[0][0]]
    if (
        not _EXTERNAL_HEADER_SIZE
        < size
        <= _EXTERNAL_HEADER_SIZE + (_FRAME_RECORD_SIZE * _MAX_FRAME_RECORDS)
    ):
        raise ClipFrameUnsupported("CLIP frame vector data has an unsupported size")
    payload = clip.read_at(start, size)
    id_size, external_key, record_size = struct.unpack_from(">Q40sQ", payload)
    if id_size != 40 or key != external_key or size != _EXTERNAL_HEADER_SIZE + record_size:
        raise ValueError("CLIP frame vector chunk has inconsistent bounds")
    if record_size % _FRAME_RECORD_SIZE:
        raise ClipFrameUnsupported("CLIP frame uses a different vector record format")
    return tuple(
        _read_rectangle(payload[start : start + _FRAME_RECORD_SIZE])
        for start in range(_EXTERNAL_HEADER_SIZE, size, _FRAME_RECORD_SIZE)
    )


def _read_rectangle(record: bytes) -> FrameRect:
    # The fixed prefix and corner flags distinguish the observed closed miter path
    # from rounded, variable-width, and other brush records. Coordinates are the
    # stroke centre; the integer bounds include the entire stroke and padding.
    radius = struct.unpack_from(">d", record, 88)[0]
    if (
        struct.unpack_from(">6I", record) != _FRAME_SIGNATURE
        or record[40:80] != _FRAME_STYLE
        or record[80:84] != record[84:88]
        or not math.isfinite(radius)
        or radius <= 0
        or struct.unpack_from(">I", record, 96)[0] not in (0x221F0150, 0x221FAA0F)
    ):
        raise ClipFrameUnsupported("CLIP frame is not a supported solid rectangular frame")
    corners = tuple(
        record[offset : offset + _CORNER_SIZE]
        for offset in range(_FRAME_HEADER_SIZE, _FRAME_RECORD_SIZE, _CORNER_SIZE)
    )
    points = tuple(struct.unpack_from(">2d", corner) for corner in corners)
    if any(not math.isfinite(value) for point in points for value in point):
        raise ClipFrameUnsupported("CLIP frame has invalid coordinates")
    xs, ys = zip(*points, strict=True)
    left, right, top, bottom = min(xs), max(xs), min(ys), max(ys)
    if (
        len(set(points)) != 4
        or len(set(xs)) != 2
        or len(set(ys)) != 2
        or not 2 * radius < min(right - left, bottom - top)
        or any(
            (x0 == x1) == (y0 == y1)
            for (x0, y0), (x1, y1) in zip(points, points[1:] + points[:1], strict=True)
        )
    ):
        raise ClipFrameUnsupported("CLIP frame has a nonrectangular path")

    for (x, y), corner in zip(points, corners, strict=True):
        _check_corner(corner, radius, x == left, y == top)

    bx0, by0, bx1, by1 = struct.unpack_from(">4i", record, 24)
    if not (
        bx0 <= left - radius < right + radius <= bx1
        and by0 <= top - radius < bottom + radius <= by1
    ):
        raise ValueError("CLIP frame geometry exceeds its stored bounds")
    return FrameRect(left, top, right, bottom, radius)


def _check_corner(corner: bytes, radius: float, left_edge: bool, top_edge: bool) -> None:
    extent, horizontal, vertical = struct.unpack_from(">3f", corner, 64)
    normal = math.sqrt(0.5)
    if (
        corner[32:64] != _CORNER_STYLE
        or corner[76:88] != _CORNER_FLAGS
        or not math.isclose(extent, radius * math.sqrt(2), rel_tol=1e-6)
        or not math.isclose(horizontal, -normal if left_edge else normal, rel_tol=1e-6)
        or not math.isclose(vertical, -normal if top_edge else normal, rel_tol=1e-6)
    ):
        raise ClipFrameUnsupported("CLIP frame has unsupported corner or stroke settings")
