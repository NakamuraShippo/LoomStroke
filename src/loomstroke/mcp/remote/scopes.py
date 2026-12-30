"""OAuth scopes offered to remote clients, and the scope each tool needs.

Classification follows ``McpToolSpec``: ``external`` -> ``loomstroke:external``,
``read_only`` -> ``loomstroke:read``, anything else -> ``loomstroke:edit``.
``_SCOPE_OVERRIDES`` corrects tools whose flags understate their effect for a
remote caller; the local behaviour of those tools is unchanged.
"""

from __future__ import annotations

from functools import cache
from typing import Any

SCOPE_READ = "loomstroke:read"
SCOPE_EDIT = "loomstroke:edit"
SCOPE_EXTERNAL = "loomstroke:external"
SUPPORTED_SCOPES = (SCOPE_READ, SCOPE_EDIT, SCOPE_EXTERNAL)

# Rewrites the ComfyUI endpoint URLs, so a remote caller could redirect
# generation traffic or reach internal hosts (SSRF). Reviewed 2026-12-08: no
# other tool flagged local changes external endpoints or sends network traffic.
_SCOPE_OVERRIDES = {"loomstroke_configure_comfyui_servers": SCOPE_EXTERNAL}


def parse_scope(raw: str | None) -> frozenset[str] | None:
    """Return the requested scopes, or None when any of them is unknown.

    An absent or empty scope requests every supported scope; the consent
    dialog decides what is actually granted.
    """
    if raw is None or not raw.strip():
        return frozenset(SUPPORTED_SCOPES)
    requested = frozenset(raw.split())
    if not requested <= frozenset(SUPPORTED_SCOPES):
        return None
    return requested


def format_scope(scopes: frozenset[str] | set[str] | tuple[str, ...]) -> str:
    return " ".join(scope for scope in SUPPORTED_SCOPES if scope in scopes)


@cache
def _tool_specs() -> dict[str, Any]:
    from .. import tools  # noqa: PLC0415 - heavy module, loaded on first remote use

    return {spec.name: spec for spec in (*tools.TOOLS, *tools.CANONICAL_ALIAS_TOOLS)}


def required_scope(tool_name: str) -> str | None:
    """Scope a remote caller needs for ``tool_name``; None for unknown tools."""
    spec = _tool_specs().get(tool_name)
    if spec is None:
        return None
    if tool_name in _SCOPE_OVERRIDES:
        return _SCOPE_OVERRIDES[tool_name]
    if spec.external:
        return SCOPE_EXTERNAL
    if spec.read_only:
        return SCOPE_READ
    return SCOPE_EDIT


def is_external_change(operation: str) -> bool:
    """True for operations that change or use external services.

    ``operation`` is the name passed to ``require_confirmation``; it is a tool
    name, or ``loomstroke_submit_generation`` for every queued generation.
    """
    spec = _tool_specs().get(operation)
    if spec is None:
        return False
    return required_scope(operation) == SCOPE_EXTERNAL and not spec.read_only
