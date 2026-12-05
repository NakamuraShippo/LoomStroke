"""Measure balloon text with the canvas's own line layout.

`estimate_text_block_size` counts characters at one pixel per point. The canvas draws
text larger than that (20pt is about 27px on a 36px pitch) and skips whole columns that
do not fit their frame, so a body sized from the estimate clips or hides its text. These
helpers ask the same line geometry the painter uses. They read fonts through Qt and so
need a QGuiApplication; callers fall back to the estimate without one.
"""

from __future__ import annotations

from typing import Any

from PySide6.QtGui import QFontMetricsF, QGuiApplication

from loomstroke.core.japanese_text.typography import has_typography
from loomstroke.core.japanese_text.typography_layout import build_japanese_layout
from loomstroke.core.text_line_geometry import horizontal_line_geometry, vertical_line_geometry
from loomstroke.core.vector_text_layout import TextLayoutCalculator
from loomstroke.core.vector_text_render_service import VectorTextRenderService

from .model import BalloonRecord
from .text_frames import TextBlockSize, balloon_text_rect

# A column or line holds at most this many character steps before wrapping.
WRAP_STEPS = 14
_SLACK_PX = 0.5
_GROW_PX = 2.0
_MAX_GROW_STEPS = 64


def _context(payload: dict[str, Any]):
    return VectorTextRenderService.text_object_render_context(
        payload=payload,
        bounds=(0.0, 0.0, 1.0, 1.0),
        selection=None,
        object_id="",
        layer_id="",
        is_preview_object=False,
    )


def _plain_lines(context, metrics, frame):
    x, y, w, h = VectorTextRenderService.text_padded_rect(*frame, context.padding)
    if context.vertical:
        lines = vertical_line_geometry(
            context.content,
            metrics,
            x=x,
            y=y,
            w=w,
            h=h,
            align=context.align,
            vertical_flow=context.vertical_flow,
            line_height=context.line_height,
            tracking=context.tracking,
            tracking_runs=context.tracking_runs,
            line_height_runs=context.line_height_runs,
            wrap_mode=context.wrap_mode,
        )
    else:
        lines = horizontal_line_geometry(
            context.content,
            metrics,
            font=context.font,
            x=x,
            y=y,
            w=w,
            align=context.align,
            line_height=context.line_height,
            tracking=context.tracking,
            tracking_runs=context.tracking_runs,
            line_height_runs=context.line_height_runs,
            wrap_mode=context.wrap_mode,
            cursor_offsets=False,
        )
    return lines, (x, y, w, h)


def _plain_fits(context, metrics, frame) -> bool:
    """Mirror the painter: it stops at the first column or line outside the frame."""

    lines, (x, y, w, h) = _plain_lines(context, metrics, frame)
    if context.vertical:
        for line in lines:
            # The painter's own cut-off, plus room for the glyph drawn to the right of
            # its origin (a right-to-left first column starts exactly one ascent in).
            if line.x < x + 1.0 or line.x > x + w - 2.0:
                return False
            if line.x + metrics.ascent() > x + w + _SLACK_PX:
                return False
            for index, _ in line.clusters or ((0, 1),):
                if line.baseline + line.offsets[index] + metrics.descent() > y + h + _SLACK_PX:
                    return False
        return True
    for line in lines:
        if line.baseline > y + h - 2.0 or line.extent > w - 2.0 + _SLACK_PX:
            return False
    return True


def _plain_block(context, metrics, max_run: float | None) -> TextBlockSize:
    """Smallest frame, wrapped at WRAP_STEPS, in which the painter draws every glyph.

    `max_run` caps the column height (line width for horizontal text) so the text wraps
    into more columns instead of outgrowing the space it has. One glyph always fits.
    """

    hard_lines = context.content.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    ascent, descent = metrics.ascent(), metrics.descent()
    column_step = max(metrics.height(), metrics.horizontalAdvance("M")) * context.line_height
    line_step = metrics.lineSpacing() * context.line_height
    # `run` is the wrapping direction (column height or line width); start from the
    # tightest guess and grow only as far as the painter needs.
    # With wrapping off the painter never breaks a line itself, so a column must hold
    # its whole hard line; capping the run would size the frame for text it cuts off.
    unwrapped = context.wrap_mode == "none"
    if context.vertical:
        steps = max(len(line) for line in hard_lines) or 1
        if not unwrapped:
            steps = min(steps, WRAP_STEPS)
        run = (steps - 1) * (metrics.lineSpacing() + context.tracking) + ascent + descent + 3.0
    else:
        run = max(metrics.horizontalAdvance(line) for line in hard_lines)
        if not unwrapped:
            run = min(run, WRAP_STEPS * metrics.horizontalAdvance("M"))
        run += 3.0
    if max_run is not None and not unwrapped:
        run = max(min(run, max_run), ascent + descent + 3.0)
    width = height = 1.0
    line_count = 1
    for _ in range(_MAX_GROW_STEPS):
        if context.vertical:
            height = run
            line_count = len(_plain_lines(context, metrics, (0.0, 0.0, 1000000.0, run))[0])
            width = ascent + column_step * (line_count - 1) + 3.0
        else:
            width = run
            line_count = len(_plain_lines(context, metrics, (0.0, 0.0, run, 1000000.0))[0])
            height = ascent + line_step * (line_count - 1) + descent + 5.0
        for _ in range(_MAX_GROW_STEPS):
            if _plain_fits(context, metrics, (0.0, 0.0, width, height)):
                return TextBlockSize(width, height, line_count)
            if context.vertical:
                width += _GROW_PX
            else:
                height += _GROW_PX
        run += _GROW_PX
    return TextBlockSize(width, height, line_count)


