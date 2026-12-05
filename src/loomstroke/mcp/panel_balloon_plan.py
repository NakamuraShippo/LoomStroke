"""Balloon inputs for the panel edit route: schema, validation, and placement planning.

Pure planning: coordinates are resolved against a panel rect and sizes are measured with
the canvas text layout. Nothing here reads or mutates a canvas.
"""

from __future__ import annotations

import math
from typing import Any

from loomstroke.core.comic_panels.models import PanelFrameError
from loomstroke.plugins.comic_tools.model import BALLOON_KINDS, BalloonRecord

from .panel_balloon_clip import BalloonPanelClip, clamp_rect_to_panel, rect_inside_panel
from .panel_balloon_text_fit import auto_body_size, max_text_run, new_text_block, new_text_fits
from .vector_editing import ID

TEXT_FIT_WARNING = "balloon_text_may_not_fit"
OUTSIDE_PANEL_WARNING = "balloon_extends_outside_panel"

ANCHORS = (
    "top-right",
    "top-left",
    "bottom-right",
    "bottom-left",
    "top",
    "bottom",
    "right",
    "left",
    "center",
)
MAX_BALLOONS_PER_EDIT = 32
MAX_BALLOON_TEXT = 2000
_NUMBER = {"type": "number"}
POINT = {
    "type": "object",
    "required": ["x", "y"],
    "properties": {"x": _NUMBER, "y": _NUMBER},
    "additionalProperties": False,
}
RECT = {
    "type": "object",
    "required": ["x", "y", "width", "height"],
    "properties": {
        "x": _NUMBER,
        "y": _NUMBER,
        "width": {"type": "number", "exclusiveMinimum": 0},
        "height": {"type": "number", "exclusiveMinimum": 0},
    },
    "additionalProperties": False,
}
# Shared by add_balloons items, update_balloon arguments, and compose_page panels.
BALLOON_PROPERTIES: dict[str, Any] = {
    "text": {"type": "string", "maxLength": MAX_BALLOON_TEXT},
    "kind": {"enum": list(BALLOON_KINDS)},
    "center": POINT,
    "bodyRect": RECT,
    "anchor": {"enum": list(ANCHORS)},
    "tailTarget": POINT,
    "tailEnabled": {
        "type": "boolean",
        "description": "Show the tail on shapes that support one. Defaults to true on creation.",
    },
    "space": {
        "enum": ["page", "panel"],
        "default": "page",
        "description": "page: pixels on the page. panel: fractions (0..1) of the panel bounds.",
    },
    "vertical": {"type": "boolean", "default": True},
    "columnFlow": {
        "enum": ["rtl", "ltr"],
        "default": "rtl",
        "description": "Vertical text only: which way columns advance. rtl is Japanese manga.",
    },
    "fontSizePt": {"type": "number", "minimum": 6, "maximum": 200},
    "fontFamily": {"type": "string", "maxLength": 256},
    "paddingPx": {
        "type": "number",
        "minimum": 0,
        "maximum": 512,
        "description": "Uniform padding inside the body text frame, in page pixels.",
    },
    "speaker": {"type": "string", "maxLength": 256},
}
POSITION_KEYS = ("center", "bodyRect", "anchor")
PANEL_MARGIN_RATIO = 0.06
RUN_SAFETY_PX = 6.0
# The text engine names the direction columns advance toward.
COLUMN_FLOWS = {"rtl": "left", "ltr": "right"}
FLOW_NAMES = {flow: name for name, flow in COLUMN_FLOWS.items()}
UPDATE_KEYS = frozenset(BALLOON_PROPERTIES)


def balloon_item_schema(*, with_panel_id: bool) -> dict[str, Any]:
    return {
        "type": "object",
        "required": ["panelId", "text"] if with_panel_id else ["text"],
        "properties": {**({"panelId": ID} if with_panel_id else {}), **BALLOON_PROPERTIES},
        "additionalProperties": False,
    }


BALLOONS_SCHEMA = {
    "type": "array",
    "minItems": 1,
    "maxItems": MAX_BALLOONS_PER_EDIT,
    "items": balloon_item_schema(with_panel_id=True),
}


