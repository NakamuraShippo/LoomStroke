"""Semantic role and display-name inference for ComfyUI workflow parameters."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

_PROMPT_NODE_CLASS_HINTS = (
    "cliptextencode",
    "textencode",
    "prompt",
    "conditioning",
)
_TEXT_INPUT_KEYS = frozenset({"text", "prompt", "text_g", "text_l", "clip_l", "t5xxl", "string"})
_POSITIVE_INPUT_PORTS = frozenset({"positive", "positive_cond", "pos", "positive_prompt"})
_NEGATIVE_INPUT_PORTS = frozenset({"negative", "negative_cond", "neg", "negative_prompt"})

_GENERIC_INPUT_NAMES = frozenset(
    {
        "text",
        "prompt",
        "string",
        "value",
        "input",
        "text_g",
        "text_l",
    }
)

_ROLE_LABELS = {
    "positive_prompt": "Positive Prompt",
    "negative_prompt": "Negative Prompt",
}

_DIRECT_ROLE_BY_KEY = {
    "seed": "seed",
    "noise_seed": "seed",
    "steps": "steps",
    "cfg": "cfg",
    "cfg_scale": "cfg",
    "guidance": "cfg",
    "width": "width",
    "height": "height",
    "denoise": "denoise",
    "sampler_name": "sampler",
    "sampler": "sampler",
    "scheduler": "scheduler",
    "batch_size": "batch_size",
    "ckpt_name": "model",
    "unet_name": "model",
    "model_name": "model",
    "vae_name": "vae",
    "clip_name": "clip",
    "lora_name": "lora",
}


@dataclass(frozen=True, slots=True)
class ParameterSemantics:
    """Inferred semantic metadata for one preset parameter."""

    role: str | None = None
    suggested_display_name: str | None = None
    source_node: dict[str, Any] | None = None


def analyze_comfyui_workflow_prompt_polarity(
    workflow: Mapping[str, Any] | None,
) -> dict[str, str]:
    """Trace upstream conditioning links to classify nodes as positive or negative.

    Returns ``{node_id: "positive" | "negative"}``. Nodes feeding both sides
    are omitted to avoid misleading labels.
    """
    if not isinstance(workflow, Mapping) or not workflow:
        return {}

    pos_seeds: set[str] = set()
    neg_seeds: set[str] = set()
    for node in workflow.values():
        if not isinstance(node, Mapping):
            continue
        inputs = node.get("inputs")
        if not isinstance(inputs, Mapping):
            continue
        for input_name, value in inputs.items():
            ref_id = _link_node_id(value)
            if ref_id is None:
                continue
            lowered = str(input_name).strip().lower()
            if lowered in _POSITIVE_INPUT_PORTS:
                pos_seeds.add(ref_id)
            elif lowered in _NEGATIVE_INPUT_PORTS:
                neg_seeds.add(ref_id)

    pos_nodes = _collect_upstream_nodes(workflow, pos_seeds)
    neg_nodes = _collect_upstream_nodes(workflow, neg_seeds)

    polarity: dict[str, str] = {}
    for node_id in pos_nodes - neg_nodes:
        polarity[node_id] = "positive"
    for node_id in neg_nodes - pos_nodes:
        polarity[node_id] = "negative"
    return polarity


def infer_comfyui_input_semantics(
    workflow: Mapping[str, Any] | None,
    *,
    node_id: str,
    input_key: str,
    polarity_map: Mapping[str, str] | None = None,
    duplicate_input_keys: set[str] | frozenset[str] = frozenset(),
) -> ParameterSemantics:
    """Infer semantic role and display name for one ComfyUI node input."""
    if not isinstance(workflow, Mapping):
        return ParameterSemantics()
    node = workflow.get(str(node_id))
    if not isinstance(node, Mapping):
        return ParameterSemantics()

    class_type = str(node.get("class_type") or "").strip()
    meta = node.get("_meta")
    title = str(meta.get("title") or "").strip() if isinstance(meta, Mapping) else ""
    source_node: dict[str, Any] = {
        "nodeId": str(node_id),
        "classType": class_type,
        "input": str(input_key),
    }
    if title:
        source_node["title"] = title

    resolved_polarity = (
        polarity_map
        if polarity_map is not None
        else analyze_comfyui_workflow_prompt_polarity(workflow)
    )
    role = _infer_comfyui_role(
        node_id=str(node_id),
        class_type=class_type,
        title=title,
        input_key=str(input_key),
        polarity_map=resolved_polarity,
    )

    suggested_display_name: str | None = None
    if role in _ROLE_LABELS:
        suggested_display_name = _ROLE_LABELS[role]
    elif str(input_key) in duplicate_input_keys and title:
        suggested_display_name = f"{title}: {input_key}"

    return ParameterSemantics(
        role=role,
        suggested_display_name=suggested_display_name,
        source_node=source_node,
    )


def enrich_parameter_records(
    parameters: Sequence[Mapping[str, Any]],
    *,
    gateway_file: Mapping[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Enrich manifest parameter dicts with ``role``, clearer ``display_name``, and ``sourceNode``.

    Returns ``(enriched_records, parameter_roles)`` where ``parameter_roles`` maps
    unambiguous semantic roles (e.g. ``positive_prompt``, ``negative_prompt``) to
    their ``internal_id`` for direct lookup by MCP agents.
    """
    workflow = (
        gateway_file.get("workflow")
        if isinstance(gateway_file, Mapping) and isinstance(gateway_file.get("workflow"), Mapping)
        else None
    )
    node_mappings = (
        gateway_file.get("node_mappings")
        if isinstance(gateway_file, Mapping)
        and isinstance(gateway_file.get("node_mappings"), Mapping)
        else {}
    )
    polarity_map = analyze_comfyui_workflow_prompt_polarity(workflow)
    duplicate_input_keys = _find_duplicate_mapped_inputs(parameters, node_mappings)

    enriched: list[dict[str, Any]] = []
    role_candidates: dict[str, list[str]] = {}

    for entry in parameters:
        if not isinstance(entry, Mapping):
            continue
        record = dict(entry)
        internal_id = str(record.get("internal_id") or record.get("internalId") or "").strip()
        if not internal_id:
            enriched.append(record)
            continue

        semantics = _resolve_parameter_semantics(
            record,
            internal_id=internal_id,
            workflow=workflow,
            node_mappings=node_mappings,
            polarity_map=polarity_map,
            duplicate_input_keys=duplicate_input_keys,
        )
        if semantics.role:
            record["role"] = semantics.role
            role_candidates.setdefault(semantics.role, []).append(internal_id)
        if semantics.source_node is not None:
            record["sourceNode"] = semantics.source_node

        raw_display = str(record.get("display_name") or record.get("displayName") or "").strip()
        mapped_input = _mapped_input_name(node_mappings, internal_id)
        if semantics.suggested_display_name and _is_generic_display_name(
            raw_display,
            internal_id=internal_id,
            mapped_input=mapped_input,
        ):
            record["display_name"] = semantics.suggested_display_name
            if raw_display and raw_display != semantics.suggested_display_name:
                record["rawDisplayName"] = raw_display

        enriched.append(record)

    parameter_roles = {
        role: ids[0] for role, ids in sorted(role_candidates.items()) if len(ids) == 1
    }
    return enriched, parameter_roles


