"""Write a batch of PNG files and retain its outcome on failure or cancellation."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from loomstroke.io.atomic_export_writer import write_atomically
from loomstroke.ui.canvas.render_scene import RenderSceneSnapshot

from .types import JobRecord, McpStructuredError, ReasonCode

if TYPE_CHECKING:
    from .service import LoomStrokeMcpService


async def run_batch_render(
    service: LoomStrokeMcpService, arguments: Mapping[str, Any]
) -> dict[str, Any]:
    output_directory = service._required_str(arguments, "outputDirectory")
    page_ids = arguments.get("pageIds")
    requested_page_ids = [str(item) for item in page_ids] if isinstance(page_ids, list) else []
    include_roles = service._optional_role_list(arguments, "includeRoles")
    exclude_roles = service._optional_role_list(arguments, "excludeRoles")
    overwrite = bool(arguments.get("overwrite", False))
    pattern = str(arguments.get("fileNamePattern") or "{page_id}.png")
    template = service._batch_render_template(pattern)
    await service.safety.require_confirmation(
        "loomstroke_batch_render",
        {
            "outputDirectory": output_directory,
            "pageIds": requested_page_ids,
            "includeRoles": sorted(include_roles) if include_roles is not None else None,
            "excludeRoles": sorted(exclude_roles) if exclude_roles is not None else None,
            "overwrite": overwrite,
        },
    )
    job = JobRecord(
        job_id=f"job_{uuid.uuid4().hex}",
        job_class="batch_render",
        status="running",
        progress=0.0,
        metadata={"source": "mcp"},
    )
    service._jobs[job.job_id] = job
    outputs: list[dict[str, Any]] = []

    def cancel() -> bool:
        _finish_error(job, outputs, _cancelled())
        return True

    job.cancel = cancel
    try:
        scenes = list(
            service._batch_scenes(
                requested_page_ids,
                include_roles=include_roles,
                exclude_roles=exclude_roles,
            )
        )
        if not scenes:
            raise McpStructuredError(
                ReasonCode.NOT_FOUND,
                "No pages are available for batch render.",
                details={"pageIds": requested_page_ids},
            )
        file_names = service._batch_render_file_names(template, [page_id for page_id, _ in scenes])
        for index, ((page_id, scene), file_name) in enumerate(zip(scenes, file_names, strict=True)):
            # Each page finishes on the render thread before another request can cancel the job.
            await asyncio.sleep(0)
            if job.status == "cancelled":
                raise _cancelled()
            target = service.safety.validate_output_path(
                Path(output_directory) / file_name, overwrite=overwrite, allowed_suffixes=(".png",)
            )
            _write_page(service, job, outputs, page_id, scene, target)
            job.progress = (index + 1) / len(scenes)
            job.touch()
        job.status = "completed"
        job.progress = 1.0
    except asyncio.CancelledError:
        _finish_error(job, outputs, _cancelled())
        raise
    except McpStructuredError as error:
        raise _finish_error(job, outputs, error) from error
    except Exception as error:
        failure = McpStructuredError(
            ReasonCode.BACKEND_FAILED,
            "Batch render failed.",
            details={"errorType": type(error).__name__},
        )
        raise _finish_error(job, outputs, failure) from error
    finally:
        job.cancel = None
        job.touch()
    return {"job": job.to_schema(), "outputs": outputs}


def _write_page(
    service: LoomStrokeMcpService,
    job: JobRecord,
    outputs: list[dict[str, Any]],
    page_id: str,
    scene: RenderSceneSnapshot,
    target: Path,
) -> None:
    png_bytes, metadata = service._render_scene_to_png(scene)
    output = {
        "pageId": page_id,
        "path": str(target),
        "assetId": None,
        "warnings": list(metadata.get("warnings", []) or []),
    }
    write_atomically(target, lambda tmp: tmp.write_bytes(png_bytes))
    # Preserve the file location even if the separate asset registration fails.
    outputs.append(output)
    asset_id = service._register_generated_asset(
        png_bytes,
        source="batch_render",
        dimensions={"width": scene.width, "height": scene.height},
        metadata={"pageId": page_id, **metadata},
    )
    job.result_asset_ids.append(asset_id)
    output["assetId"] = asset_id


def _cancelled() -> McpStructuredError:
    return McpStructuredError(ReasonCode.CANCELLED, "Batch render was cancelled.")


def _finish_error(
    job: JobRecord, outputs: list[dict[str, Any]], error: McpStructuredError
) -> McpStructuredError:
    completed_outputs = [dict(output) for output in outputs]
    failure = McpStructuredError(
        error.reason_code,
        error.message,
        code=error.code,
        details={**error.details, "jobId": job.job_id, "outputs": completed_outputs},
    )
    job.status = "cancelled" if error.reason_code == ReasonCode.CANCELLED.value else "failed"
    if job.status == "cancelled":
        job.progress = None
    job.result = {
        "outputs": completed_outputs,
        "error": {
            "reasonCode": error.reason_code,
            "message": error.message,
            "details": error.details,
        },
    }
    return failure
