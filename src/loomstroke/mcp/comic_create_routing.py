"""Comic routing notes for the generic `loomstroke_create` entry point."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .comic_plan import script_has_panel_markers

LITERAL_REQUEST_WARNING = "request_used_as_literal_script"
_EXPLICIT_SCRIPT_KEYS = ("script", "story", "panels")


def literal_request_next_actions(
    arguments: Mapping[str, Any], request: str, result: dict[str, Any]
) -> list[dict[str, Any]]:
    """Flag a draft preview whose only script was the short creation request.

    The router does not write a story. The preview stays a valid draft; the caller is
    told to expand the request into per-panel dialogue and pass that instead.
    """

    if any(arguments.get(key) for key in _EXPLICIT_SCRIPT_KEYS) or script_has_panel_markers(
        request
    ):
        return []
    planning = result.get("planning")
    if isinstance(planning, dict):
        planning["warnings"] = sorted({*planning.get("warnings", []), LITERAL_REQUEST_WARNING})
    return [
        {
            "kind": "provide_panel_script",
            "tool": "loomstroke_create_comic_page",
            "description": (
                "The request text was used as the only balloon. Write the story yourself, "
                "then pass one 'Panel N:' block per panel with quoted dialogue as script, "
                "or pass structured panels with a dialogue array per panel."
            ),
            "arguments": {
                "script": "Panel 1: <scene> “<dialogue>”\nPanel 2: <scene> " "“<dialogue>”",
            },
        },
        {
            "kind": "compose_editable_page",
            "tool": "loomstroke_preview_panel_edit",
            "description": (
                "For an editable manuscript page instead of a storyboard preview, compose "
                "real panels, artwork, and native balloons on an open page without panels. "
                "Read comicWorkflow.composePage in loomstroke://agent-guide first."
            ),
            "arguments": {
                "action": "compose_page",
                "templateId": "4",
                "readingDirection": "rtl",
                "panels": [{"templateSlot": 1, "balloons": [{"text": "<dialogue>"}]}],
            },
        },
    ]


def comic_panels_supplied(arguments: Mapping[str, Any], domain: str) -> bool:
    """Structured comic panels were passed and no other kind was asked for by name."""

    panels = arguments.get("panels")
    return isinstance(panels, list) and bool(panels) and not domain


__all__ = ["LITERAL_REQUEST_WARNING", "comic_panels_supplied", "literal_request_next_actions"]
