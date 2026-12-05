"""Additional panel changeset actions backed by the GUI's existing planners."""

import json

from jsonschema import Draft202012Validator

from loomstroke.core.comic_panels.content_delete_command import PanelContentDeleteCommand
from loomstroke.core.comic_panels.metadata import read_frame_layer
from loomstroke.core.comic_panels.models import PanelFrameError
from loomstroke.core.comic_panels.part_structure_command import PanelLayerInsertCommand
from loomstroke.plugins.comic_tools import layout_tree as lt
from loomstroke.plugins.comic_tools.panel_content_plan import place_images_command
from loomstroke.plugins.comic_tools.panel_current_format import current_layout_command
from loomstroke.plugins.comic_tools.panel_delete_plan import delete_panel_command
from loomstroke.plugins.comic_tools.panel_edit_gate import require_editable_parts
from loomstroke.plugins.comic_tools.panel_template_plan import PanelTemplatePreview

from .panel_balloon_edit import (
    add_balloons_command,
    balloon_operation_error,
    delete_balloon_command,
    editable_frame,
    update_balloon_command,
)
from .panel_compose_page import (
    compose_asset_targets,
    compose_operation_error,
    compose_page_command,
)
from .panel_content_edit import content_edit_command
from .panel_edit_schema import FIELDS, PROPERTIES, REQUIRED
from .panel_image_focal import focal_xy
from .types import McpStructuredError, ReasonCode

BALLOON_ACTIONS = frozenset({"add_balloons", "update_balloon", "delete_balloon"})
ADDITIONAL_ACTIONS = (
    frozenset(
        {
            "create",
            "template",
            "delete",
            "assign_content",
            "place_image",
            "fit_content",
            "place_images",
            "compose_page",
        }
    )
    | BALLOON_ACTIONS
)
# These carry their own targets (or none); there is no single top-level panelId to check.
PAGE_ACTIONS = frozenset({"create", "template", "place_images", "add_balloons", "compose_page"})
LAYOUT_ACTIONS = frozenset({"create", "template", "compose_page"})


def operation_asset_targets(operation):
    """Each registered image a panel operation needs, with the panel it is meant for."""
    action = operation.get("action")
    if action == "place_image":
        return [{"panelId": operation.get("panelId"), "assetId": operation.get("assetId")}]
    if action == "place_images":
        placements = operation.get("placements")
        return [
            {"index": index, "panelId": item.get("panelId"), "assetId": item.get("assetId")}
            for index, item in enumerate(placements if isinstance(placements, list) else ())
            if isinstance(item, dict)
        ]
    if action == "compose_page":
        return compose_asset_targets(operation)
    return []


def operation_asset_ids(operation):
    return [target["assetId"] for target in operation_asset_targets(operation)]


def load_operation_images(operation, asset_loader):
    """Decode every image up front so a bad one fails the whole edit before any change.

    A single place_image keeps the loader's own error. Multi-image actions report every
    failing target at once so the caller can fix them in one round.
    """
    targets = operation_asset_targets(operation)
    if not targets:
        return {}
    if not callable(asset_loader):
        raise PanelFrameError("panel image asset loader is unavailable")
    images, failures = {}, []
    for target in targets:
        asset_id = target["assetId"]
        if asset_id in images:
            continue
        try:
            image = asset_loader(asset_id)
            if image is None or image.isNull():
                raise McpStructuredError(ReasonCode.BACKEND_FAILED, "Asset image is empty.")
        except McpStructuredError as exc:
            if operation.get("action") == "place_image":
                raise
            failures.append({**target, "reason": exc.reason_code})
            continue
        images[asset_id] = image
    if failures:
        failed = {item["assetId"] for item in failures}
        raise McpStructuredError(
            ReasonCode.INVALID_ARGUMENT,
            "Panel images could not be loaded; nothing was changed.",
            details={
                "failures": [
                    {
                        **target,
                        "reason": next(
                            f["reason"] for f in failures if f["assetId"] == target["assetId"]
                        ),
                    }
                    for target in targets
                    if target["assetId"] in failed
                ]
            },
            code=-32602,
        )
    return images


