"""Generate one image per comic panel through the production generation adapter.

Each panel gets its own prompt and its own external request. A panel that fails is
reported as failed with no asset; no placeholder is invented, and the result carries the
arguments to retry only the failed panels. The assets it returns plug straight into
`compose_page` / `place_images`.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from jsonschema import Draft202012Validator

from .editing_common import invalid
from .panel_image_generation_job import identity, start_batch, wait_for_batch
from .production_generation_adapter import install_production_generation_adapter
from .types import McpStructuredError, McpToolSpec, ReasonCode

TOOL_NAME = "loomstroke_generate_panel_images"
SCHEMA_VERSION = "mcp.panel_image_generation.v1"
MAX_PANELS = 32
MAX_ATTEMPTS = 3
_ID = {"type": "string", "minLength": 1, "maxLength": 256}
_PROMPT = {"type": "string", "minLength": 1, "maxLength": 8000}
_PARAMETERS = {"type": "object", "additionalProperties": True}
_GENERATION = {
    "type": "object",
    "required": ["presetId", "promptParameterId"],
    "description": "The AI Effect preset every panel uses. promptParameterId names the "
    "preset parameter that receives each panel's prompt. Inspect presets with "
    "loomstroke_list_ai_effect_presets and loomstroke_get_ai_effect_preset_detail; do not "
    "guess ids.",
    "properties": {
        "presetId": _ID,
        "promptParameterId": _ID,
        "parameters": _PARAMETERS,
        "slotAssets": {"type": "object", "additionalProperties": _ID},
        "targetServerId": _ID,
        "endpointUrl": {"type": "string", "minLength": 1, "maxLength": 2048},
    },
    "additionalProperties": False,
}
_PANEL = {
    "type": "object",
    "required": ["prompt"],
    "properties": {
        "planPanelId": _ID,
        "templateSlot": {"type": "integer", "minimum": 1, "maximum": MAX_PANELS},
        "prompt": _PROMPT,
        "parameters": _PARAMETERS,
        "slotAssets": {
            "type": "object",
            "additionalProperties": _ID,
            "description": "Reference images for this panel only; merged over "
            "generation.slotAssets.",
        },
    },
    "additionalProperties": False,
}
INPUT_SCHEMA: dict[str, Any] = {
    "required": ["generation", "panels"],
    "properties": {
        "generation": _GENERATION,
        "panels": {"type": "array", "minItems": 1, "maxItems": MAX_PANELS, "items": _PANEL},
        "stylePrompt": {
            **_PROMPT,
            "description": "Appended to every panel prompt to keep characters and style "
            "consistent.",
        },
        "maxAttempts": {"type": "integer", "minimum": 1, "maximum": MAX_ATTEMPTS, "default": 1},
        "dryRun": {
            "type": "boolean",
            "default": False,
            "description": "Validate the preset and every panel without sending anything.",
        },
        "waitForCompletion": {
            "type": "boolean",
            "default": True,
            "description": "false returns a jobId at once; collect the result with "
            "loomstroke_wait_job. Use it for several panels, which can outlast a client "
            "request timeout.",
        },
    },
    "additionalProperties": False,
}

TOOLS = (
    McpToolSpec(
        TOOL_NAME,
        "Generate one image per comic panel with an AI Effect preset. This calls an external "
        "image service, which may cost money: it needs privacy/allow_external_services and "
        "asks for confirmation once with the number of requests. Every panel is validated "
        "before anything is sent. Each panel gets its own prompt and request, in order. A "
        "failed panel is returned as failed with no assetId (nothing is substituted) and "
        "retryArguments repeats only the failed panels. composePanels lists planPanelId, "
        "templateSlot and assetId for the finished panels, ready to merge into the panels "
        "of loomstroke_preview_panel_edit action compose_page. The document is not changed. "
        "The batch is a job: the result carries jobId, and loomstroke_wait_job, "
        "loomstroke_get_job_status and loomstroke_cancel_job work on it, so a timed-out "
        "call is collected instead of sent again.",
        INPUT_SCHEMA,
        destructive=False,
        external=True,
    ),
)
_VALIDATOR = Draft202012Validator({"type": "object", **INPUT_SCHEMA})


def _validated_arguments(arguments: Mapping[str, Any]) -> dict[str, Any]:
    args = dict(arguments)
    error = next(_VALIDATOR.iter_errors(args), None)
    if error is not None:
        path = ".".join(str(part) for part in error.absolute_path) or "arguments"
        raise invalid(f"Invalid '{path}': schema rule '{error.validator}' failed.", path)
    panels = args["panels"]
    if any(not panel["prompt"].strip() for panel in panels):
        raise invalid("Every panel needs a non-empty prompt.", "panels")
    for key in ("planPanelId", "templateSlot"):
        values = [panel[key] for panel in panels if key in panel]
        if len(set(values)) != len(values):
            raise invalid(f"{key} values must be unique.", "panels")
    args["panels"] = _with_template_slots(panels)
    return args


def _with_template_slots(panels: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Give every panel a slot now, so a retry of some panels keeps their positions.

    Panels without one take the smallest unused numbers in input order.
    """

    used = {panel["templateSlot"] for panel in panels if "templateSlot" in panel}
    free = (slot for slot in range(1, len(panels) + len(used) + 1) if slot not in used)
    return [
        dict(panel) if "templateSlot" in panel else {**panel, "templateSlot": next(free)}
        for panel in panels
    ]


