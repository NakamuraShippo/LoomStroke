"""Reject generation results that would become invented production assets."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from .types import McpStructuredError, ReasonCode

if TYPE_CHECKING:
    from loomstroke.plugins.ai_effect.errors import AIError


class GenerationReturnedNoAssets(RuntimeError):
    """An explicitly requested generation finished without a registered output asset."""


def explicit_generation_requested(job: Mapping[str, Any]) -> bool:
    normalized = job.get("normalizedInput")
    constraints = normalized.get("constraints") if isinstance(normalized, Mapping) else None
    return isinstance(constraints, Mapping) and isinstance(constraints.get("generation"), Mapping)


def require_generated_assets(
    job: Mapping[str, Any], results: Sequence[Mapping[str, Any]], expected: int
) -> None:
    """Fail the job instead of letting the runner mint placeholder asset ids.

    Only applies when the recipe input names a generation preset. Recipes without one
    keep their planning-only placeholder artifacts.
    """

    if not explicit_generation_requested(job):
        return
    produced = sum(1 for result in results if result.get("assetId") or result.get("resultAssetId"))
    if produced < max(1, expected):
        raise GenerationReturnedNoAssets(
            f"generation_returned_no_assets: {produced} of {max(1, expected)} candidates "
            "produced an output asset"
        )


# Failures that a second identical request cannot fix; a retry would only cost money.
_NOT_RETRYABLE = frozenset({"auth", "cancelled", "validation", "dependency"})


def submit_failure(exc: Any) -> McpStructuredError:
    """A gateway's submit error as a structured, per-request failure."""

    error = getattr(exc, "error", None)
    error_class = str(getattr(getattr(error, "class_", None), "value", "unknown"))
    details: dict[str, Any] = {
        "gatewayError": exc.__class__.__name__,
        "status": "cancelled" if error_class == "cancelled" else "submit_failed",
        "errorClass": error_class,
    }
    if error_class in _NOT_RETRYABLE:
        details["retryable"] = False
    return McpStructuredError(
        ReasonCode.BACKEND_FAILED, str(exc) or "Gateway submission failed.", details=details
    )


def incomplete_failure(status: str, error: AIError | None = None) -> McpStructuredError:
    details: dict[str, Any] = {"status": status}
    message = "Production generation did not complete."
    if status == "cancelled":
        details["retryable"] = False
    elif error is not None and error.class_.value == "auth":
        details.update(errorClass="auth", retryable=False)
        message = "Generation authentication failed. Check the API key and service access."
    return McpStructuredError(ReasonCode.BACKEND_FAILED, message, details=details)


def expected_candidates(job: Mapping[str, Any], step: Mapping[str, Any]) -> Any:
    """The candidate count the runner submits for this step (step first, then policy)."""

    normalized = job.get("normalizedInput")
    policy = normalized.get("candidatePolicy") if isinstance(normalized, Mapping) else None
    return step.get("candidateCount") or (policy or {}).get("candidateCount")


__all__ = [
    "GenerationReturnedNoAssets",
    "expected_candidates",
    "explicit_generation_requested",
    "incomplete_failure",
    "require_generated_assets",
    "submit_failure",
]
