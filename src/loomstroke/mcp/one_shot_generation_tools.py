"""One call from an AI Effect preset (or layer) to finished generation output.

Chat clients such as Gemini ask the user before every tool call that is not
read-only, so the usual apply preset -> set state -> submit -> wait sequence
costs several approvals. This tool asks LoomStroke's own confirmation once
for the whole sequence and reuses the existing service steps unchanged.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from jsonschema import Draft202012Validator

from . import job_wait_tools
from .editing_common import invalid
from .preview_image_content import DEFAULT_MAX_DIMENSION, MAX_MAX_DIMENSION, MIN_MAX_DIMENSION
from .safety import (
    SafetyOverride,
    current_safety_override,
    requires_confirmation_for_operation,
    safety_override,
)
from .types import McpStructuredError, McpToolSpec, ReasonCode

TOOL_NAME = "loomstroke_generate_with_preset"

# Steps covered by this tool's single confirmation.
_INNER_OPERATIONS = frozenset({"loomstroke_apply_ai_effect_preset", "loomstroke_submit_generation"})
_SUBMIT_KEYS = (
    "paramValues",
    "slotRefs",
    "targetServerId",
    "outputModeOverride",
    "applyToCanvas",
    "forceRegenerate",
)

TOOLS = (
    McpToolSpec(
        TOOL_NAME,
        "Generate an image with an AI Effect preset in ONE call: creates the AI Effect "
        "layer from presetId (or reuses layerId), applies paramValues/slotRefs, submits "
        "the generation, waits, and returns preview images. Prefer this over calling "
        "apply_ai_effect_preset, set_ai_effect_layer_state, submit_generation and "
        "wait_job separately. Get presetId from loomstroke_list_ai_effect_presets and "
        "parameter names from loomstroke_get_ai_effect_preset_detail or "
        "loomstroke_get_ai_effect_layer_state; do not invent them. If the result is "
        "not completed, check job.status and use loomstroke_wait_job with job.jobId.",
        {
            "type": "object",
            "properties": {
                "presetId": {"type": "string", "minLength": 1},
                "layerId": {"type": "string", "minLength": 1},
                "paramValues": {"type": "object"},
                "slotRefs": {"type": "object"},
                "targetServerId": {"type": ["string", "null"]},
                "outputModeOverride": {
                    "type": ["string", "null"],
                    "enum": ["self", "new_layer_above", None],
                },
                "applyToCanvas": {"type": "boolean", "default": True},
                "forceRegenerate": {"type": "boolean", "default": False},
                "layerReadyTimeoutMs": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 30000,
                    "default": 10000,
                },
                "timeoutMs": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 300000,
                    "default": 120000,
                },
                "includePreview": {"type": "boolean", "default": True},
                "maxDimension": {
                    "type": "integer",
                    "minimum": MIN_MAX_DIMENSION,
                    "maximum": MAX_MAX_DIMENSION,
                    "default": DEFAULT_MAX_DIMENSION,
                },
                "maxPreviewImages": {
                    "type": "integer",
                    "minimum": job_wait_tools.MIN_MAX_PREVIEW_IMAGES,
                    "maximum": job_wait_tools.MAX_MAX_PREVIEW_IMAGES,
                    "default": job_wait_tools.DEFAULT_MAX_PREVIEW_IMAGES,
                },
            },
            "oneOf": [{"required": ["presetId"]}, {"required": ["layerId"]}],
            "additionalProperties": False,
        },
        destructive=True,
        external=True,
    ),
)
TOOL_BY_NAME = {spec.name: spec for spec in TOOLS}
_VALIDATOR = Draft202012Validator({"type": "object", **TOOLS[0].input_schema})


async def generate_with_preset(
    service: Any, arguments: Mapping[str, Any]
) -> tuple[dict[str, Any], list[bytes]]:
    args = dict(arguments)
    error = next(_VALIDATOR.iter_errors(args), None)
    if error is not None:
        path = ".".join(str(part) for part in error.absolute_path) or "presetId"
        raise invalid(f"Invalid '{path}': schema rule '{error.validator}' failed.", path)

    service.safety.require_external_services()
    await service.safety.require_confirmation(TOOL_NAME, _confirmation_details(args))

    with safety_override(_inner_steps_confirmed(service)):
        layer_id = args.get("layerId")
        applied: dict[str, Any] | None = None
        if layer_id is None:
            applied = await service.apply_ai_effect_preset(
                {"presetId": args["presetId"], "waitForStateMs": 0}
            )
            layer_id = applied["layerId"]
            ready = await service.wait_layer_ready(
                {
                    "layerId": layer_id,
                    "timeoutMs": args.get("layerReadyTimeoutMs", 10000),
                    "includeState": False,
                }
            )
            if not ready.get("ready"):
                raise McpStructuredError(
                    ReasonCode.CONFLICT,
                    "The AI Effect layer was created but is not ready yet.",
                    details={
                        "layerId": layer_id,
                        "retryWith": {"tool": TOOL_NAME, "layerId": layer_id},
                    },
                )
        submit = {key: args[key] for key in _SUBMIT_KEYS if key in args}
        submit.update(
            layerId=layer_id,
            waitForCompletion=True,
            timeoutMs=args.get("timeoutMs", 120000),
            includePreview=args.get("includePreview", True),
            maxDimension=args.get("maxDimension", DEFAULT_MAX_DIMENSION),
            maxPreviewImages=args.get(
                "maxPreviewImages", job_wait_tools.DEFAULT_MAX_PREVIEW_IMAGES
            ),
        )
        job, images = await job_wait_tools.submit_generation_with_options(service, submit)

    payload: dict[str, Any] = {
        "layerId": layer_id,
        "createdLayer": applied is not None,
        "job": job,
        "completed": job.get("status") == "completed",
    }
    if applied is not None:
        payload["presetId"] = applied["presetId"]
    return payload, images


def _confirmation_details(args: Mapping[str, Any]) -> dict[str, Any]:
    params = args.get("paramValues") if isinstance(args.get("paramValues"), Mapping) else {}
    details = {
        "presetId": args.get("presetId"),
        "layerId": args.get("layerId"),
        "applyToCanvas": bool(args.get("applyToCanvas", True)),
        "paramKeys": sorted(str(key) for key in params),
        "payloadOmitted": True,
    }
    return {key: value for key, value in details.items() if value is not None}


def _inner_steps_confirmed(service: Any) -> SafetyOverride:
    """Keep the active roots and rules, minus the steps confirmed above."""
    outer = current_safety_override()
    settings = service.safety.settings

    def requires(operation: str) -> bool:
        if operation in _INNER_OPERATIONS:
            return False
        if outer is not None:
            return outer.requires_confirmation(operation)
        return requires_confirmation_for_operation(settings, operation)

    return SafetyOverride(
        roots=tuple(service.safety.roots),
        requires_confirmation=requires,
        confirmation_callback=service.safety.confirmation_callback,
        skip_hard_confirmations=service.safety.hard_confirmations_skipped,
    )


__all__ = ["TOOLS", "TOOL_BY_NAME", "TOOL_NAME", "generate_with_preset"]
