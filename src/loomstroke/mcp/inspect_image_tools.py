"""Read-only visual inspection returned as a standard MCP image content block."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from jsonschema import Draft202012Validator

from .editing_common import invalid
from .preview_image_content import (
    DEFAULT_MAX_DIMENSION,
    MAX_MAX_DIMENSION,
    MIN_MAX_DIMENSION,
    PreviewImageError,
    preview_image,
)
from .types import McpStructuredError, McpToolSpec, ReasonCode

TOOL_NAME = "loomstroke_inspect_image"
SCHEMA_VERSION = "mcp.inspect_image.v1"
_ID = {"type": "string", "minLength": 1, "maxLength": 256}

TOOLS = (
    McpToolSpec(
        TOOL_NAME,
        "Look at a registered asset, a page, or one comic panel. Returns a PNG as an MCP "
        "image content block plus JSON metadata; nothing is written, registered, or changed. "
        "Pass assetId for an asset, or pageId (omit for the active page) for the composited "
        "page. panelId crops the active page to that panel's bounds. The image is shrunk to "
        "fit maxDimension on its long side and never enlarged. Map a returned pixel back to "
        "the source with cropRect.x + px * scale.x (and y likewise). Page results include "
        "revision for loomstroke_preview_panel_edit expectedRevision.",
        {
            "properties": {
                "assetId": _ID,
                "pageId": _ID,
                "panelId": _ID,
                "maxDimension": {
                    "type": "integer",
                    "minimum": MIN_MAX_DIMENSION,
                    "maximum": MAX_MAX_DIMENSION,
                    "default": DEFAULT_MAX_DIMENSION,
                },
            },
            "not": {
                "anyOf": [{"required": ["assetId", "pageId"]}, {"required": ["assetId", "panelId"]}]
            },
            "additionalProperties": False,
        },
        read_only=True,
    ),
)
TOOL_BY_NAME = {spec.name: spec for spec in TOOLS}
_VALIDATOR = Draft202012Validator({"type": "object", **TOOLS[0].input_schema})


def inspect_image(service: Any, arguments: Mapping[str, Any]) -> tuple[dict[str, Any], bytes]:
    """Return (metadata, png). The caller attaches the PNG as an image content block."""

    args = dict(arguments)
    error = next(_VALIDATOR.iter_errors(args), None)
    if error is not None:
        path = ".".join(str(part) for part in error.absolute_path) or "arguments"
        raise invalid(f"Invalid '{path}': schema rule '{error.validator}' failed.", path)
    max_dimension = args.get("maxDimension", DEFAULT_MAX_DIMENSION)
    if "assetId" in args:
        return _inspect_asset(service, args["assetId"], max_dimension)
    return _inspect_page(service, args.get("pageId"), args.get("panelId"), max_dimension)


def _inspect_asset(service: Any, asset_id: str, max_dimension: int) -> tuple[dict[str, Any], bytes]:
    if service._asset_record(asset_id) is None:
        raise service._not_found("asset", asset_id)
    image = _preview(service._asset_bytes(asset_id), max_dimension, None)
    return (
        {
            "schemaVersion": SCHEMA_VERSION,
            "target": {"kind": "asset", "assetId": asset_id},
            **_image_fields(image),
        },
        image.png,
    )


def _inspect_page(
    service: Any, page_id: str | None, panel_id: str | None, max_dimension: int
) -> tuple[dict[str, Any], bytes]:
    active_page_id = service._active_page_id()
    on_active_page = page_id is None or page_id == active_page_id
    bounds = None
    if panel_id is not None:
        if not on_active_page:
            raise invalid("panelId can only crop the active page.", "panelId")
        bounds = _panel_bounds(service, panel_id)
    # The active page is the live scene. Resolving it by id would build a snapshot of
    # every page in the document first.
    scene = service._resolve_scene_for_arguments({} if on_active_page else {"pageId": page_id})
    # Render only: unlike loomstroke_render_preview this registers no asset and no job.
    png, render = service._render_scene_to_png(scene)
    if bounds is not None and (scene.width, scene.height) != _png_size(png):
        raise McpStructuredError(
            ReasonCode.BACKEND_FAILED, "Rendered page size does not match the page."
        )
    image = _preview(png, max_dimension, bounds)
    target: dict[str, Any] = {
        "kind": "panel" if panel_id is not None else "page",
        "pageId": page_id or active_page_id,
    }
    if panel_id is not None:
        target["panelId"] = panel_id
    return (
        {
            "schemaVersion": SCHEMA_VERSION,
            "target": target,
            **_image_fields(image),
            "revision": _revision(service) if on_active_page else None,
            "backend": render.get("backend"),
            "warnings": list(render.get("warnings", [])),
        },
        image.png,
    )


def _panel_bounds(service: Any, panel_id: str) -> tuple[float, float, float, float]:
    from .panel_frame_changeset import frame_geometry_summary  # noqa: PLC0415 - Qt-heavy import
    from .vector_editing import canvas_for  # noqa: PLC0415

    for panel in frame_geometry_summary(canvas_for(service))["panels"]:
        if panel["panelId"] == panel_id:
            x, y, width, height = panel["bounds"]
            return float(x), float(y), float(width), float(height)
    raise service._not_found("panel", panel_id)


def _revision(service: Any) -> str | None:
    try:
        return service.get_edit_context({"includeThumbnail": False})["contextDigest"]
    except McpStructuredError:
        return None


def _png_size(png: bytes) -> tuple[int, int]:
    if len(png) < 24 or png[:8] != b"\x89PNG\r\n\x1a\n":
        raise McpStructuredError(
            ReasonCode.BACKEND_FAILED, "Rendered page image is not a valid PNG."
        )
    return int.from_bytes(png[16:20], "big"), int.from_bytes(png[20:24], "big")


def _preview(png: bytes, max_dimension: int, bounds: Any):
    try:
        return preview_image(png, max_dimension=max_dimension, crop_bounds=bounds)
    except PreviewImageError as exc:
        raise McpStructuredError(
            ReasonCode.BACKEND_FAILED, f"Inspection image is unavailable: {exc}."
        ) from exc


def _image_fields(image: Any) -> dict[str, Any]:
    return {
        "mimeType": "image/png",
        # content[0] is this JSON; content[1] is the PNG image block.
        "imageContentIndex": 1,
        **image.metadata(),
    }


__all__ = ["SCHEMA_VERSION", "TOOLS", "TOOL_BY_NAME", "TOOL_NAME", "inspect_image"]
