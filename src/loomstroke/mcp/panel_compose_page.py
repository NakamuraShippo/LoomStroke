"""Compose an empty page in one edit: panels, placed artwork, and native balloons.

The plan is resolved against the panels the layout will really produce, so a caller
addresses panels by reading-order slot instead of guessing panel ids. Everything is
prepared detached; the returned command applies as one Undo entry and rolls back every
child if any of them fails.
"""

from __future__ import annotations

import copy
from dataclasses import replace
from typing import Any

from loomstroke.core.comic_panels.edit_draft import PanelEditCommand
from loomstroke.core.comic_panels.metadata import read_frame_layer
from loomstroke.core.comic_panels.models import PanelFrameError
from loomstroke.plugins.comic_tools import layout_tree as lt
from loomstroke.plugins.comic_tools.commands import ComicEditCommand
from loomstroke.plugins.comic_tools.panel_content_plan import place_images_command
from loomstroke.plugins.comic_tools.panel_current_format import current_layout_command
from loomstroke.plugins.comic_tools.panel_geometry_projection import project_panel_geometry
from loomstroke.plugins.comic_tools.panel_part_snapshot import PanelPartSnapshot

from .panel_balloon_edit import balloon_create_commands, balloon_item_schema, position_error
from .panel_image_focal import FOCAL_SCHEMA, focal_xy
from .vector_editing import ID

ACTION = "compose_page"
READING_DIRECTIONS = ("rtl", "ltr")
MAX_COMPOSE_PANELS = 32
MAX_BALLOONS_PER_PANEL = 8
PANELS_SCHEMA: dict[str, Any] = {
    "type": "array",
    "minItems": 1,
    "maxItems": MAX_COMPOSE_PANELS,
    "description": "compose_page only. One entry per panel to fill; templateSlot is the "
    "1-based position in reading order (1 is read first). Unlisted panels stay empty.",
    "items": {
        "type": "object",
        "required": ["templateSlot"],
        "properties": {
            "planPanelId": ID,
            "templateSlot": {"type": "integer", "minimum": 1, "maximum": MAX_COMPOSE_PANELS},
            "assetId": ID,
            "fitPolicy": {"enum": ["cover", "contain"]},
            "focal": FOCAL_SCHEMA,
            "name": {"type": "string", "minLength": 1, "maxLength": 256},
            "balloons": {
                "type": "array",
                "maxItems": MAX_BALLOONS_PER_PANEL,
                "items": balloon_item_schema(with_panel_id=False),
            },
        },
        "additionalProperties": False,
    },
}
# Ids exist only on the command prepared for apply; a preview must not promise them.
APPLY_ONLY_KEYS = frozenset({"groupId", "contentGroupId", "imageLayerId", "balloonIds"})


def _label(entry: dict[str, Any]) -> str:
    plan_id = entry.get("planPanelId")
    return f"templateSlot {entry['templateSlot']}" + (f" ({plan_id})" if plan_id else "")


def normalized_operation(args: dict[str, Any], *, page_size, default_gutter: float):
    """Turn tool arguments into the stored operation.

    The layout is expanded and its reading order fixed for the requested direction here,
    and panels are sorted by slot, so the same plan in any input order yields the same
    operation.
    """

    direction = args.get("readingDirection", "rtl")
    layout = (
        lt.layout_from_payload(args["layout"])
        if "layout" in args
        else lt.template_layout(
            args.get("templateId", "single"), gutter_px=args.get("gutterPx", default_gutter)
        )
    )
    if layout is None:
        raise PanelFrameError("invalid panel layout")
    layout = replace(
        layout,
        margin_px=args.get("marginPx", layout.margin_px),
        gutter_px=args.get("gutterPx", layout.gutter_px),
    )
    rects = lt.compute_panel_rects(layout, page_size[0], page_size[1])
    # Template storage order is not reading order (a 2x2 keeps columns together);
    # resolve it from geometry so slot 1 is always the first panel read.
    layout = replace(layout, reading_order=lt.auto_reading_order(rects, direction=direction))
    return {
        "action": ACTION,
        "layout": lt.layout_to_payload(layout),
        "readingDirection": direction,
        "panels": sorted(
            (copy.deepcopy(entry) for entry in args["panels"]),
            key=lambda entry: entry["templateSlot"],
        ),
    }


def compose_operation_error(operation: dict[str, Any]) -> str:
    panels = operation["panels"]
    slots = [entry["templateSlot"] for entry in panels]
    if len(set(slots)) != len(slots):
        return "each templateSlot can be used once"
    plan_ids = [entry["planPanelId"] for entry in panels if "planPanelId" in entry]
    if len(set(plan_ids)) != len(plan_ids):
        return "planPanelId values must be unique"
    for entry in panels:
        for item in entry.get("balloons", ()):
            error = position_error(item)
            if error:
                return f"{_label(entry)}: {error}"
    return ""


def compose_asset_targets(operation: dict[str, Any]) -> list[dict[str, Any]]:
    panels = operation.get("panels")
    return [
        {
            "index": index,
            "templateSlot": entry.get("templateSlot"),
            "planPanelId": entry.get("planPanelId"),
            "assetId": entry.get("assetId"),
        }
        for index, entry in enumerate(panels if isinstance(panels, list) else ())
        if isinstance(entry, dict) and entry.get("assetId")
    ]


