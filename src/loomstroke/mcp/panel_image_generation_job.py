"""Run a per-panel generation batch as a tracked MCP job.

The batch keeps running when the caller goes away (an HTTP proxy times out after 30
seconds), and its partial and final results stay on the job so the client collects them
with `loomstroke_wait_job` / `loomstroke_get_job_status` instead of sending the batch again.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Mapping, Sequence
from typing import Any

from loomstroke.platform.generation_attempt_scope import single_provider_attempt

from .types import JobRecord, McpStructuredError, ReasonCode

JOB_CLASS = "panel_image_generation"


def identity(index: int, panel: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "index": index,
        "planPanelId": panel.get("planPanelId"),
        "templateSlot": panel.get("templateSlot"),
    }


def _terminal_batch_status(error: Mapping[str, Any]) -> str | None:
    details = error.get("details") or {}
    if (
        error.get("reasonCode") == ReasonCode.CANCELLED.value
        or details.get("status") == "cancelled"
        or details.get("errorClass") == "cancelled"
    ):
        return "cancelled"
    if error.get("reasonCode") == ReasonCode.PRIVACY_DENIED.value or (
        details.get("errorClass") == "auth"
    ):
        return "failed"
    return None


async def generate_one(adapter: Any, request: Mapping[str, Any], attempts: int):
    """Returns (assets, attempts used, error, status) for one panel.

    A failure that cannot succeed on a retry (cancelled by the service, rejected
    credentials) ends at once instead of spending the remaining paid attempts.
    """

    error: dict[str, Any] = {}
    used = 0
    for attempt in range(1, attempts + 1):
        used = attempt
        try:
            with single_provider_attempt():
                result = await adapter(request)
        except asyncio.CancelledError:
            raise
        except McpStructuredError as exc:
            error = {
                "reasonCode": exc.reason_code,
                "message": exc.message,
                "details": dict(exc.details),
            }
            terminal_status = _terminal_batch_status(error)
            if terminal_status:
                error["details"]["retryable"] = False
                return [], used, error, terminal_status
            if exc.details.get("retryable") is False:
                break
            continue
        except Exception as exc:  # one panel's bug must not lose the finished panels
            error = {
                "reasonCode": ReasonCode.BACKEND_FAILED.value,
                "message": "Generation failed unexpectedly.",
                "details": {"errorType": type(exc).__name__, "retryable": False},
            }
            break
        assets = [dict(asset) for asset in result.get("assets", []) if asset.get("assetId")]
        if assets:
            return assets, used, {}, "completed"
        error = {
            "reasonCode": ReasonCode.BACKEND_FAILED.value,
            "message": "Generation returned no output assets.",
            "details": {},
        }
    return [], used, error, "failed"


class PanelBatch:
    """State of one batch; `response()` is what the client sees at any moment."""

    def __init__(self, base: Mapping[str, Any], args: Mapping[str, Any], job_id: str) -> None:
        self.base = dict(base)
        self.args = dict(args)
        self.panels: Sequence[Mapping[str, Any]] = args["panels"]
        self.job_id = job_id
        self.entries: list[dict[str, Any]] = [
            {**identity(index, panel), "status": "pending", "attempts": 0}
            for index, panel in enumerate(self.panels)
        ]
        self.status = "running"

    def record(self, index: int, assets, used: int, error, status: str) -> None:
        entry = {**identity(index, self.panels[index]), "status": status, "attempts": used}
        if assets:
            entry.update(
                assetId=assets[0]["assetId"],
                dimensions=assets[0].get("dimensions"),
                assetIds=[asset["assetId"] for asset in assets],
            )
        else:
            entry["error"] = error
        self.entries[index] = entry

    def cancel_pending(self) -> None:
        for index, entry in enumerate(self.entries):
            if entry["status"] == "pending":
                self.entries[index] = {**entry, "status": "cancelled"}

    def asset_ids(self) -> list[str]:
        return [entry["assetId"] for entry in self.entries if entry.get("assetId")]

    def response(self) -> dict[str, Any]:
        unfinished = [e for e in self.entries if e["status"] in {"failed", "cancelled"}]
        compose = [
            {
                key: value
                for key, value in (
                    ("planPanelId", entry["planPanelId"]),
                    ("templateSlot", entry["templateSlot"]),
                    ("assetId", entry["assetId"]),
                )
                if value is not None
            }
            for entry in self.entries
            if entry.get("assetId")
        ]
        response = {
            **self.base,
            "jobId": self.job_id,
            "status": self.status,
            "dryRun": False,
            "allCompleted": all(entry["status"] == "completed" for entry in self.entries),
            "panels": [dict(entry) for entry in self.entries],
            "failed": [
                {key: entry[key] for key in ("index", "planPanelId", "templateSlot")}
                for entry in unfinished
            ],
            "composePanels": compose,
        }
        if unfinished:
            response["retryArguments"] = {
                **{
                    key: value
                    for key, value in self.args.items()
                    if key not in {"panels", "dryRun", "waitForCompletion"}
                },
                "panels": [dict(self.panels[entry["index"]]) for entry in unfinished],
            }
        return response


def _tag_assets(service: Any, batch: PanelBatch, index: int, assets) -> None:
    """Let loomstroke_list_assets show which batch and panel an image belongs to."""

    panel = batch.panels[index]
    for asset in assets:
        record = service._asset_records.get(asset["assetId"])
        if record is not None:
            record.metadata.update(
                {
                    "batchJobId": batch.job_id,
                    "planPanelId": panel.get("planPanelId"),
                    "templateSlot": panel.get("templateSlot"),
                }
            )


def _finish_batch(job: JobRecord, batch: PanelBatch, status: str) -> None:
    batch.status = job.status = status
    if status != "completed":
        batch.cancel_pending()
    else:
        job.progress = 1.0
    job.result = batch.response()
    job.touch()


async def _run(service: Any, adapter: Any, job: JobRecord, batch: PanelBatch, requests) -> None:
    attempts = batch.base["maxAttempts"]
    try:
        for index, request in enumerate(requests):
            assets, used, error, status = await generate_one(adapter, request, attempts)
            batch.record(index, assets, used, error, status)
            _tag_assets(service, batch, index, assets)
            job.progress = (index + 1) / len(requests)
            job.result_asset_ids = batch.asset_ids()
            terminal_status = _terminal_batch_status(error)
            if terminal_status:
                _finish_batch(job, batch, terminal_status)
                return
            job.result = batch.response()
            job.touch()
    except asyncio.CancelledError:
        _finish_batch(job, batch, "cancelled")
        raise
    _finish_batch(job, batch, "completed" if job.result_asset_ids else "failed")


def start_batch(
    service: Any, adapter: Any, base: Mapping[str, Any], args: Mapping[str, Any], requests
) -> tuple[JobRecord, asyncio.Task]:
    job = JobRecord(
        job_id=f"job_{uuid.uuid4().hex}",
        job_class=JOB_CLASS,
        status="running",
        progress=0.0,
        metadata={
            "source": "mcp",
            "presetId": base["presetId"],
            "panelCount": len(requests),
            "requestCount": base["requestCount"],
            "maxAttempts": base["maxAttempts"],
        },
    )
    batch = PanelBatch(base, args, job.job_id)
    job.result = batch.response()
    task = asyncio.create_task(_run(service, adapter, job, batch, requests))
    service._jobs[job.job_id] = job
    service._job_tasks[job.job_id] = task

    def _forget_task(done: asyncio.Task) -> None:
        # The job record keeps the result; a finished task must not stay registered.
        if service._job_tasks.get(job.job_id) is done:
            service._job_tasks.pop(job.job_id, None)

    task.add_done_callback(_forget_task)
    return job, task


async def wait_for_batch(job: JobRecord, task: asyncio.Task) -> dict[str, Any]:
    """Wait without tying the batch to this caller: a dropped request leaves it running."""

    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        if not task.cancelled():
            raise  # the caller went away; the job keeps its results
    return dict(job.result or {})


__all__ = ["JOB_CLASS", "PanelBatch", "generate_one", "identity", "start_batch", "wait_for_batch"]
