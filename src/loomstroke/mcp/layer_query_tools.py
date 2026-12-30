"""Lightweight read-only MCP layer listing tool."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from jsonschema import Draft202012Validator

from .editing_common import invalid
from .types import McpToolSpec

TOOL_NAME = "loomstroke_list_layers"

TOOLS = (
    McpToolSpec(
        TOOL_NAME,
        "List layers with lightweight id, name, type, visibility, and parent metadata. "
        "Prefer this over loomstroke_get_scene_snapshot when you only need layer IDs or "
        "want to find AI Effect layers. Pass compact=false to include full bounds/metadata.",
        {
            "type": "object",
            "properties": {
                "pageId": {"type": "string", "minLength": 1, "maxLength": 256},
                "layerType": {"type": "string", "minLength": 1, "maxLength": 64},
                "compact": {"type": "boolean", "default": True},
            },
            "additionalProperties": False,
        },
        read_only=True,
    ),
)
TOOL_BY_NAME = {spec.name: spec for spec in TOOLS}
_VALIDATOR = Draft202012Validator({"type": "object", **TOOLS[0].input_schema})


def list_layers_tool(service: Any, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Return a lightweight (or full) layer list without serializing heavy AI snapshots."""

    args = dict(arguments)
    error = next(_VALIDATOR.iter_errors(args), None)
    if error is not None:
        path = ".".join(str(part) for part in error.absolute_path) or "arguments"
        raise invalid(f"Invalid '{path}': schema rule '{error.validator}' failed.", path)

    page_id = args.get("pageId")
    layer_type_filter = args.get("layerType")
    compact = bool(args.get("compact", True))

    active_page_id = service._active_page_id()
    active_layer_id: str | None = None
    ai_preset_by_layer_id: dict[str, str] = {}
    if service._has_scene_source() and page_id in {None, active_page_id}:
        scene = service.get_scene_snapshot(raw=True)
        active_layer_id = scene.active_layer_id
        for layer in scene.flat_layers:
            ai_effect = getattr(layer, "ai_effect", None)
            preset_id = getattr(ai_effect, "preset_id", None) if ai_effect is not None else None
            if isinstance(preset_id, str) and preset_id:
                ai_preset_by_layer_id[layer.id] = preset_id

    raw_layers = service.list_layers(page_id=page_id)
    if layer_type_filter is not None:
        raw_layers = [
            item for item in raw_layers if str(item.get("layerType") or "") == layer_type_filter
        ]

    if compact:
        layers: list[dict[str, Any]] = []
        for item in raw_layers:
            layer_id = str(item.get("layerId") or "")
            entry: dict[str, Any] = {
                "layerId": layer_id,
                "name": str(item.get("name") or ""),
                "layerType": str(item.get("layerType") or ""),
                "visible": bool(item.get("visible", True)),
                "parentId": item.get("parentId"),
            }
            if layer_id in ai_preset_by_layer_id:
                entry["presetId"] = ai_preset_by_layer_id[layer_id]
            layers.append(entry)
    else:
        layers = []
        for item in raw_layers:
            entry = dict(item)
            layer_id = str(entry.get("layerId") or "")
            if layer_id in ai_preset_by_layer_id:
                entry["presetId"] = ai_preset_by_layer_id[layer_id]
            layers.append(entry)

    return {
        "activePageId": active_page_id,
        "activeLayerId": active_layer_id,
        "compact": compact,
        "layerCount": len(layers),
        "layers": layers,
    }


__all__ = ["TOOLS", "TOOL_BY_NAME", "TOOL_NAME", "list_layers_tool"]