def _request(args: Mapping[str, Any], panel: Mapping[str, Any]) -> dict[str, Any]:
    generation = dict(args["generation"])
    for key in ("parameters", "slotAssets"):
        merged = {**dict(generation.get(key) or {}), **dict(panel.get(key) or {})}
        if merged or key in generation:
            generation[key] = merged
    prompt = panel["prompt"].strip()
    style = str(args.get("stylePrompt") or "").strip()
    return {
        "source": "production_recipe_runner",
        "brief": f"{prompt}\n{style}" if style else prompt,
        "constraints": {"generation": generation},
        "applyToCanvas": False,
    }


def _preflight(
    adapter: Any, args: Mapping[str, Any]
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Validate every panel locally so one bad entry stops the batch before any request."""

    requests = []
    destination = {}
    for index, panel in enumerate(args["panels"]):
        request = _request(args, panel)
        try:
            prepared = adapter.validate_production_request(request)
            if index == 0:
                destination = adapter.panel_confirmation_destination(prepared)
        except McpStructuredError as exc:
            raise McpStructuredError(
                exc.reason_code,
                f"Panel {index}: {exc.message}",
                details={**exc.details, "panel": identity(index, panel)},
                code=exc.code,
            ) from exc
        requests.append(request)
    return requests, destination


async def generate_panel_images(service: Any, arguments: Mapping[str, Any]) -> dict[str, Any]:
    args = _validated_arguments(arguments)
    service.safety.require_external_services()
    adapter = install_production_generation_adapter(service)
    requests, destination = _preflight(adapter, args)
    attempts = args.get("maxAttempts", 1)
    panels = args["panels"]
    base = {
        "schemaVersion": SCHEMA_VERSION,
        "presetId": args["generation"]["presetId"],
        "maxAttempts": attempts,
        "requestCount": len(panels) * attempts,
    }
    if args.get("dryRun"):
        return {
            **base,
            "dryRun": True,
            "panels": [
                {**identity(index, panel), "status": "validated"}
                for index, panel in enumerate(panels)
            ],
        }
    await service.safety.require_confirmation(
        TOOL_NAME,
        {
            "presetId": base["presetId"],
            **destination,
            "panelCount": len(panels),
            "maxAttempts": attempts,
            # Upper bound on external requests this approval covers.
            "requestCount": base["requestCount"],
            "externalService": True,
        },
    )
    service.safety.require_external_services()
    if destination:
        prepared = adapter.validate_production_request(requests[0])
        if adapter.panel_confirmation_destination(prepared) != destination:
            raise McpStructuredError(
                ReasonCode.CONFLICT,
                "The ComfyUI destination changed while waiting for confirmation.",
            )
        for request in requests:
            request["_approvedComfyuiUrl"] = destination.get("endpointUrl")
    job, task = start_batch(service, adapter, base, args, requests)
    if not args.get("waitForCompletion", True):
        return dict(job.result or {})
    return await wait_for_batch(job, task)


__all__ = ["INPUT_SCHEMA", "SCHEMA_VERSION", "TOOLS", "TOOL_NAME", "generate_panel_images"]
