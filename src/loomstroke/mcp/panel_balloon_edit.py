"""Native balloon create/update/delete commands and read-back for the panel edit route.

Builds commands from the Comic controller's existing balloon planners. Nothing here
mutates the canvas; callers apply the returned command through the confirmed changeset
route. Input schema and placement planning live in panel_balloon_plan.
"""

from __future__ import annotations

import math
from dataclasses import replace
from typing import Any

from loomstroke.core.comic_panels.edit_draft import PanelEditCommand
from loomstroke.core.comic_panels.metadata import read_frame_layer
from loomstroke.core.comic_panels.models import PanelFrameError
from loomstroke.plugins.comic_tools.balloon_layer_units import unit_layer_id
from loomstroke.plugins.comic_tools.model import BalloonRecord
from loomstroke.plugins.comic_tools.panel_edit_gate import require_editable_parts
from loomstroke.plugins.comic_tools.panel_source_guard import source_guard
from loomstroke.plugins.comic_tools.service import text_props_from_object

from .panel_balloon_clip import BalloonPanelClip
from .panel_balloon_plan import (
    ANCHORS,
    BALLOON_PROPERTIES,
    BALLOONS_SCHEMA,
    COLUMN_FLOWS,
    FLOW_NAMES,
    OUTSIDE_PANEL_WARNING,
    TEXT_FIT_WARNING,
    anchored_rect,
    balloon_item_schema,
    balloon_operation_error,
    max_run_in_panel,
    plan_balloon,
    position_error,
    rects_overlap,
    resolve_point,
    resolve_rect,
)
from .panel_balloon_text_fit import edited_object, fitted_body_rect, payload_block, payload_fits

# ── commands ───────────────────────────────────────────────────────────


def editable_frame(state, panel_id: str):
    record = state.panel_records.get(panel_id)
    frame = read_frame_layer(record.metadata) if record else None
    if frame is None:
        raise PanelFrameError(f"panel {panel_id} is missing or not a materialized frame")
    require_editable_parts(state, [frame.content_group_id])
    return frame


def balloon_create_commands(state, controller, items, *, panel_ids):
    """Child commands (no source guard) and summaries for balloons on materialized panels."""

    counts = {
        panel_id: sum(1 for record in state.balloons.values() if record.panel_id == panel_id)
        for panel_id in set(panel_ids)
    }
    commands, summaries = [], []
    for item, panel_id in zip(items, panel_ids, strict=True):
        editable_frame(state, panel_id)
        arguments, summary = plan_balloon(
            item,
            panel_id,
            state.panel_rects[panel_id],
            counts[panel_id],
            clip=BalloonPanelClip.from_state(state, panel_id),
        )
        counts[panel_id] += 1
        command, record = controller.create_balloon_command(state, guarded=False, **arguments)
        if not isinstance(command, PanelEditCommand):
            raise PanelFrameError(f"panel {panel_id} cannot own a native balloon")
        commands.extend(command.commands)
        summaries.append(
            {**summary, "balloonId": record.balloon_id, "textObjectId": record.text_object_id}
        )
    return commands, summaries


def add_balloons_command(state, controller, operation):
    items = operation["balloons"]
    commands, summaries = balloon_create_commands(
        state, controller, items, panel_ids=[item["panelId"] for item in items]
    )
    command = PanelEditCommand([source_guard(state), *commands], label="Add panel balloons")
    command.mcp_details = {"balloons": summaries}
    return command


def _owned_record(state, operation) -> BalloonRecord:
    panel_id, balloon_id = operation["panelId"], operation["balloonId"]
    record = state.balloons.get(balloon_id)
    if record is None or record.panel_id != panel_id:
        raise PanelFrameError(f"balloon {balloon_id} does not belong to panel {panel_id}")
    sources = [
        state.balloon_sources.get(balloon_id),
        state.text_sources.get(balloon_id),
    ]
    require_editable_parts(state, [source for source in sources if source])
    return record


def _text_style_update(text_object, operation):
    """Measure exactly the same explicitly changed properties as the controller."""
    fields = {"vertical": "vertical", "fontSizePt": "font_size_pt", "fontFamily": "font_family"}
    changes = {field: operation[key] for key, field in fields.items() if key in operation}
    if "columnFlow" in operation:
        changes["vertical_flow"] = COLUMN_FLOWS[operation["columnFlow"]]
    if not changes:
        return None, {}
    current = text_props_from_object(text_object)
    changes = {key: value for key, value in changes.items() if getattr(current, key) != value}
    return replace(current, **changes), changes