def _resolve_parameter_semantics(
    record: Mapping[str, Any],
    *,
    internal_id: str,
    workflow: Mapping[str, Any] | None,
    node_mappings: Mapping[str, Any],
    polarity_map: Mapping[str, str],
    duplicate_input_keys: set[str],
) -> ParameterSemantics:
    ref = node_mappings.get(internal_id)
    if isinstance(ref, Mapping) and workflow is not None:
        node_id = ref.get("node_id")
        input_key = ref.get("input")
        if node_id is not None and isinstance(input_key, str) and input_key:
            semantics = infer_comfyui_input_semantics(
                workflow,
                node_id=str(node_id),
                input_key=input_key,
                polarity_map=polarity_map,
                duplicate_input_keys=duplicate_input_keys,
            )
            if semantics.role is not None or semantics.suggested_display_name is not None:
                return semantics
            return ParameterSemantics(
                role=_infer_generic_role(internal_id, record),
                suggested_display_name=semantics.suggested_display_name,
                source_node=semantics.source_node,
            )
    role = _infer_generic_role(internal_id, record)
    suggested = _ROLE_LABELS.get(role) if role else None
    return ParameterSemantics(role=role, suggested_display_name=suggested)


def _infer_comfyui_role(
    *,
    node_id: str,
    class_type: str,
    title: str,
    input_key: str,
    polarity_map: Mapping[str, str],
) -> str | None:
    key_lower = input_key.strip().lower()
    class_lower = class_type.strip().lower()
    title_lower = title.strip().lower()

    if key_lower in _POSITIVE_INPUT_PORTS:
        return "positive_prompt"
    if key_lower in _NEGATIVE_INPUT_PORTS:
        return "negative_prompt"

    is_text_input = key_lower in _TEXT_INPUT_KEYS
    is_prompt_node = any(hint in class_lower for hint in _PROMPT_NODE_CLASS_HINTS)

    if is_text_input and (is_prompt_node or node_id in polarity_map or "prompt" in title_lower):
        polarity = polarity_map.get(node_id) or _polarity_from_text(title_lower)
        if polarity == "positive":
            return "positive_prompt"
        if polarity == "negative":
            return "negative_prompt"

    return _DIRECT_ROLE_BY_KEY.get(key_lower)


