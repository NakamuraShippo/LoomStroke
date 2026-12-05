"""Decode the ellipse and attached tail records verified in Clip Studio Paint 5.1."""

from __future__ import annotations

import math
import struct
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .clip_container import ClipContainer


class ClipBalloonUnsupported(ValueError):
    """A balloon needs its original raster data to retain its appearance."""


_Point = tuple[float, float]


@dataclass(frozen=True, slots=True)
class ClipBalloonTail:
    base: tuple[_Point, _Point]
    tip: _Point
    # For a spline, walk one side from its base to the tip and back along the other.
    curve: tuple[_Point, ...] = ()


@dataclass(frozen=True, slots=True)
class ClipOvalBalloon:
    rect: tuple[float, float, float, float]
    stroke_width: float
    tail: ClipBalloonTail | None = None


_EXTERNAL_HEADER = struct.Struct(">Q40sQ")
_HEADER_SIZE = 100
_POINT_SIZE = 88
_POINT_COUNT = 16
_OVAL_SIZE = _HEADER_SIZE + _POINT_COUNT * _POINT_SIZE
_STRAIGHT_TAIL_SIZE = _HEADER_SIZE + 3 * _POINT_SIZE
_SPLINE_TAIL_SIZE = _HEADER_SIZE + 9 * _POINT_SIZE
_RECORD_SIGNATURE = (_HEADER_SIZE, 76, _POINT_SIZE, _POINT_SIZE, _POINT_COUNT, 0x188)
_STRAIGHT_TAIL_SIGNATURE = (_HEADER_SIZE, 76, _POINT_SIZE, _POINT_SIZE, 3, 0x1118)
_SPLINE_TAIL_SIGNATURE = (_HEADER_SIZE, 76, _POINT_SIZE, _POINT_SIZE, 9, 0x1188)
_OPAQUE_BLACK_AND_WHITE = struct.pack(">6IdI", 0, 0, 0, 0xFFFFFFFF, 0xFFFFFFFF, 0xFFFFFFFF, 1, 0)
_OVAL_BRUSH = 304
_TAIL_STYLE = _OPAQUE_BLACK_AND_WHITE + struct.pack(">3Id", 273, 0, 0, 0)
_POINT_STYLE = struct.pack(">I10f", 0, 1, 1, 0, 0, 1, 1, 1, 0, 0, 0)
_TAIL_POINT_STYLE = struct.pack(">7f", 1, 1, 0, 0, 1, 1, 1)


def read_clip_balloon(
    clip: ClipContainer, vector_id: int, *, canvas_id: int, layer_id: int
) -> ClipOvalBalloon:
    """Resolve one black outline and white fill ellipse, optionally with an attached tail."""
    rows = clip.db.execute(
        """SELECT VectorData FROM main.VectorObjectList
        WHERE MainId = ? AND CanvasId = ? AND LayerId = ? LIMIT 2""",
        (vector_id, canvas_id, layer_id),
    ).fetchall()
    if len(rows) != 1:
        raise ClipBalloonUnsupported("CLIP balloon has no unique vector record")
    (key,) = rows[0]
    if (
        not isinstance(key, bytes)
        or len(key) != 40
        or not key.startswith(b"extrnlid")
        or any(value not in b"0123456789ABCDEF" for value in key[8:])
    ):
        raise ClipBalloonUnsupported("CLIP balloon has an unsupported vector reference")

    offsets = clip.db.execute(
        "SELECT Offset FROM main.ExternalChunk WHERE ExternalID = ? LIMIT 2",
        (key.decode("ascii"),),
    ).fetchall()
    if len(offsets) != 1 or offsets[0][0] not in clip.external_chunks:
        raise ClipBalloonUnsupported("CLIP balloon vector data is missing")
    offset, size = clip.external_chunks[offsets[0][0]]
    record_size = size - _EXTERNAL_HEADER.size
    if record_size - _OVAL_SIZE not in (0, _STRAIGHT_TAIL_SIZE, _SPLINE_TAIL_SIZE):
        raise ClipBalloonUnsupported("CLIP balloon uses a different path format")
    payload = clip.read_at(offset, size)
    if _EXTERNAL_HEADER.unpack_from(payload) != (40, key, record_size):
        raise ClipBalloonUnsupported("CLIP balloon vector chunk has inconsistent bounds")
    first_end = _EXTERNAL_HEADER.size + _OVAL_SIZE
    tail_record = payload[first_end:]
    rect, stroke_width = _read_oval(payload[_EXTERNAL_HEADER.size : first_end])
    tail = _read_tail(tail_record, rect) if tail_record else None
    return ClipOvalBalloon(rect, stroke_width, tail)


