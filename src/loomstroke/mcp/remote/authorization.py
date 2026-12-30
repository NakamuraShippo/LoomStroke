"""Scope checks for JSON-RPC requests that arrive through the remote listener."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .scopes import SCOPE_READ, required_scope

# Lifecycle methods need a valid token but no particular scope.
_OPEN_METHODS = frozenset({"initialize", "notifications/initialized", "initialized", "ping"})
_READ_METHODS = frozenset({"resources/list", "resources/read", "prompts/list", "prompts/get"})


@dataclass(frozen=True)
class Decision:
    allowed: bool
    required_scope: str | None = None
    unknown: bool = False
    tool: str | None = None


def decide(payload: Mapping[str, Any], scopes: frozenset[str]) -> Decision:
    method = payload.get("method")
    if method in _OPEN_METHODS or method == "tools/list":
        return Decision(True)
    if method in _READ_METHODS:
        return Decision(SCOPE_READ in scopes, SCOPE_READ)
    if method == "tools/call":
        params = payload.get("params")
        name = params.get("name") if isinstance(params, Mapping) else None
        if not isinstance(name, str):
            # Let the router report the malformed request.
            return Decision(True)
        scope = required_scope(name)
        if scope is None:
            return Decision(False, unknown=True, tool=name)
        return Decision(scope in scopes, scope, tool=name)
    # Methods added to the router later stay closed until classified here.
    return Decision(False, unknown=True)


def filter_tools_list(response: dict[str, Any], scopes: frozenset[str]) -> dict[str, Any]:
    result = response.get("result")
    if not isinstance(result, dict) or not isinstance(result.get("tools"), list):
        return response
    visible = [
        tool
        for tool in result["tools"]
        if isinstance(tool, Mapping) and required_scope(str(tool.get("name"))) in scopes
    ]
    return {**response, "result": {**result, "tools": visible}}
