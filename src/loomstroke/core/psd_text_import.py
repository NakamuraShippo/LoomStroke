"""Rebuild supported Photoshop text with LoomStroke's native text model."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QFontDatabase, QFontMetricsF, QGuiApplication, QImage, QRawFont

from loomstroke.io.clip_text import ClipPointText
from loomstroke.io.psd_point_text import PsdPointText

from .canvas_layer_model import _Layer
from .japanese_text.grapheme_clusters import grapheme_spans
from .psd_text_font import has_glyphs, postscript_name
from .vector_text_layout import TextLayoutCalculator


def _name_key(name: str) -> str:
    return "".join(char.casefold() for char in name if char.isalnum())


class PsdTextFonts:
    """Reuse font face lookups within a single document import."""

    def __init__(self) -> None:
        self._families: list[str] | None = None
        self._faces: dict[str, tuple[str, str]] = {}
        self._checked: set[str] = set()

    def resolve(self, name: str) -> tuple[str, str] | None:
        key = name.casefold()
        if key in self._faces:
            return self._faces[key]
        if not isinstance(QGuiApplication.instance(), QGuiApplication):
            return None
        if self._families is None:
            self._families = QFontDatabase.families()
        if len(self._checked) == len(self._families):
            return None

        prefix = _name_key(name)
        preferred = sorted(
            self._families, key=lambda family: not prefix.startswith(_name_key(family))
        )
        for family in preferred:
            if family in self._checked:
                continue
            self._checked.add(family)
            for style in QFontDatabase.styles(family):
                raw = QRawFont.fromFont(QFontDatabase.font(family, style, 18))
                face = postscript_name(bytes(raw.fontTable("name"))) if raw.isValid() else None
                if face is not None:
                    self._faces.setdefault(face.casefold(), (family, style))
            if key in self._faces:
                return self._faces[key]
        return None


def _clip_vertical_rect(
    text: PsdPointText, metrics: QFontMetricsF
) -> tuple[float, float, float, float]:
    left, top, right, bottom = text.bounds
    origin_x, origin_y = text.origin
    ref_x, ref_y = TextLayoutCalculator.vertical_reference_center_offset(metrics)
    half_em = text.font_size_px / 2.0
    baseline_x = origin_x + right - half_em - ref_x
    baseline_y = origin_y + top + half_em - ref_y
    lines = text.content.split("\n")
    last_column = baseline_x - (len(lines) - 1) * text.font_size_px * text.line_spacing
    x = min(origin_x + left - 1.0, last_column - 2.0)
    y = baseline_y - metrics.ascent() - 2.0
    w = baseline_x + metrics.ascent() - x
    h = max(
        origin_y + bottom - y + 2.0,
        max(map(len, lines)) * text.font_size_px + metrics.descent() + 4.0,
    )
    return x, y, w, h


def apply_imported_point_text(
    layer: _Layer, text: PsdPointText, fonts: PsdTextFonts, *, align_clip_text: bool = False
) -> None:
    from loomstroke.plugins.text_tool.common import (  # noqa: PLC0415
        TEXT_META_KEY,
        TextToolSettings,
        ensure_text_vector_object,
    )

    face = fonts.resolve(text.postscript_name)
    if face is None:
        return
    family, style = face
    placeholder = QImage(1, 1, QImage.Format.Format_ARGB32_Premultiplied)
    size = text.font_size_px * 72.0 / placeholder.logicalDpiY()
    if not 1.0 <= size <= 512.0:
        return
    font = TextLayoutCalculator.make_text_font(
        {"font_family": family, "font_style": style, "font_size_pt": size}
    )
    raw = QRawFont.fromFont(font)
    if (
        not raw.isValid()
        or abs(raw.pixelSize() - text.font_size_px) > 0.5
        or (postscript_name(bytes(raw.fontTable("name"))) or "").casefold()
        != text.postscript_name.casefold()
        or not has_glyphs(raw, text.content.replace("\n", "") if align_clip_text else text.content)
    ):
        return

    color_runs = text.color_runs if isinstance(text, ClipPointText) else ()
    if color_runs:
        boundaries = {0, *(end for _, end in grapheme_spans(text.content))}
        if any(start not in boundaries or end not in boundaries for start, end, _ in color_runs):
            return

    metrics = QFontMetricsF(font)
    vertical = align_clip_text and text.vertical
    lines = text.content.split("\n")
    area = vertical or (align_clip_text and len(lines) > 1)
    line_height = (
        text.font_size_px
        * text.line_spacing
        / max(metrics.height(), metrics.horizontalAdvance("M"))
        if vertical
        else text.font_size_px * text.line_spacing / metrics.lineSpacing()
    )
    # Adobe may store an integer position with floating-point noise that Qt
    # would otherwise render on the previous pixel.
    baseline_x, baseline_y = (round(value, 8) for value in text.origin)
    if align_clip_text:
        left, top = text.glyph_bounds[:2]
        baseline_x, baseline_y = baseline_x + left, baseline_y + top
        if layer.image is None:
            # CLIP's stored layout box starts at the top of the font metrics.
            baseline_y += metrics.ascent()
        else:
            glyphs = metrics.tightBoundingRect(text.content)
            baseline_x -= glyphs.left()
            baseline_y -= glyphs.top()
    rect = (
        _clip_vertical_rect(text, metrics)
        if vertical
        else (
            baseline_x - 1.0,
            baseline_y - metrics.ascent() - 2.0,
            max(metrics.horizontalAdvance(line) for line in lines) + 2.0,
            metrics.height() + (len(lines) - 1) * metrics.lineSpacing() * line_height + 2.0,
        )
    )
    obj = ensure_text_vector_object(
        object_id=None,
        content=text.content,
        rect=rect,
        settings=TextToolSettings(
            font_family=family,
            font_style=style,
            font_size_pt=size,
            color_rgba=text.color,
            word_wrap=area,
            vertical=vertical,
            vertical_flow="left",
            line_height=line_height,
            tracking=text.font_size_px - metrics.lineSpacing() if vertical else 0.0,
            rotate_half_width=vertical,
        ),
        word_wrap=area,
        wrap_mode_override="none" if area else None,
    )
    if color_runs:
        obj.meta[TEXT_META_KEY]["document"]["runs"] = [
            {
                "start": start,
                "end": end,
                "style_ref": "default",
                **({"color_rgba": list(color)} if color is not None else {}),
            }
            for start, end, color in color_runs
        ]

    # Both vector rendering paths consume the object. Normal image
    # preparation still expects a non-null pixel buffer for every leaf.
    placeholder.fill(Qt.GlobalColor.transparent)
    layer.image = placeholder
    layer.layer_type = "vector"
    layer.vector_kind = "text"
    layer.vector_objects = [obj]
    layer.offset_x = layer.offset_y = 0
