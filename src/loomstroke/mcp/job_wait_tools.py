"""Single and batch MCP job wait helpers with optional inline image previews."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from typing import Any

from jsonschema import Draft202012Validator

from .editing_common import invalid
from .preview_image_content import (
    DEFAULT_MAX_DIMENSION,
    MAX_MAX_DIMENSION,
    MIN_MAX_DIMENSION,
    PreviewImageError,
    preview_image,
    valid_max_dimension,
)
from .types import McpStructuredError, McpToolSpec

TOOL_NAME = "loomstroke_wait_jobs"
DEFAULT_MAX_PREVIEW_IMAGES = 4
MIN_MAX_PREVIEW_IMAGES = 1
MAX_MAX_PREVIEW_IMAGES = 16
MAX_BATCH_JOB_IDS = 64

_WAIT_OPTION_KEYS = frozenset(
    {
        "waitForCompletion",
        "timeoutMs",
        "pollIntervalMs",
        "includePreview",
        "maxDimension",
        "maxPreviewImages",
    }
)

TOOLS = (
    McpToolSpec(
        TOOL_NAME,
        "Wait for multiple MCP-visible jobs in one call (waitMode='all' or 'any') "
        "and optionally return inline PNG previews for completed output assets.",
        {
            "type": "object",
            "required": ["jobIds"],
            "properties": {
                "jobIds": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1, "maxLength": 256},
                    "minItems": 1,
                    "maxItems": MAX_BATCH_JOB_IDS,
                    "uniqueItems": True,
                },
                "waitMode": {
                    "type": "string",
                    "enum": ["all", "any"],
                    "default": "all",
                },
                "timeoutMs": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 300000,
                    "default": 30000,
                },
                "pollIntervalMs": {
                    "type": "integer",
                    "minimum": 25,
                    "maximum": 5000,
                    "default": 250,
                },
                "includePreview": {"type": "boolean", "default": False},
                "maxDimension": {
                    "type": "integer",
                    "minimum": MIN_MAX_DIMENSION,
                    "maximum": MAX_MAX_DIMENSION,
                    "default": DEFAULT_MAX_DIMENSION,
                },
                "maxPreviewImages": {
                    "type": "integer",
                    "minimum": MIN_MAX_PREVIEW_IMAGES,
                    "maximum": MAX_MAX_PREVIEW_IMAGES,
                    "default": DEFAULT_MAX_PREVIEW_IMAGES,
                },
            },
            "additionalProperties": False,
        },
        read_only=True,
    ),
)
TOOL_BY_NAME = {spec.name: spec for spec in TOOLS}
_WAIT_JOBS_VALIDATOR = Draft202012Validator({"type": "object", **TOOLS[0].input_schema})


async def wait_job_with_previews(
    service: Any,
    arguments: Mapping[str, Any],
) -> tuple[dict[str, Any], list[bytes]]:
    """Wait for one job and optionally attach inline PNG previews of its result assets."""

    include_preview, max_dimension, max_preview_images = _parse_preview_options(arguments)
    result = await service.wait_job(arguments)
    if not include_preview:
        return result, []

    previews, images, warnings = _collect_job_previews(
        service,
        jobs=[result],
        max_dimension=max_dimension,
        max_preview_images=max_preview_images,
        include_job_id=False,
    )
    enriched = {
        **result,
        "previews": previews,
        **({"previewWarnings": warnings} if warnings else {}),
    }
    return enriched, images


async def wait_jobs(
    service: Any,
    arguments: Mapping[str, Any],
) -> tuple[dict[str, Any], list[bytes]]:
    """Wait for multiple jobs together and optionally attach inline PNG previews."""

    args = dict(arguments)
    error = next(_WAIT_JOBS_VALIDATOR.iter_errors(args), None)
    if error is not None:
        path = ".".join(str(part) for part in error.absolute_path) or "arguments"
        raise invalid(f"Invalid '{path}': schema rule '{error.validator}' failed.", path)

    job_ids = [str(item) for item in args["jobIds"]]
    wait_mode = str(args.get("waitMode", "all"))
    timeout_ms = int(args.get("timeoutMs", 30000))
    poll_ms = int(args.get("pollIntervalMs", 250))
    include_preview = bool(args.get("includePreview", False))
    max_dimension = int(args.get("maxDimension", DEFAULT_MAX_DIMENSION))
    max_preview_images = int(args.get("maxPreviewImages", DEFAULT_MAX_PREVIEW_IMAGES))

    terminal_statuses = service._TERMINAL_JOB_STATUSES
    # Fail fast before sleeping if any requested jobId does not exist.
    jobs = [service.get_job_status(job_id) for job_id in job_ids]

    loop = asyncio.get_running_loop()
    started = loop.time()
    deadline = started + (timeout_ms / 1000)
    timed_out = False

    while True:
        jobs = [service.get_job_status(job_id) for job_id in job_ids]
        terminal_flags = [str(job.get("status") or "") in terminal_statuses for job in jobs]
        done = all(terminal_flags) if wait_mode == "all" else any(terminal_flags)
        now = loop.time()
        if done:
            break
        if timeout_ms == 0 or now >= deadline:
            timed_out = True
            break
        await asyncio.sleep(min(poll_ms / 1000, max(0.0, deadline - now)))

    waited_ms = int(max(0.0, loop.time() - started) * 1000)
    terminal_flags = [str(job.get("status") or "") in terminal_statuses for job in jobs]
    summary = _summarize_jobs(jobs, terminal_statuses)

    payload: dict[str, Any] = {
        "waitMode": wait_mode,
        "jobs": jobs,
        "summary": summary,
        "allTerminal": all(terminal_flags),
        "anyTerminal": any(terminal_flags),
        "timedOut": timed_out,
        "waitedMs": waited_ms,
    }
    images: list[bytes] = []
    if include_preview:
        previews, images, warnings = _collect_job_previews(
            service,
            jobs=jobs,
            max_dimension=max_dimension,
            max_preview_images=max_preview_images,
            include_job_id=True,
        )
        payload["previews"] = previews
        if warnings:
            payload["previewWarnings"] = warnings
    return payload, images


async def submit_generation_with_options(
    service: Any,
    arguments: Mapping[str, Any],
) -> tuple[dict[str, Any], list[bytes]]:
    """Submit a generation job and optionally wait and attach inline PNG previews."""

    wait_for_completion = _parse_bool_arg(arguments, "waitForCompletion", default=False)
    include_preview, max_dimension, max_preview_images = _parse_preview_options(arguments)
    if include_preview and not wait_for_completion:
        raise invalid(
            "'includePreview' requires 'waitForCompletion=true' on loomstroke_submit_generation.",
            "includePreview",
        )

    wait_args: dict[str, Any] = {}
    if wait_for_completion:
        for key in ("timeoutMs", "pollIntervalMs"):
            if key in arguments:
                wait_args[key] = arguments[key]
        wait_args["includePreview"] = include_preview
        wait_args["maxDimension"] = max_dimension
        wait_args["maxPreviewImages"] = max_preview_images

    submit_args = {key: value for key, value in arguments.items() if key not in _WAIT_OPTION_KEYS}
    submitted = await service.submit_generation(submit_args)
    if not wait_for_completion:
        return submitted, []

    wait_args["jobId"] = submitted["jobId"]
    return await wait_job_with_previews(service, wait_args)


def _parse_bool_arg(arguments: Mapping[str, Any], key: str, *, default: bool) -> bool:
    if key not in arguments:
        return default
    raw = arguments[key]
    if not isinstance(raw, bool):
        raise invalid(f"'{key}' must be a boolean.", key)
    return raw


def _parse_preview_options(arguments: Mapping[str, Any]) -> tuple[bool, int, int]:
    include_preview = _parse_bool_arg(arguments, "includePreview", default=False)
    raw_dim = arguments.get("maxDimension", DEFAULT_MAX_DIMENSION)
    if not valid_max_dimension(raw_dim):
        raise invalid(
            f"'maxDimension' must be an integer between {MIN_MAX_DIMENSION} "
            f"and {MAX_MAX_DIMENSION}.",
            "maxDimension",
        )
    raw_limit = arguments.get("maxPreviewImages", DEFAULT_MAX_PREVIEW_IMAGES)
    if type(raw_limit) is not int or not (
        MIN_MAX_PREVIEW_IMAGES <= raw_limit <= MAX_MAX_PREVIEW_IMAGES
    ):
        raise invalid(
            f"'maxPreviewImages' must be an integer between {MIN_MAX_PREVIEW_IMAGES} "
            f"and {MAX_MAX_PREVIEW_IMAGES}.",
            "maxPreviewImages",
        )
    return include_preview, int(raw_dim), int(raw_limit)


def _collect_job_previews(
    service: Any,
    *,
    jobs: Sequence[Mapping[str, Any]],
    max_dimension: int,
    max_preview_images: int,
    include_job_id: bool,
) -> tuple[list[dict[str, Any]], list[bytes], list[dict[str, Any]]]:
    previews: list[dict[str, Any]] = []
    images: list[bytes] = []
    warnings: list[dict[str, Any]] = []

    for job in jobs:
        if len(images) >= max_preview_images:
            break
        if str(job.get("status") or "") != "completed":
            continue
        job_id = str(job.get("jobId") or "")
        asset_ids = job.get("resultAssetIds") or []
        for raw_asset_id in asset_ids:
            if len(images) >= max_preview_images:
                break
            asset_id = str(raw_asset_id)
            try:
                raw_bytes = service._asset_bytes(asset_id)
                rendered = preview_image(raw_bytes, max_dimension=max_dimension)
            except (McpStructuredError, PreviewImageError) as exc:
                warnings.append(
                    {
                        "jobId": job_id,
                        "assetId": asset_id,
                        "message": str(exc),
                    }
                )
                continue
            images.append(rendered.png)
            entry: dict[str, Any] = {
                "assetId": asset_id,
                "mimeType": "image/png",
                # content[0] is JSON text; images start at index 1.
                "imageContentIndex": len(images),
                **rendered.metadata(),
            }
            if include_job_id:
                entry["jobId"] = job_id
            previews.append(entry)

    return previews, images, warnings


def _summarize_jobs(
    jobs: Sequence[Mapping[str, Any]],
    terminal_statuses: frozenset[str] | set[str],
) -> dict[str, int]:
    completed = 0
    failed = 0
    cancelled = 0
    pending = 0
    for job in jobs:
        status = str(job.get("status") or "")
        if status == "completed":
            completed += 1
        elif status == "failed":
            failed += 1
        elif status == "cancelled":
            cancelled += 1
        elif status not in terminal_statuses:
            pending += 1
    return {
        "total": len(jobs),
        "completed": completed,
        "failed": failed,
        "cancelled": cancelled,
        "pending": pending,
    }


__all__ = [
    "DEFAULT_MAX_PREVIEW_IMAGES",
    "MAX_BATCH_JOB_IDS",
    "MAX_MAX_PREVIEW_IMAGES",
    "MIN_MAX_PREVIEW_IMAGES",
    "TOOLS",
    "TOOL_BY_NAME",
    "TOOL_NAME",
    "submit_generation_with_options",
    "wait_job_with_previews",
    "wait_jobs",
]
