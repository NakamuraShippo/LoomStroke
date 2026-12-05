"""Positional asset slots and structured per-panel input for comic page plans."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .types import McpStructuredError, ReasonCode

MAX_STRUCTURED_PANELS = 8


@dataclass(frozen=True, slots=True)
class PanelInput:
    """One client-authored panel: scene description plus zero or more utterances."""

    description: str
    dialogue: tuple[tuple[str, str], ...]  # (speaker, text)


def planned_asset_slots(
    value: Any, known_asset_ids: Sequence[str] | None
) -> tuple[list[str | None], list[dict[str, Any]], list[str]]:
    """Keep each asset at its input position.

    A blank or unregistered entry leaves its own panel without artwork instead of
    shifting later assets onto earlier panels.
    """

    # None means the caller cannot list assets; an empty list means none are registered,
    # and then every id is unknown.
    known = None if known_asset_ids is None else {str(asset_id) for asset_id in known_asset_ids}
    slots: list[str | None] = []
    unassigned: list[dict[str, Any]] = []
    warnings: list[str] = []
    for index, item in enumerate(value if isinstance(value, list) else []):
        asset_id = str(item or "").strip()
        if not asset_id:
            slots.append(None)
            unassigned.append({"index": index, "assetId": "", "reason": "blank"})
        elif known is not None and asset_id not in known:
            slots.append(None)
            unassigned.append({"index": index, "assetId": asset_id, "reason": "unknown_asset"})
            warnings.append("unknown_asset_ids_ignored")
        else:
            slots.append(asset_id)
    return slots, unassigned, warnings


def unassigned_slot_report(
    unassigned: Sequence[Mapping[str, Any]], panels: Sequence[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    return [
        {
            "index": item["index"],
            "panelId": panels[item["index"]]["id"] if item["index"] < len(panels) else None,
            "assetId": item["assetId"],
            "reason": item["reason"],
        }
        for item in unassigned
    ]


def structured_panel_inputs(
    value: Any,
    *,
    max_panels: int,
    max_balloons: int,
    max_text_length: int,
    max_description_length: int,
) -> list[PanelInput]:
    """Parse `panels: [{description?, dialogue: [text | {speaker?, text}]}]`.

    `dialogue: []` is a silent panel. Nothing is inferred from the description.
    """

    if not isinstance(value, list) or not value:
        raise _invalid("'panels' must be a non-empty array.", "panels")
    if len(value) > max_panels:
        raise _invalid(f"'panels' accepts at most {max_panels} panels.", "panels")
    panels: list[PanelInput] = []
    for index, raw in enumerate(value):
        path = f"panels[{index}]"
        if not isinstance(raw, Mapping):
            raise _invalid("Each panel must be an object.", path)
        description = raw.get("description", "")
        if not isinstance(description, str):
            raise _invalid("Panel description must be a string.", f"{path}.description")
        dialogue = raw.get("dialogue", [])
        if not isinstance(dialogue, list):
            raise _invalid("Panel dialogue must be an array.", f"{path}.dialogue")
        if len(dialogue) > max_balloons:
            raise _invalid(
                f"A panel accepts at most {max_balloons} dialogue entries.", f"{path}.dialogue"
            )
        panels.append(
            PanelInput(
                description=" ".join(description.split())[:max_description_length],
                dialogue=tuple(
                    _utterance(entry, f"{path}.dialogue[{line}]", max_text_length)
                    for line, entry in enumerate(dialogue)
                ),
            )
        )
    return panels


def _utterance(entry: Any, path: str, max_text_length: int) -> tuple[str, str]:
    speaker: Any = ""
    text: Any = entry
    if isinstance(entry, Mapping):
        speaker, text = entry.get("speaker", ""), entry.get("text")
    if not isinstance(text, str) or not text.strip() or not isinstance(speaker, str):
        raise _invalid("Dialogue entries require non-empty text.", path)
    if len(text) > max_text_length:
        raise _invalid("Dialogue text exceeds the maximum supported length.", path)
    return speaker.strip(), text.strip()


def _invalid(message: str, argument: str) -> McpStructuredError:
    return McpStructuredError(
        ReasonCode.INVALID_ARGUMENT, message, details={"argument": argument}, code=-32602
    )


STRUCTURED_PANELS_SCHEMA: dict[str, Any] = {
    "type": "array",
    "minItems": 1,
    "maxItems": MAX_STRUCTURED_PANELS,
    "description": "Per-panel input that replaces script parsing. description is the scene "
    "note for the artist; dialogue lists the balloons. dialogue: [] makes a silent panel.",
    "items": {
        "type": "object",
        "properties": {
            "description": {"type": "string", "maxLength": 2000},
            "dialogue": {
                "type": "array",
                "maxItems": 4,
                "items": {
                    "anyOf": [
                        {"type": "string", "minLength": 1, "maxLength": 2000},
                        {
                            "type": "object",
                            "required": ["text"],
                            "properties": {
                                "speaker": {"type": "string", "maxLength": 256},
                                "text": {"type": "string", "minLength": 1, "maxLength": 2000},
                            },
                            "additionalProperties": False,
                        },
                    ]
                },
            },
        },
        "additionalProperties": False,
    },
}

__all__ = [
    "MAX_STRUCTURED_PANELS",
    "STRUCTURED_PANELS_SCHEMA",
    "PanelInput",
    "planned_asset_slots",
    "structured_panel_inputs",
    "unassigned_slot_report",
]
