"""Translate a simple CLIP text object into its portable point-text fields."""

from __future__ import annotations

import math
import struct
from collections.abc import Mapping
from dataclasses import dataclass

from .psd_point_text import PsdPointText

# The little-endian text field layout was cross-checked with clip_to_psd
# (https://github.com/dobrokot/clip_to_psd) and saved CLIP STUDIO documents.
_FIELD_HEADER = struct.Struct("<II")
_STYLE_RUN = struct.Struct("<iIIBB3HdH")
_ALIGNMENT_RUN = struct.Struct("<iIIBB")
_LINE_SPACING_RUN = struct.Struct("<IiIIHdd")
_ASPECT_RUN = struct.Struct("<iIIdd")
_MAX_ATTRIBUTES = 65_536
_MAX_POSITION = 1_000_000
_MAX_TEXT_LENGTH = 8192
_NO_RUNS = (b"", bytes(4))
_VERTICAL_TEXT = 0x10


@dataclass(frozen=True)
class ClipPointText(PsdPointText):
    """Point text with optional per-character color ranges from CLIP."""

    color_runs: tuple[tuple[int, int, tuple[int, int, int, int] | None], ...] = ()


def read_clip_text(
    row: Mapping[str, object],
    *,
    dpi: float,
    raster_bounds: tuple[int, int, int, int] | None = None,
    balloon_center: tuple[float, float] | None = None,
) -> ClipPointText | None:
    """Read supported point text or defer to saved pixels.

    Optional raster bounds are document-space pixel edges. The returned layout
    and glyph bounds are both relative to the origin.
    The caller validates any attached balloon and supplies its document-space center.
    """
    try:
        return _read_clip_text(row, dpi, raster_bounds, balloon_center)
    except (KeyError, TypeError, ValueError, OverflowError, struct.error):
        return None


