"""Resolve MCP catalog reads using ComfyUI profiles saved in Preferences."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from loomstroke.plugins.comfyui.server_registry import (
    DEFAULT_LOCAL_COMFYUI_URL,
    configured_servers_from_settings,
)
from loomstroke.plugins.comfyui.session_target import active_url

from .comfyui_management_tools import _url
from .types import McpStructuredError, ReasonCode

_DEFAULT_LOCAL_ALIASES = frozenset({DEFAULT_LOCAL_COMFYUI_URL, "http://localhost:8188"})


def resolve_catalog_server(
    settings: Any, registry: Any, arguments: Mapping[str, Any]
) -> tuple[str, str]:
    profiles = configured_servers_from_settings(settings)
    explicit = arguments.get("targetServerId", arguments.get("target_server_id"))
    if not isinstance(explicit, str) or not explicit.strip():
        active = active_url(registry)
        selected = next(
            (profile for profile in profiles if profile.url == active),
            next(
                (profile for profile in profiles if profile.id == registry.default_server_id),
                profiles[0],
            ),
        )
        return selected.id, _url(selected.url)

    requested = explicit.strip()
    requested_url = requested.rstrip("/")
    for profile in profiles:
        if requested == profile.id or requested_url == profile.url:
            return profile.id, _url(profile.url)
    local = profiles[0]
    if requested_url in _DEFAULT_LOCAL_ALIASES and local.url in _DEFAULT_LOCAL_ALIASES:
        return local.id, local.url
    # A raw URL or an unknown id never creates a connection (SSRF guard). A
    # server the registry knows but Preferences does not is a permission issue.
    known = getattr(registry, "get", None)
    raise McpStructuredError(
        (
            ReasonCode.PERMISSION_DENIED
            if callable(known) and known(requested) is not None
            else ReasonCode.NOT_FOUND
        ),
        "ComfyUI catalog reads require a server configured in Preferences.",
        details={"targetServerId": requested},
    )
