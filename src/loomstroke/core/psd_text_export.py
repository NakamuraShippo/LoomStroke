"""Capture the supported native text subset for layered PSD/PSB export."""

from __future__ import annotations

import math
from typing import Any

import numpy as np
from PySide6.QtGui import QFont, QFontDatabase, QFontInfo, QFontMetricsF, QRawFont

from loomstroke.io.psd_point_text import PsdPointText

from .comic_panels.membership import PART_KEY
from .comic_panels.vector_page_basis import BASIS_KEY
from .psd_text_font import has_glyphs, postscript_name
from .vector_text_render_service import VectorTextRenderService as TextRenderer


def _text_context(canvas: Any, layer: Any):
    if (
        len(layer.vector_objects) != 1
        or layer.layer_mask is not None
        or (getattr(layer, "metadata", None) or {}).get(PART_KEY, {}).get(BASIS_KEY)
        or getattr(canvas, "_vector_preview", None) is not None
    ):
        return None
    obj = layer.vector_objects[0]
    payload = TextRenderer.extract_text_payload(obj)
    if (
        payload is None
        or TextRenderer.text_mode_from_payload(payload) != "point"
        or payload.get("visual_flip_h")
        or payload.get("visual_flip_v")
    ):
        return None
    return TextRenderer.text_object_render_context(
        payload=payload,
        bounds=None,
        selection=None,
        object_id=obj.id,
        layer_id=layer.id,
        is_preview_object=False,
    )


def _simple_point_text(ctx: Any) -> bool:
    return bool(
        ctx.content.strip()
        and all(character.isprintable() for character in ctx.content)
        and ctx.align == "left"
        and not ctx.vertical
        and ctx.wrap_mode == "none"
        and ctx.rotation_deg == 0
        and ctx.tracking == 0
        and not ctx.tracking_runs
        and not ctx.typography_payload
        and ctx.color.alpha() == 255
        and not (ctx.font.underline() or ctx.font.strikeOut())
    )


def _pixel_bounds(rgba: np.ndarray) -> tuple[int, int, int, int] | None:
    alpha = rgba[:, :, 3]
    rows = np.flatnonzero(alpha.any(axis=1))
    columns = np.flatnonzero(alpha.any(axis=0))
    if not rows.size or not columns.size:
        return None
    return int(columns[0]), int(rows[0]), int(columns[-1] + 1), int(rows[-1] + 1)


def capture_point_text(
    canvas: Any, layer: Any, rgba: np.ndarray, offset: tuple[int, int] = (0, 0)
) -> tuple[PsdPointText, np.ndarray, tuple[int, int]] | None:
    """Return edit data, cropped original pixels, and their canvas offset."""
    context = _text_context(canvas, layer)
    if context is None or not _simple_point_text(context):
        return None
    info = QFontInfo(context.font)
    if (
        not info.family()
        or info.pixelSize() <= 0
        or not QFontDatabase.hasFamily(context.font.family())
    ):
        return None
    raw_font = QRawFont.fromFont(context.font)
    if (
        not raw_font.isValid()
        or not has_glyphs(raw_font, context.content)
        or raw_font.weight() != info.weight()
        or (raw_font.style() != QFont.Style.StyleNormal) != info.italic()
    ):
        return None
    name = postscript_name(bytes(raw_font.fontTable("name")))
    pixel_bounds = _pixel_bounds(rgba)
    if name is None or pixel_bounds is None:
        return None
    x0, y0, x1, y1 = pixel_bounds
    dx, dy = offset
    x, y, right, bottom = context.draw_rect
    x, y, _, _ = TextRenderer.text_padded_rect(x, y, right - x, bottom - y, context.padding)
    metrics = QFontMetricsF(context.font)
    origin_x, baseline = x + 1.0, y + metrics.ascent() + 2.0
    if not math.isfinite(origin_x) or not math.isfinite(baseline):
        return None
    text = PsdPointText(
        content=context.content,
        postscript_name=name,
        font_size_px=raw_font.pixelSize(),
        color=context.color.getRgb(),
        origin=(origin_x + dx, baseline + dy),
        bounds=(
            0.0,
            -metrics.ascent(),
            metrics.horizontalAdvance(context.content),
            metrics.descent(),
        ),
        glyph_bounds=(x0 - origin_x, y0 - baseline, x1 - origin_x, y1 - baseline),
        east_asian=raw_font.supportsCharacter(ord("日")),
        postscript_outlines=bool(raw_font.fontTable("CFF ") or raw_font.fontTable("CFF2")),
    )
    return text, rgba[y0:y1, x0:x1].copy(), (x0 + dx, y0 + dy)