def _read_clip_text(
    row: Mapping[str, object],
    dpi: float,
    raster_bounds: tuple[int, int, int, int] | None,
    balloon_center: tuple[float, float] | None,
) -> ClipPointText:
    raw = row.get("TextLayerString")
    if (
        not isinstance(raw, bytes)
        or not 1 <= len(raw) <= _MAX_TEXT_LENGTH * 4
        or row.get("TextLayerAttributesVersion") != 1
        or any(
            row.get(key)
            for key in (
                "TextLayerStringArray",
                "TextLayerAttributesArray",
                "LayerEffectInfo",
                "LayerEffectAttached",
                "LayerLayerMaskMipmap",
            )
        )
    ):
        raise ValueError("Unsupported CLIP text layer")
    content = raw.decode("utf-8")
    if (
        not content.strip()
        or len(content) > _MAX_TEXT_LENGTH
        or not all(character.isprintable() or character in "\r\n" for character in content)
    ):
        raise ValueError("CLIP point text contains unsupported characters")

    fields = _text_fields(row["TextLayerAttributes"])
    # Field 33 has horizontal values 0/1. A saved vertical text object sets 0x10.
    direction = _uint32(fields[33])
    if direction not in (0, 1, _VERTICAL_TEXT):
        raise ValueError("Unsupported CLIP text direction")
    lengths = {len(content), len(content.encode("utf-16-le")) // 2, len(raw)}
    display_name = fields[31].decode("utf-8")
    color = _text_color(fields[34])
    _validate_layout_style(fields, lengths)
    color_runs = _style_colors(
        fields.get(11, b""),
        lengths,
        display_name,
        color,
        color_text=content if balloon_center is None else "",
    )
    font = _postscript_font(fields[57], display_name)
    size = _uint32(fields[32]) * dpi / 7200
    if not 1 <= size <= 1024:
        raise ValueError("CLIP text font size is outside supported bounds")

    source_bounds = _source_bounds(fields, row, balloon_center)
    left, top, right, bottom = raster_bounds or source_bounds
    if not _valid_bounds(left, top, right, bottom):
        raise ValueError("Invalid CLIP glyph bounds")
    source_left, source_top, source_right, source_bottom = source_bounds
    return ClipPointText(
        content=content.replace("\r\n", "\n").replace("\r", "\n"),
        postscript_name=font,
        font_size_px=size,
        color=(*color, 255),
        origin=(float(left), float(bottom)),
        bounds=(
            float(source_left - left),
            float(source_top - bottom),
            float(source_right - left),
            float(source_bottom - bottom),
        ),
        glyph_bounds=(0.0, float(top - bottom), float(right - left), 0.0),
        vertical=direction == _VERTICAL_TEXT,
        line_spacing=_line_spacing(fields.get(13, b""), lengths),
        color_runs=color_runs,
    )


def _text_fields(data: object) -> dict[int, bytes]:
    if not isinstance(data, bytes) or not 1 <= len(data) <= _MAX_ATTRIBUTES:
        raise ValueError("Invalid CLIP text attributes")
    offset = 0
    fields: dict[int, bytes] = {}
    while offset < len(data):
        field, size = _FIELD_HEADER.unpack_from(data, offset)
        offset += _FIELD_HEADER.size
        end = offset + size
        if end > len(data) or field in fields:
            raise ValueError("Invalid CLIP text field")
        fields[field] = data[offset:end]
        offset = end
    return fields


def _validate_layout_style(fields: dict[int, bytes], lengths: set[int]) -> None:
    if _uint32(fields[35]) != 0 or any(
        fields.get(field, b"") not in _NO_RUNS for field in (16, 20)
    ):
        raise ValueError("Unsupported CLIP text settings or decorations")

    alignment = fields.get(12, b"")
    if alignment not in _NO_RUNS:
        if _uint32(alignment[:4]) != 1 or len(alignment) != 4 + _ALIGNMENT_RUN.size:
            raise ValueError("Unsupported CLIP text alignment runs")
        start, length, size, align, _padding = _ALIGNMENT_RUN.unpack_from(alignment, 4)
        if start != 0 or length not in lengths or size != 2 or align != 0:
            raise ValueError("CLIP point text must start at the left or top")

    aspect = fields.get(26, b"")
    if aspect not in _NO_RUNS:
        if _uint32(aspect[:4]) != 1 or len(aspect) != 4 + _ASPECT_RUN.size:
            raise ValueError("Unsupported CLIP text aspect runs")
        start, length, size, width, height = _ASPECT_RUN.unpack_from(aspect, 4)
        if start != 0 or length not in lengths or size != 16 or (width, height) != (100, 100):
            raise ValueError("Scaled CLIP text is not point text")


def _style_colors(
    runs: bytes,
    lengths: set[int],
    font: str,
    default_rgb: tuple[int, int, int],
    *,
    color_text: str,
) -> tuple[tuple[int, int, tuple[int, int, int, int] | None], ...]:
    if runs in _NO_RUNS:
        return ()
    count = _uint32(runs[:4])
    mixed = count > 1
    if not count or (
        mixed
        and (
            count > len(color_text)
            or "\r" in color_text
            or "\n" in color_text
            or any(ord(character) > 0xFFFF for character in color_text)
        )
    ):
        raise ValueError("Unsupported CLIP text style runs")
    offset, cursor = 4, 0
    colors = []
    for _ in range(count):
        start, length, size, style, flags, r, g, b, scale, name_length = _STYLE_RUN.unpack_from(
            runs, offset
        )
        name_offset = offset + _STYLE_RUN.size
        end_offset = offset + 4 + size
        if (
            start != cursor
            or not length
            or end_offset != name_offset + 2 * name_length
            or end_offset > len(runs)
            or style
            or flags & ~3
            or (flags & 2 and scale != 100)
        ):
            raise ValueError("Formatted CLIP text is not point text")
        if name_length and runs[name_offset:end_offset].decode("utf-16-le") != font:
            raise ValueError("CLIP text style changes the font")
        rgb = (round(r / 257), round(g / 257), round(b / 257))
        color = (*rgb, 255) if flags & 1 and rgb != default_rgb else None
        if color is not None and not mixed:
            raise ValueError("CLIP text style changes the default color")
        cursor = start + length
        offset = end_offset
        colors.append((start, cursor, color))
    # A BMP line uses the same indices for code points and UTF-16 units.
    endpoints = {len(color_text)} if mixed else lengths
    if offset != len(runs) or cursor not in endpoints:
        raise ValueError("CLIP text styles do not cover the full string")
    return tuple(colors) if any(color is not None for _, _, color in colors) else ()


def _line_spacing(runs: bytes, lengths: set[int]) -> float:
    if runs in _NO_RUNS:
        return 1.25
    count, start, length, size, unit, _length_pt, percent = _LINE_SPACING_RUN.unpack(runs)
    if (
        count != 1
        or start != 0
        or length not in lengths
        or size != 18
        or unit != 1
        or not 50 <= percent <= 400
    ):
        raise ValueError("Unsupported CLIP text line spacing")
    return float(percent) / 100.0


def _uint32(data: bytes) -> int:
    if len(data) != 4:
        raise ValueError("Invalid CLIP text integer")
    return int.from_bytes(data, "little")


def _text_color(data: bytes) -> tuple[int, int, int]:
    r, g, b = struct.unpack("<3I", data)
    red, green, blue = (round(value * 255 / 0xFFFFFFFF) for value in (r, g, b))
    return red, green, blue


def _postscript_font(data: bytes, display_name: str) -> str:
    count = struct.unpack_from("<H", data)[0]
    if not 1 <= count <= 256:
        raise ValueError("Invalid CLIP text font list")
    offset = 2

    def string() -> str:
        nonlocal offset
        size = struct.unpack_from("<H", data, offset)[0]
        offset += 2
        if not 1 <= size <= 512 or offset + size > len(data):
            raise ValueError("Invalid CLIP text font name")
        result = data[offset : offset + size].decode("utf-8")
        offset += size
        if not result.isprintable() or not result.strip():
            raise ValueError("Invalid CLIP text font name")
        return result

    names: dict[str, str] = {}
    for _ in range(count):
        family, postscript = string(), string()
        if family in names and names[family] != postscript:
            raise ValueError("Ambiguous CLIP text font face")
        names[family] = postscript
    if len(data) - offset not in (0, 4):
        raise ValueError("Invalid CLIP text font list length")
    return names[display_name]


def _valid_bounds(left: float, top: float, right: float, bottom: float) -> bool:
    return (
        left < right
        and top < bottom
        and all(
            math.isfinite(value) and abs(value) <= _MAX_POSITION
            for value in (left, top, right, bottom)
        )
    )


def _source_bounds(
    fields: dict[int, bytes],
    row: Mapping[str, object],
    balloon_center: tuple[float, float] | None,
) -> tuple[float, float, float, float]:
    # Attached text stores box coordinates relative to the verified balloon center.
    if _uint32(fields.get(45, bytes(4))) != int(balloon_center is not None):
        raise ValueError("Unsupported CLIP text position reference")
    horizontal_offset = row.get("LayerOffsetX") or 0
    vertical_offset = row.get("LayerOffsetY") or 0
    if not isinstance(horizontal_offset, int) or not isinstance(vertical_offset, int):
        raise ValueError("Invalid CLIP text layer offset")
    x, y = balloon_center or (horizontal_offset, vertical_offset)
    left, top, right, bottom = struct.unpack("<4i", fields[42])
    bounds = (left + x, top + y, right + x, bottom + y)
    if not _valid_bounds(*bounds):
        raise ValueError("Invalid CLIP text bounding box")

    x0, y0, x1, y1, x2, y2, x3, y3 = struct.unpack("<8i", fields[64])
    if not (x0 < x1 == x2 and x0 == x3 and y0 == y1 < y2 == y3):
        raise ValueError("Rotated or skewed CLIP text is not point text")
    return bounds