def position_error(item: dict[str, Any]) -> str:
    if sum(key in item for key in POSITION_KEYS) > 1:
        return "choose one of center, bodyRect, or anchor for a balloon"
    return ""


def balloon_operation_error(operation: dict[str, Any]) -> str:
    action = operation["action"]
    if action == "add_balloons":
        return next(
            (error for item in operation["balloons"] if (error := position_error(item))), ""
        )
    if action == "update_balloon":
        if not (UPDATE_KEYS - {"space"}) & operation.keys():
            return "update_balloon requires at least one change"
        return position_error(operation)
    return ""


# ── geometry ───────────────────────────────────────────────────────────


def resolve_point(value: dict[str, Any], rect, space: str) -> tuple[float, float]:
    x, y = float(value["x"]), float(value["y"])
    if space == "panel":
        return rect[0] + x * rect[2], rect[1] + y * rect[3]
    return x, y


def resolve_rect(value: dict[str, Any], rect, space: str) -> tuple[float, float, float, float]:
    x, y = resolve_point(value, rect, space)
    width, height = float(value["width"]), float(value["height"])
    if space == "panel":
        width, height = width * rect[2], height * rect[3]
    return x, y, width, height


def rects_overlap(a, b) -> bool:
    return a[0] < b[0] + b[2] and b[0] < a[0] + a[2] and a[1] < b[1] + b[3] and b[1] < a[1] + a[3]


def _panel_room(panel_rect) -> tuple[float, float]:
    margin = min(panel_rect[2], panel_rect[3]) * PANEL_MARGIN_RATIO
    return max(1.0, panel_rect[2] - 2 * margin), max(1.0, panel_rect[3] - 2 * margin)


def max_run_in_panel(
    kind: str, panel_rect, vertical: bool, *, padding_px: float = BalloonRecord.padding_px
) -> float:
    """Column height (line width) cap that keeps an auto-sized body inside its panel."""
    # The measured block may end a few pixels past the cap to finish its last glyph.
    return (
        max_text_run(kind, _panel_room(panel_rect), vertical=vertical, padding_px=padding_px)
        - RUN_SAFETY_PX
    )


def anchored_rect(anchor: str, size: tuple[float, float], panel_rect):
    px, py, pw, ph = panel_rect
    margin = min(pw, ph) * PANEL_MARGIN_RATIO
    room = (pw - 2 * margin, ph - 2 * margin)
    if room[0] <= 0 or room[1] <= 0:
        raise PanelFrameError("panel is too small for a balloon")
    # A body measured to exactly fill the room must not count as squeezed.
    resized = size[0] > room[0] + 0.5 or size[1] > room[1] + 0.5
    width, height = (min(size[0], room[0]), min(size[1], room[1])) if resized else size
    x = px + (pw - width) / 2
    y = py + (ph - height) / 2
    if "left" in anchor:
        x = px + margin
    elif "right" in anchor:
        x = px + pw - margin - width
    if "top" in anchor:
        y = py + margin
    elif "bottom" in anchor:
        y = py + ph - margin - height
    return (x, y, width, height), resized


def _tail_toward(body_rect, panel_rect) -> tuple[float, float]:
    """A default tail tip outside the body, pointing at the panel centre."""

    cx, cy = body_rect[0] + body_rect[2] / 2, body_rect[1] + body_rect[3] / 2
    dx = panel_rect[0] + panel_rect[2] / 2 - cx
    dy = panel_rect[1] + panel_rect[3] / 2 - cy
    distance = math.hypot(dx, dy)
    margin = min(panel_rect[2], panel_rect[3]) * 0.08
    if distance < 1.0:
        # The body sits on the panel centre; hang the tail below the body instead.
        return cx, body_rect[1] + body_rect[3] + margin
    # Reach past the body along this direction, whatever the body's proportions.
    reach = min(
        body_rect[2] / 2 / abs(dx / distance) if abs(dx) > 1e-9 else math.inf,
        body_rect[3] / 2 / abs(dy / distance) if abs(dy) > 1e-9 else math.inf,
    )
    return cx + dx / distance * (reach + margin), cy + dy / distance * (reach + margin)