def _read_oval(record: bytes) -> tuple[tuple[float, float, float, float], float]:
    radius = struct.unpack_from(">d", record, 88)[0]
    # The copied words change together when CSP saves further edits to the balloon layer.
    brush, first_id, second_id = struct.unpack_from(">3I", record, 76)
    if (
        struct.unpack_from(">6I", record) != _RECORD_SIGNATURE
        or record[40:76] != _OPAQUE_BLACK_AND_WHITE
        or brush != _OVAL_BRUSH
        or first_id == 0
        or first_id != second_id
        or not math.isfinite(radius)
        or radius <= 0
    ):
        raise ClipBalloonUnsupported("CLIP balloon has unsupported fill or stroke settings")

    points = []
    stroke_id = record[96:100]
    for offset in range(_HEADER_SIZE, _OVAL_SIZE, _POINT_SIZE):
        point = record[offset : offset + _POINT_SIZE]
        if point[32:76] != _POINT_STYLE or point[80:88] != stroke_id + b"\0" * 4:
            raise ClipBalloonUnsupported("CLIP balloon has unsupported point settings")
        points.append(struct.unpack_from(">2d", point))

    left, right, top, bottom = points[12][0], points[4][0], points[0][1], points[8][1]
    bx0, by0, bx1, by1 = struct.unpack_from(">4i", record, 24)
    if not (
        bx0 <= left - radius < right + radius <= bx1
        and by0 <= top - radius < bottom + radius <= by1
        and 2 * radius < min(right - left, bottom - top)
    ):
        raise ClipBalloonUnsupported("CLIP balloon geometry exceeds its stored bounds")

    # The tool samples an axis-aligned oval clockwise at 22.5° steps from its top.
    # Validate every sample so rotated and deliberately edited paths stay rasterized.
    rx, ry = (right - left) / 2, (bottom - top) / 2
    cx, cy = left + rx, top + ry
    for index, (x, y) in enumerate(points):
        angle = math.tau * index / _POINT_COUNT
        if not (
            math.isclose(x, cx + rx * math.sin(angle), rel_tol=0, abs_tol=0.001)
            and math.isclose(y, cy - ry * math.cos(angle), rel_tol=0, abs_tol=0.001)
        ):
            raise ClipBalloonUnsupported("CLIP balloon vector is not an axis-aligned ellipse")

    return (left, top, 2 * rx, 2 * ry), 2 * radius


def _read_tail(record: bytes, rect: tuple[float, float, float, float]) -> ClipBalloonTail:
    spline = len(record) == _SPLINE_TAIL_SIZE
    signature = _SPLINE_TAIL_SIGNATURE if spline else _STRAIGHT_TAIL_SIGNATURE
    if struct.unpack_from(">6I", record) != signature or record[40:96] != _TAIL_STYLE:
        raise ClipBalloonUnsupported("CLIP balloon has an unsupported tail style")

    points = []
    suffix = record[96:100] + b"\0" * 4
    bx0, by0, bx1, by1 = struct.unpack_from(">4i", record, 24)
    for index, offset in enumerate(range(_HEADER_SIZE, len(record), _POINT_SIZE)):
        data = record[offset : offset + _POINT_SIZE]
        x, y = struct.unpack_from(">2d", data)
        corner = not spline or index in (0, 4, 8)
        if (
            data[36:64] != _TAIL_POINT_STYLE
            or data[80:88] != suffix
            or not (bx0 <= x <= bx1 and by0 <= y <= by1)
            or not _has_supported_tail_point_style(data, corner=corner)
        ):
            raise ClipBalloonUnsupported("CLIP balloon has invalid tail points")
        points.append((x, y))

    middle = len(points) // 2
    base_a, tip, base_b = points[0], points[middle], points[-1]
    if (
        len(set(points)) != len(points)
        or not _crosses_oval_edge(rect, points, middle)
        or (not spline and not _is_perpendicular_tail(base_a, base_b, tip))
    ):
        raise ClipBalloonUnsupported("CLIP balloon tail is not attached to the ellipse")
    return ClipBalloonTail((base_a, base_b), tip, tuple(points) if spline else ())


def _has_supported_tail_point_style(data: bytes, *, corner: bool) -> bool:
    flags = struct.unpack_from(">I", data, 32)[0]
    radius, nx, ny = struct.unpack_from(">3f", data, 64)
    if not corner:
        return flags == 0 and (radius, nx, ny) == (0, 0, 0)
    return (
        flags == 3
        and math.isfinite(radius)
        and radius > 0
        and math.isclose(math.hypot(nx, ny), 1, rel_tol=1e-5)
    )


def _crosses_oval_edge(
    rect: tuple[float, float, float, float], points: list[_Point], middle: int
) -> bool:
    x, y, width, height = rect
    rx, ry = width / 2, height / 2
    cx, cy = x + rx, y + ry
    radius = [math.hypot((px - cx) / rx, (py - cy) / ry) for px, py in points]
    if not (radius[0] < 1 and radius[-1] < 1 and radius[middle] > 1):
        return False

    # Each side must leave the oval once on its way to the tip. A path that
    # loops in and out cannot use the same simple attachment as a straight tail.
    outside = [value >= 1 for value in radius]
    return outside[: middle + 1] == sorted(outside[: middle + 1]) and outside[middle:] == sorted(
        outside[middle:], reverse=True
    )


def _is_perpendicular_tail(base_a: _Point, base_b: _Point, tip: _Point) -> bool:
    base_dx, base_dy = base_b[0] - base_a[0], base_b[1] - base_a[1]
    tip_dx = tip[0] - (base_a[0] + base_b[0]) / 2
    tip_dy = tip[1] - (base_a[1] + base_b[1]) / 2
    scale = math.hypot(base_dx, base_dy) * math.hypot(tip_dx, tip_dy)
    return scale > 0 and abs(base_dx * tip_dx + base_dy * tip_dy) <= 1e-6 * scale
