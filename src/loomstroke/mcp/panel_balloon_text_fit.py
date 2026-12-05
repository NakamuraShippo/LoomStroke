"""Balloon text sizing for MCP edits, on top of the Comic tools' canvas-layout measurement."""

from __future__ import annotations

from typing import Any

from loomstroke.plugins.comic_tools.model import BalloonRecord
from loomstroke.plugins.comic_tools.text_fit_measurement import (
    max_text_run,
    payload_block,
    payload_fits,
)
from loomstroke.plugins.comic_tools.text_frames import (
    TextBlockSize,
    autosize_body_rect,
    build_balloon_text_object,
)
from loomstroke.plugins.comic_tools.text_update import apply_balloon_text_properties
from loomstroke.plugins.text_tool.editing_metadata import replace_edited_text

DEFAULT_EMPTY_BODY = (220.0, 150.0)


def _probe_object(
    text: str, *, font_size_pt: float, vertical: bool, vertical_flow: str, font_family: str
):
    probe = BalloonRecord("probe", text_object_id="probe-text")
    return build_balloon_text_object(
        probe,
        text,
        vertical=vertical,
        font_size_pt=font_size_pt,
        vertical_flow=vertical_flow,
        font_family=font_family,
    )


def new_text_block(
    text: str,
    *,
    font_size_pt: float,
    vertical: bool,
    vertical_flow: str,
    font_family: str = "",
    max_run: float | None = None,
) -> TextBlockSize | None:
    """Measured block for a balloon about to be created; None for empty text."""

    if not text:
        return None
    obj = _probe_object(
        text,
        font_size_pt=font_size_pt,
        vertical=vertical,
        vertical_flow=vertical_flow,
        font_family=font_family,
    )
    return payload_block(obj.meta["text_tool"], max_run=max_run)


def new_text_fits(
    text: str,
    body_rect,
    kind: str,
    *,
    font_size_pt: float,
    vertical: bool,
    vertical_flow: str,
    font_family: str = "",
    padding_px: float = BalloonRecord.padding_px,
) -> bool:
    if not text:
        return True
    obj = _probe_object(
        text,
        font_size_pt=font_size_pt,
        vertical=vertical,
        vertical_flow=vertical_flow,
        font_family=font_family,
    )
    record = BalloonRecord("probe", kind=kind, body_rect=tuple(body_rect), padding_px=padding_px)
    return payload_fits(obj.meta["text_tool"], record)


def edited_object(text_object, text: str | None, property_changes: dict[str, Any]):
    """The existing text object as it will be after this edit (formatting preserved)."""

    edited = text_object if text is None else replace_edited_text(text_object, text)
    return apply_balloon_text_properties(edited, property_changes)


def auto_body_size(
    kind: str, block: TextBlockSize | None, *, padding_px: float = BalloonRecord.padding_px
) -> tuple[float, float]:
    """The body size the controller's auto-size produces for a measured block."""

    if block is None:
        return DEFAULT_EMPTY_BODY
    return fitted_body_rect(BalloonRecord("probe", kind=kind, padding_px=padding_px), block)[2:]


def fitted_body_rect(record: BalloonRecord, block: TextBlockSize):
    """`record`'s body re-fitted to a measured block around the same centre."""

    return autosize_body_rect(record, "", font_size_pt=20.0, vertical=True, measured_block=block)


__all__ = [
    "DEFAULT_EMPTY_BODY",
    "auto_body_size",
    "edited_object",
    "fitted_body_rect",
    "max_text_run",
    "new_text_block",
    "new_text_fits",
    "payload_block",
    "payload_fits",
]