def _planned_state(state, create: PanelEditCommand, page_size):
    """The page as it will be once `create` has run, without touching the canvas.

    Geometry projection only models existing layers, so a frames layer that `create` is
    about to add is represented by an empty stand-in before projecting.
    """

    parts = dict(state.panel_parts)
    children = []
    for child in create.commands:
        if not (isinstance(child, ComicEditCommand) and child._ensure_layers):
            children.append(child)
            continue
        for spec in child._ensure_layers:
            parts[spec.layer_id] = PanelPartSnapshot(
                layer_id=spec.layer_id,
                parent_id=None,
                children=(),
                values={
                    "layer_type": "vector",
                    "vector_kind": spec.vector_kind,
                    "metadata": copy.deepcopy(spec.metadata) or {},
                    "vector_objects": [],
                },
                texture_version=0,
            )
        children.append(
            ComicEditCommand(
                label=child.label,
                layer_metadata_updates=child._layer_metadata_updates,
                additions=child._additions,
                replacements=child._replacements,
            )
        )
    return project_panel_geometry(
        replace(state, panel_parts=parts),
        PanelEditCommand(children, label="Plan composed page"),
        page_size,
    )


def compose_page_command(canvas, state, controller, operation, asset_images):
    if state.panel_records:
        raise PanelFrameError(
            "compose_page needs a page without panels; edit an existing page with "
            "place_images, add_balloons, update_balloon, or the panel actions"
        )
    error = compose_operation_error(operation)
    if error:
        raise PanelFrameError(error)
    size = canvas.get_canvas_size()
    layout = lt.layout_from_payload(operation["layout"])
    create = current_layout_command(controller, state, layout, page_size=size)
    if not isinstance(create, PanelEditCommand):
        raise PanelFrameError("compose_page could not prepare frame panels")
    planned = _planned_state(state, create, size)
    order = sorted(planned.panel_records, key=lambda pid: planned.panel_records[pid].reading_order)
    entries = {entry["templateSlot"]: entry for entry in operation["panels"]}
    missing = sorted(slot for slot in entries if slot > len(order))
    if missing:
        raise PanelFrameError(
            f"templateSlot {missing[0]} does not exist; this layout has {len(order)} panels"
        )

    image_commands, placements = [], {}
    balloon_items, balloon_panels, balloon_slots = [], [], []
    for slot, panel_id in enumerate(order, start=1):
        entry = entries.get(slot)
        if entry is None:
            continue
        asset_id = entry.get("assetId")
        if asset_id:
            image = asset_images.get(asset_id)
            if image is None or image.isNull():
                raise PanelFrameError(f"{_label(entry)}: image asset {asset_id} is unavailable")
            placed = place_images_command(
                planned,
                [(entry.get("name", "Panel image"), image)],
                panel_ids=[panel_id],
                policy=entry.get("fitPolicy", "cover"),
                focals=[focal_xy(entry.get("focal"))],
                guarded=False,
            )
            image_commands.extend(placed.commands)
            placements[slot] = placed.commands[0].layer_id
        for item in entry.get("balloons", ()):
            balloon_items.append(item)
            balloon_panels.append(panel_id)
            balloon_slots.append(slot)
    try:
        balloon_commands, summaries = balloon_create_commands(
            planned, controller, balloon_items, panel_ids=balloon_panels
        )
    except PanelFrameError as exc:
        raise PanelFrameError(f"balloon planning failed: {exc}") from exc

    panel_map = []
    for slot, panel_id in enumerate(order, start=1):
        entry = entries.get(slot, {})
        frame = read_frame_layer(planned.panel_records[panel_id].metadata)
        panel_map.append(
            {
                "templateSlot": slot,
                "planPanelId": entry.get("planPanelId"),
                "panelId": panel_id,
                "readingOrder": slot - 1,
                "bounds": list(planned.panel_rects[panel_id]),
                "assetId": entry.get("assetId"),
                "balloonCount": balloon_slots.count(slot),
                "groupId": frame.panel_group_id,
                "contentGroupId": frame.content_group_id,
                "imageLayerId": placements.get(slot),
                "balloonIds": [
                    summary["balloonId"]
                    for summary, owner in zip(summaries, balloon_slots, strict=True)
                    if owner == slot
                ],
            }
        )
    command = PanelEditCommand(
        [*create.commands, *image_commands, *balloon_commands], label="Compose comic page"
    )
    command.mcp_details = {"panelMap": panel_map, "balloons": summaries}
    return command


def preview_panel_map(panel_map) -> list[dict[str, Any]]:
    return [
        {key: value for key, value in item.items() if key not in APPLY_ONLY_KEYS}
        for item in panel_map
    ]


__all__ = [
    "ACTION",
    "PANELS_SCHEMA",
    "READING_DIRECTIONS",
    "compose_asset_targets",
    "compose_operation_error",
    "compose_page_command",
    "normalized_operation",
    "preview_panel_map",
]