def update_balloon_command(state, controller, operation):  # noqa: PLR0912 - one branch per field
    """Change only the named fields of one balloon; everything else is preserved."""

    previous = _owned_record(state, operation)
    error = position_error(operation)
    if error:
        raise PanelFrameError(error)
    panel_rect = state.panel_rects[operation["panelId"]]
    clip = BalloonPanelClip.from_state(state, operation["panelId"])
    space = operation.get("space", "page")
    record = previous
    if "kind" in operation:
        record = replace(record, kind=operation["kind"])
    if "speaker" in operation:
        record = replace(record, speaker_name=operation["speaker"])
    if "paddingPx" in operation:
        record = replace(record, padding_px=float(operation["paddingPx"]))
    if "bodyRect" in operation:
        record = replace(
            record,
            body_rect=resolve_rect(operation["bodyRect"], panel_rect, space),
            auto_size=False,
        )
    elif "center" in operation or "anchor" in operation:
        size = record.body_rect[2:]
        if "center" in operation:
            cx, cy = resolve_point(operation["center"], panel_rect, space)
            moved = (cx - size[0] / 2, cy - size[1] / 2, *size)
        else:
            moved, _ = anchored_rect(operation["anchor"], size, panel_rect)
        # A balloon squeezed to fit the panel keeps that size instead of auto-sizing back.
        record = replace(record, body_rect=moved, auto_size=record.auto_size and moved[2:] == size)
    if "tailTarget" in operation:
        target = resolve_point(operation["tailTarget"], panel_rect, space)
        record = replace(record, tail=replace(record.tail, enabled=True, target=target))
    if "tailEnabled" in operation:
        record = replace(record, tail=replace(record.tail, enabled=operation["tailEnabled"]))
    if not all(math.isfinite(value) for value in (*record.body_rect, *record.tail.target)):
        raise PanelFrameError("balloon geometry must be finite")
    if not rects_overlap(record.body_rect, panel_rect):
        raise PanelFrameError(f"balloon body is outside panel {operation['panelId']}")
    text_object = state.text_objects.get(previous.balloon_id)
    text_props, property_changes = _text_style_update(text_object, operation)
    text_block, warnings = None, []
    if text_object is not None:
        payload = edited_object(text_object, operation.get("text"), property_changes).meta[
            "text_tool"
        ]
        if record.auto_size and (
            operation.get("text") is not None or text_props_from_object(text_object).text
        ):
            # The controller re-fits an auto-sized body around its centre; give it the
            # real text size so the result is not clipped.
            text_block = payload_block(
                payload,
                max_run=max_run_in_panel(
                    record.kind,
                    panel_rect,
                    bool(payload.get("vertical")),
                    padding_px=record.padding_px,
                ),
            )
            # Re-fitting grows around the centre; shift back inside the panel when it
            # would leave it, so the panel mask does not cut the first column.
            # The controller re-centres the same measured size on this body, so the
            # shifted rect is what it stores.
            record = replace(record, body_rect=fitted_body_rect(record, text_block))
            record = replace(record, body_rect=clip.clamp(record))
        elif not payload_fits(payload, record):
            warnings.append(TEXT_FIT_WARNING)
    if not clip.contains(record):
        warnings.append(OUTSIDE_PANEL_WARNING)
    edit = controller.update_balloon_command(
        state,
        record,
        text=operation.get("text"),
        text_props=text_props,
        text_block=text_block,
    )
    command = PanelEditCommand([source_guard(state), edit], label="Update panel balloon")
    command.mcp_details = {
        "updatedBalloons": [
            {
                "balloonId": previous.balloon_id,
                "panelId": operation["panelId"],
                "kind": record.kind,
                "bodyRect": list(record.body_rect),
                "tailTarget": list(record.tail.target) if record.tail.enabled else None,
                "tailEnabled": record.tail.enabled,
                "warnings": warnings,
            }
        ]
    }
    return command


def delete_balloon_command(state, controller, operation):
    record = _owned_record(state, operation)
    edit = controller.delete_balloon_command(state, record.balloon_id)
    command = PanelEditCommand([source_guard(state), edit], label="Delete panel balloon")
    command.mcp_details = {"deletedBalloonIds": [record.balloon_id]}
    return command


# ── read back ──────────────────────────────────────────────────────────


def _text_fits(text_object, record) -> bool | None:
    payload = (getattr(text_object, "meta", None) or {}).get("text_tool")
    if not payload:
        return None
    return payload_fits(payload, record)


def panel_balloons(state) -> dict[str, list[dict[str, Any]]]:
    """Balloons per panel for loomstroke_get_panels, in layer (creation) order."""

    order = {
        unit.layer_id: index
        for units in state.panel_contents.values()
        for index, unit in enumerate(units)
    }

    def position(item):
        return order.get(unit_layer_id(state, item[0]), len(order)), item[0]

    result: dict[str, list[dict[str, Any]]] = {}
    for balloon_id, record in sorted(state.balloons.items(), key=position):
        text_object = state.text_objects.get(balloon_id)
        props = text_props_from_object(text_object) if text_object is not None else None
        result.setdefault(record.panel_id, []).append(
            {
                "balloonId": balloon_id,
                "textObjectId": record.text_object_id,
                "kind": record.kind,
                "bodyRect": list(record.body_rect),
                "tailTarget": list(record.tail.target) if record.tail.enabled else None,
                "tailEnabled": record.tail.enabled,
                "text": props.text if props else "",
                "vertical": props.vertical if props else None,
                "columnFlow": FLOW_NAMES.get(props.vertical_flow) if props else None,
                "fontSizePt": props.font_size_pt if props else None,
                "fontFamily": props.font_family if props else None,
                "paddingPx": record.padding_px,
                "speaker": record.speaker_name,
                "autoSize": record.auto_size,
                "textFits": _text_fits(text_object, record),
                "insidePanel": (
                    BalloonPanelClip.from_state(state, record.panel_id).contains(record)
                    if record.panel_id in state.panel_rects
                    else None
                ),
            }
        )
    return result


__all__ = [
    "ANCHORS",
    "BALLOONS_SCHEMA",
    "BALLOON_PROPERTIES",
    "add_balloons_command",
    "balloon_create_commands",
    "balloon_item_schema",
    "balloon_operation_error",
    "delete_balloon_command",
    "editable_frame",
    "panel_balloons",
    "plan_balloon",
    "position_error",
    "update_balloon_command",
]