def _infer_generic_role(internal_id: str, record: Mapping[str, Any]) -> str | None:
    lowered_id = internal_id.strip().lower()
    display_raw = record.get("display_name") or record.get("displayName") or ""
    display_lower = str(display_raw).strip().lower()
    combined = f"{lowered_id} {display_lower}"

    if any(token in combined for token in ("negative_prompt", "negative prompt", "neg_prompt")):
        return "negative_prompt"
    if (
        lowered_id in {"prompt", "positive_prompt", "positive"}
        or "positive prompt" in display_lower
    ):
        return "positive_prompt"
    return _DIRECT_ROLE_BY_KEY.get(lowered_id)


def _polarity_from_text(text: str) -> str | None:
    has_pos = "positive" in text
    has_neg = "negative" in text
    if has_pos and not has_neg:
        return "positive"
    if has_neg and not has_pos:
        return "negative"
    return None


def _is_generic_display_name(
    raw_display: str,
    *,
    internal_id: str,
    mapped_input: str | None,
) -> bool:
    if not raw_display:
        return True
    lowered = raw_display.lower()
    if lowered == internal_id.lower():
        return True
    if mapped_input and lowered == mapped_input.lower():
        return True
    return lowered in _GENERIC_INPUT_NAMES


def _mapped_input_name(node_mappings: Mapping[str, Any], internal_id: str) -> str | None:
    ref = node_mappings.get(internal_id)
    if isinstance(ref, Mapping) and isinstance(ref.get("input"), str):
        return ref["input"]
    return None


def _find_duplicate_mapped_inputs(
    parameters: Sequence[Mapping[str, Any]],
    node_mappings: Mapping[str, Any],
) -> set[str]:
    counts: dict[str, int] = {}
    for entry in parameters:
        if not isinstance(entry, Mapping):
            continue
        internal_id = str(entry.get("internal_id") or entry.get("internalId") or "").strip()
        input_name = _mapped_input_name(node_mappings, internal_id)
        if input_name:
            counts[input_name] = counts.get(input_name, 0) + 1
    return {key for key, count in counts.items() if count > 1}


def _collect_upstream_nodes(
    workflow: Mapping[str, Any],
    seeds: set[str],
) -> set[str]:
    visited: set[str] = set()
    stack = list(seeds)
    while stack:
        current = stack.pop()
        if current in visited:
            continue
        visited.add(current)
        node = workflow.get(current)
        if not isinstance(node, Mapping):
            continue
        inputs = node.get("inputs")
        if not isinstance(inputs, Mapping):
            continue
        for value in inputs.values():
            ref_id = _link_node_id(value)
            if ref_id is not None and ref_id not in visited:
                stack.append(ref_id)
    return visited


def _link_node_id(value: Any) -> str | None:
    if isinstance(value, list | tuple) and len(value) >= 2 and isinstance(value[0], str | int):
        node_id = str(value[0]).strip()
        return node_id or None
    return None


__all__ = [
    "ParameterSemantics",
    "analyze_comfyui_workflow_prompt_polarity",
    "enrich_parameter_records",
    "infer_comfyui_input_semantics",
]