def _typography_block(payload: dict[str, Any], max_run: float | None) -> TextBlockSize:
    initial = build_japanese_layout(payload)
    limit = max(28.0, initial.em * WRAP_STEPS)
    wrap = TextLayoutCalculator.text_wrap_mode_from_payload(
        payload, text_mode=TextLayoutCalculator.text_mode_from_payload(payload)
    )
    if max_run is not None and wrap != "none":
        limit = max(initial.em, min(limit, max_run))
    vertical = bool(payload.get("vertical", False))
    rect = (0, 0, 1000000.0, limit) if vertical else (0, 0, limit, 1000000.0)
    layout = build_japanese_layout(payload, rect=rect)
    bounds = layout.logical_bounds.united(layout.ink_bounds)
    return TextBlockSize(bounds.width(), bounds.height(), len(layout.lines))


def payload_block(payload: dict[str, Any], *, max_run: float | None = None) -> TextBlockSize:
    if has_typography(payload):
        return _typography_block(payload, max_run)
    context = _context(payload)
    return _plain_block(context, QFontMetricsF(context.font), max_run)


def max_text_run(
    kind: str,
    available: tuple[float, float],
    *,
    vertical: bool,
    padding_px: float = BalloonRecord.padding_px,
) -> float:
    """Longest column (or line) a body of this kind can hold inside `available` space."""

    probe = BalloonRecord(
        "probe", kind=kind, body_rect=(0.0, 0.0, *available), padding_px=padding_px
    )
    frame = balloon_text_rect(probe)
    return frame[3] if vertical else frame[2]


def payload_fits(payload: dict[str, Any], record: BalloonRecord) -> bool:
    """Whether every glyph of this text is drawn inside the balloon's text frame."""

    frame = balloon_text_rect(record)
    if has_typography(payload):
        layout = build_japanese_layout(payload, rect=frame)
        bounds = layout.logical_bounds.united(layout.ink_bounds)
        return bounds.width() <= frame[2] + _SLACK_PX and bounds.height() <= frame[3] + _SLACK_PX
    context = _context(payload)
    if not context.content:
        return True
    return _plain_fits(context, QFontMetricsF(context.font), frame)


def new_text_block(
    text: str, *, vertical: bool, font_size_pt: float, vertical_flow: str = "left", **style: Any
) -> TextBlockSize | None:
    """Measured block for text that has no object yet, laid out with these settings."""

    from .text_frames import build_balloon_text_object  # noqa: PLC0415

    probe = BalloonRecord("probe", text_object_id="probe-text")
    return measured_text_block(
        build_balloon_text_object(
            probe,
            text,
            vertical=vertical,
            font_size_pt=font_size_pt,
            vertical_flow=vertical_flow,
            **style,
        )
    )


def edited_text_block(
    text_object: Any, text: str, props: Any, property_changes: Any
) -> TextBlockSize | None:
    """Measured block of an existing balloon text after an edit, formatting preserved."""

    if text_object is None:
        return new_text_block(
            text,
            vertical=props.vertical,
            font_size_pt=props.font_size_pt,
            vertical_flow=props.vertical_flow,
            word_wrap=props.word_wrap,
            line_height=props.line_height,
            tracking=props.tracking,
            font_family=props.font_family,
            font_style=props.font_style,
        )
    from loomstroke.plugins.text_tool.editing_metadata import replace_edited_text  # noqa: PLC0415

    from .text_update import apply_balloon_text_properties  # noqa: PLC0415

    edited = apply_balloon_text_properties(replace_edited_text(text_object, text), property_changes)
    return measured_text_block(edited)


def measured_text_block(text_object: Any) -> TextBlockSize | None:
    """Measured block of a balloon text object, or None when it cannot be measured.

    None (no Qt application, no text payload, or empty text) tells auto-size to keep its
    character-count estimate.
    """

    payload = (getattr(text_object, "meta", None) or {}).get("text_tool")
    if not payload or QGuiApplication.instance() is None:
        return None
    if not has_typography(payload) and not _context(payload).content:
        return None
    return payload_block(payload)


__all__ = [
    "WRAP_STEPS",
    "edited_text_block",
    "max_text_run",
    "measured_text_block",
    "new_text_block",
    "payload_block",
    "payload_fits",
]
