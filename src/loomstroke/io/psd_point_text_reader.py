"""Read the Photoshop point-text records represented by LoomStroke text."""

from __future__ import annotations

import math
from typing import Any

from .psd_color import psd_color_to_srgb
from .psd_point_text import PsdPointText


def _single_run(engine, key: str, length: int):
    run = engine[key]
    entries = run["RunArray"]
    lengths = run["RunLengthArray"]
    if len(entries) != 1 or len(lengths) != 1 or lengths[0].value != length:
        raise ValueError("PSD text uses multiple or incomplete style runs")
    return entries[0]


def _matches(values, defaults) -> bool:
    return all(
        getattr(values.get(key), "value", default) == default for key, default in defaults.items()
    )


def _simple_style(style) -> bool:
    return _matches(
        style,
        {
            "FauxBold": False,
            "FauxItalic": False,
            "HorizontalScale": 1.0,
            "VerticalScale": 1.0,
            "Tracking": 0,
            "Kerning": 0,
            "BaselineShift": 0.0,
            "BaselineDirection": 2,
            "FontBaseline": 0,
            "FontCaps": 0,
            "Tsume": 0.0,
            "DLigatures": False,
            "Ligatures": True,
            "Underline": False,
            "Strikethrough": False,
            "FillFlag": True,
            "StrokeFlag": False,
        },
    )


def _read_point_text(layer: Any) -> PsdPointText:
    from psd_tools.constants import Tag, TextType  # noqa: PLC0415

    record = layer.tagged_blocks.get_data(Tag.TYPE_TOOL_OBJECT_SETTING)
    if (
        record.text_data[b"Ornt"].enum != b"Hrzn"
        or record.warp[b"warpStyle"].enum != b"warpNone"
        or layer.text_type != TextType.POINT
    ):
        raise ValueError("PSD text is not horizontal, unwarped point text")

    xx, xy, yx, yy, x, y = layer.transform
    if (xx, xy, yx, yy) != (1, 0, 0, 1) or not all(
        math.isfinite(position) and abs(position) <= 1_000_000 for position in (x, y)
    ):
        raise ValueError("PSD text uses an unsupported transform")

    content = layer.text
    if (
        not content.strip()
        or len(content) > 8192
        or not all(char.isprintable() for char in content)
    ):
        raise ValueError("PSD text is empty, multiline or contains control characters")
    engine = layer.engine_dict
    if engine["Editor"]["Text"].value != content + "\r":
        raise ValueError("PSD text has inconsistent edit data")
    length = len(content.encode("utf-16-be")) // 2 + 1
    style = _single_run(engine, "StyleRun", length)["StyleSheet"]["StyleSheetData"]
    paragraph = _single_run(engine, "ParagraphRun", length)["ParagraphSheet"]["Properties"]
    if not _simple_style(style) or not _matches(
        paragraph, {"Justification": 0, "FirstLineIndent": 0.0, "StartIndent": 0.0}
    ):
        raise ValueError("PSD text uses unsupported formatting")

    font_set = layer.resource_dict["FontSet"]
    font_index = style["Font"].value
    if not 0 <= font_index < len(font_set):
        raise ValueError("PSD text uses an invalid font reference")
    face = font_set[font_index]
    name = face["Name"].value
    size = float(style["FontSize"].value)
    if not name or not 1.0 <= size <= 1024.0 or not _matches(face, {"Synthetic": 0}):
        raise ValueError("PSD text uses an unsupported font")
    fill = style["FillColor"]
    alpha, red, green, blue = (item.value for item in fill["Values"])
    if (
        fill["Type"].value != 1
        or alpha != 1
        or not all(0 <= value <= 1 for value in (red, green, blue))
    ):
        raise ValueError("PSD text uses an unsupported fill")
    color = psd_color_to_srgb(layer, (round(red * 255), round(green * 255), round(blue * 255)))

    left, top, right, bottom = layer.bbox
    glyph_bounds = (left - x, top - y, right - x, bottom - y)
    return PsdPointText(
        content=content,
        postscript_name=name,
        font_size_px=size,
        color=(*color, 255),
        origin=(x, y),
        bounds=glyph_bounds,
        glyph_bounds=glyph_bounds,
        east_asian=face["Script"].value == 1,
        postscript_outlines=face["FontType"].value == 2,
    )


def read_point_text(layer: Any) -> PsdPointText | None:
    """Keep the existing raster when text data is absent, malformed or unsupported."""
    if getattr(layer, "kind", None) != "type":
        return None
    try:
        return _read_point_text(layer)
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, OverflowError):
        return None