def plan_balloon(item: dict[str, Any], panel_id: str, panel_rect, anchor_index: int, *, clip=None):
    """Resolve one balloon request into controller arguments plus a client-facing summary."""

    error = position_error(item)
    if error:
        raise PanelFrameError(error)
    clip = clip or BalloonPanelClip(panel_rect)
    space = item.get("space", "page")
    kind = item.get("kind", "speech_round")
    text = item["text"]
    vertical = item.get("vertical", True)
    font_size_pt = float(item.get("fontSizePt", 20.0))
    font_family = item.get("fontFamily", "")
    padding_px = float(item.get("paddingPx", BalloonRecord.padding_px))
    tail_enabled = item.get("tailEnabled", True)
    tail_target = (
        resolve_point(item["tailTarget"], panel_rect, space) if "tailTarget" in item else None
    )
    # Measured with the canvas layout, so text placed in one step is not clipped.
    flow = COLUMN_FLOWS[item.get("columnFlow", "rtl")]
    block = new_text_block(
        text,
        font_size_pt=font_size_pt,
        vertical=vertical,
        vertical_flow=flow,
        font_family=font_family,
        # Wrap into more columns rather than outgrow the panel.
        max_run=max_run_in_panel(kind, panel_rect, vertical, padding_px=padding_px),
    )
    body_rect = None
    if "bodyRect" in item:
        body_rect = resolve_rect(item["bodyRect"], panel_rect, space)
        final_rect = body_rect
    else:
        size = auto_body_size(kind, block, padding_px=padding_px)
        resized = False
        if "center" in item:
            cx, cy = resolve_point(item["center"], panel_rect, space)
            final_rect = (cx - size[0] / 2, cy - size[1] / 2, *size)
        else:
            anchor = item.get("anchor", ANCHORS[anchor_index % len(ANCHORS)])
            final_rect, resized = anchored_rect(anchor, size, panel_rect)
        final_rect = clip.clamp(BalloonRecord("probe", kind=kind, body_rect=final_rect))
        if resized:
            body_rect = final_rect
        if tail_target is None:
            tail_target = _tail_toward(final_rect, panel_rect)
    if not all(math.isfinite(value) for value in (*final_rect, *(tail_target or ()))):
        raise PanelFrameError("balloon geometry must be finite")
    if not rects_overlap(final_rect, panel_rect):
        raise PanelFrameError(f"balloon body is outside panel {panel_id}")
    warnings = []
    if body_rect is not None and not new_text_fits(
        text,
        final_rect,
        kind,
        font_size_pt=font_size_pt,
        vertical=vertical,
        vertical_flow=flow,
        font_family=font_family,
        padding_px=padding_px,
    ):
        warnings.append(TEXT_FIT_WARNING)
    if not clip.contains(BalloonRecord("probe", kind=kind, body_rect=final_rect)):
        warnings.append(OUTSIDE_PANEL_WARNING)
    arguments = {
        "center": (final_rect[0] + final_rect[2] / 2, final_rect[1] + final_rect[3] / 2),
        "panel_id": panel_id,
        "kind": kind,
        "text": text,
        "vertical": vertical,
        "body_rect": body_rect,
        "tail_target": tail_target,
        "tail_enabled": tail_enabled,
        "font_size_pt": font_size_pt,
        "font_family": font_family,
        "padding_px": padding_px,
        "speaker": item.get("speaker", ""),
        "text_block": None if body_rect is not None else block,
        "vertical_flow": flow,
    }
    summary = {
        "panelId": panel_id,
        "kind": kind,
        "bodyRect": list(final_rect),
        "tailTarget": list(tail_target) if tail_target and tail_enabled else None,
        "tailEnabled": tail_enabled,
        "vertical": vertical,
        "warnings": warnings,
    }
    return arguments, summary


__all__ = [
    "ANCHORS",
    "BALLOONS_SCHEMA",
    "BALLOON_PROPERTIES",
    "COLUMN_FLOWS",
    "FLOW_NAMES",
    "OUTSIDE_PANEL_WARNING",
    "TEXT_FIT_WARNING",
    "UPDATE_KEYS",
    "anchored_rect",
    "balloon_item_schema",
    "balloon_operation_error",
    "clamp_rect_to_panel",
    "max_run_in_panel",
    "plan_balloon",
    "position_error",
    "rect_inside_panel",
    "rects_overlap",
    "resolve_point",
    "resolve_rect",
]