def additional_operation_error(operation):  # noqa: PLR0911 - one rejection per rule
    allowed = FIELDS[operation["action"]] | {"action", "op", "expectedFrameDigest"}
    if operation["action"] in {"create", "template"}:
        allowed |= {"layout", "allocations"}
    if set(operation) - allowed:
        return "arguments do not belong to this panel action"
    try:
        json.dumps(operation, allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        return "panel action must contain finite JSON values"
    properties = {
        **PROPERTIES,
        "op": {"const": "panel_frame_edit"},
        "expectedFrameDigest": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
    }
    required = ["action", "expectedFrameDigest", *REQUIRED[operation["action"]]]
    if operation["action"] in LAYOUT_ACTIONS:
        required.append("layout")
    validator = Draft202012Validator(
        {
            "type": "object",
            "properties": properties,
            "required": required,
            "additionalProperties": False,
        }
    )
    if next(validator.iter_errors(operation), None):
        return "invalid panel action arguments"
    if operation["action"] in {"create", "template"}:
        return _layout_error(operation["layout"])
    if operation["action"] == "compose_page":
        return _layout_error(operation["layout"]) or compose_operation_error(operation)
    if operation["action"] in BALLOON_ACTIONS:
        return balloon_operation_error(operation)
    return ""


def _layout_error(payload):
    try:
        layout = lt.layout_from_payload(payload)
        if layout is None:
            return "invalid panel template layout"
        nodes, node_ids, panels = [(layout.root, 0)], set(), set()
        while nodes:
            node, depth = nodes.pop()
            if depth > 16 or node.node_id in node_ids or len(node_ids) >= 255:
                return "panel layout has duplicate nodes or exceeds size/depth limits"
            node_ids.add(node.node_id)
            if node.is_leaf:
                if node.panel_id in panels:
                    return "panel layout has duplicate panel identities"
                panels.add(node.panel_id)
            nodes.extend((child, depth + 1) for child in node.children)
        if layout.gutter_px < 0 or layout.margin_px < 0:
            return "panel gutter and margin must be non-negative"
        return _next_identity_error(layout, node_ids, panels)
    except (TypeError, ValueError, KeyError, RecursionError):
        return "invalid panel template layout"


def _next_identity_error(layout, node_ids, panels):
    if any(
        pid.startswith("panel-") and pid[6:].isdigit() and int(pid[6:]) >= layout.next_panel_number
        for pid in panels
    ):
        return "panel layout next_panel_number would reuse an existing identity"
    if any(
        nid.startswith("n") and nid[1:].isdigit() and int(nid[1:]) >= layout.next_node_number
        for nid in node_ids
    ):
        return "panel layout next_node_number would reuse an existing identity"
    return ""


def additional_frame_command(  # noqa: PLR0911, PLR0912 - one planner per action
    canvas, state, controller, operation, asset_images
):
    size = canvas.get_canvas_size()
    action = operation["action"]
    if action in {"create", "template"}:
        layout = lt.layout_from_payload(operation["layout"])
        if action == "create" and state.panel_records:
            raise PanelFrameError("panels already exist; use template or split")
        if not state.panel_records:
            return current_layout_command(controller, state, layout, page_size=size)
        preview = PanelTemplatePreview(state, layout, page_size=size).prepare()
        for item_id, target in operation.get("allocations", {}).items():
            preview.assign(item_id, target)
        if any(a.unresolved for a in preview.allocations):
            raise PanelFrameError("template has unresolved content allocations")
        return preview.command()
    if action == "compose_page":
        return compose_page_command(canvas, state, controller, operation, asset_images)
    if action in {"place_image", "place_images"}:
        return _place_images(canvas, state, operation, asset_images)
    if action == "add_balloons":
        return add_balloons_command(state, controller, operation)
    if action == "update_balloon":
        return update_balloon_command(state, controller, operation)
    if action == "delete_balloon":
        return delete_balloon_command(state, controller, operation)
    pid = operation["panelId"]
    if action == "delete":
        return delete_panel_command(
            state, pid, page_size=size, disposition=operation["disposition"]
        )
    frame = read_frame_layer(state.panel_records[pid].metadata)
    require_editable_parts(state, [frame.content_group_id])
    return content_edit_command(canvas, state, operation)


def _place_images(canvas, state, operation, asset_images):
    sources, panel_ids, focals = [], [], []
    placements = operation.get("placements", [operation])
    for item in placements:
        panel_id, asset_id = item["panelId"], item["assetId"]
        editable_frame(state, panel_id)
        image = asset_images.get(asset_id)
        if image is None or image.isNull():
            raise PanelFrameError(f"image asset {asset_id} is unavailable for panel {panel_id}")
        sources.append((item.get("name", "Panel image"), image))
        panel_ids.append(panel_id)
        focals.append(focal_xy(item.get("focal", operation.get("focal"))))
    command = place_images_command(
        state,
        sources,
        panel_ids=panel_ids,
        policy=operation.get("fitPolicy", "cover"),
        focals=focals,
        replace_existing=operation.get("replaceExisting", False),
        layers_for_references=canvas._flatten_layers,
        # A panel may already hold dialogue (a failed image filled in later); keep it readable.
        insert_below_balloons=operation.get("belowBalloons", True),
    )
    inserts = (c for c in command.commands if isinstance(c, PanelLayerInsertCommand))
    command.mcp_details = {
        "placements": [
            {"panelId": panel_id, "assetId": item["assetId"], "layerId": insert.layer_id}
            for item, panel_id, insert in zip(placements, panel_ids, inserts, strict=True)
        ]
    }
    if operation.get("replaceExisting"):
        command.mcp_details["replacedLayerIds"] = [
            child.layer_id
            for child in command.commands
            if isinstance(child, PanelContentDeleteCommand)
        ]
    return command
