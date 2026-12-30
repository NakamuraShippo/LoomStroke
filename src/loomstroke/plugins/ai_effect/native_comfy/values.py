"""Pure snapshot mapping for native ComfyUI views."""

from __future__ import annotations

import copy
from typing import Any


def validate_bridge_numbers(value: Any) -> None:
    if isinstance(value, int) and abs(value) > 2**53 - 1:
        raise ValueError("Integer exceeds the safe JavaScript bridge range")
    if isinstance(value, dict):
        for item in value.values():
            validate_bridge_numbers(item)
    elif isinstance(value, list):
        for item in value:
            validate_bridge_numbers(item)


def _js_key_order(keys: list[str]) -> list[str]:
    """Order keys as JavaScript ``Object.keys`` does: array indices first, ascending."""
    indices = [k for k in keys if k.isdigit() and str(int(k)) == k and int(k) < 2**32 - 1]
    index_set = set(indices)
    return sorted(indices, key=int) + [k for k in keys if k not in index_set]


def api_frontend_node_ids(prompt: dict[str, Any]) -> dict[str, str]:
    """Node ids the ComfyUI frontend assigns in ``app.loadApiJson``.

    Ids containing ``:`` (flattened subgraph execution ids) cannot be root
    node ids, so the frontend replaces ``:`` with ``_`` and appends ``_``
    until the id is unique.
    """
    keys = _js_key_order([str(key) for key in prompt])
    taken = {key for key in keys if ":" not in key}
    result = {}
    for key in keys:
        if ":" not in key:
            continue
        renamed = key.replace(":", "_")
        while renamed in taken:
            renamed += "_"
        taken.add(renamed)
        result[key] = renamed
    return result


def parameter_bindings(state: Any) -> dict[str, dict[str, Any]]:
    snapshot = state.preset_snapshot
    gateway = snapshot.get("gateway_file", {})
    mappings = gateway.get("node_mappings", {})
    bindings = {
        entry["internal_id"]: copy.deepcopy(mappings[entry["internal_id"]])
        for entry in snapshot.get("manifest", {}).get("parameters", [])
        if entry.get("internal_id") in mappings and "input" in mappings[entry["internal_id"]]
    }
    native = gateway.get("native_workflow")
    if not (isinstance(native, dict) and isinstance(native.get("nodes"), list)):
        # The native view was built from the API prompt, whose subgraph ids were renamed.
        renamed = api_frontend_node_ids(gateway.get("workflow") or {})
        for ref in bindings.values():
            ref["node_id"] = renamed.get(str(ref.get("node_id")), ref.get("node_id"))
    return bindings


def snapshot_values(state: Any, output: dict[str, Any]) -> dict[str, Any]:
    values = copy.deepcopy(state.param_values)
    for key, ref in parameter_bindings(state).items():
        node = output.get(str(ref["node_id"]))
        if not isinstance(node, dict) or ref["input"] not in node.get("inputs", {}):
            raise ValueError(f"Published parameter is missing: {key}")
        values[key] = copy.deepcopy(node["inputs"][ref["input"]])
    validate_bridge_numbers(values)
    return values


def layer_document(state: Any) -> tuple[str, dict[str, Any]]:
    gateway = state.preset_snapshot.get("gateway_file", {})
    saved = state.param_ui_state.get("comfyui_native", {})
    workflow = saved.get("workflow") or gateway.get("native_workflow")
    if isinstance(workflow, dict) and isinstance(workflow.get("nodes"), list):
        return "load", copy.deepcopy(workflow)
    return "loadApi", copy.deepcopy(gateway.get("workflow", {}))


def prompt_ui_state(ui: dict, values: dict, updates: dict | None) -> dict:
    """Keep composer drafts only while they match the native widget text."""
    result = copy.deepcopy(ui)
    for key, value in (updates or {}).items():
        if value is None:
            result.pop(key, None)
        else:
            result[key] = copy.deepcopy(value)
    for key, value in values.items():
        saved = result.get(key, {})
        live = saved.get("live_prompt", {}) if isinstance(saved, dict) else {}
        if live and live.get("composed_text") != value:
            saved.pop("live_prompt", None)
    return result
