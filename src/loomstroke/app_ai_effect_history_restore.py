"""Restore Gallery settings onto their source AI Effect layer."""

from __future__ import annotations

from typing import Any

from .core.ai_effect_draft_command import AIEffectDraft, _RestoreAIEffectDraftCommand
from .core.commands_layer_lookup import find_layer
from .plugins.ai_effect.data_model import AIEffectState, SlotRef


class GalleryRestoreError(ValueError):
    """A history entry cannot be restored on the current canvas."""


def restore_ai_effect_history(host: Any, payload: dict[str, Any]) -> str:
    canvas = getattr(host, "canvas", None)
    source_layer_id = payload.get("source_layer_id")
    source_page_id = payload.get("source_page_id")
    pages = getattr(host, "pages", None)
    layer = (
        find_layer(canvas, source_layer_id)
        if canvas is not None and isinstance(source_layer_id, str) and source_layer_id
        else None
    )
    state = getattr(layer, "ai_effect", None)
    if (
        not isinstance(state, AIEffectState)
        or layer.layer_type != "ai_effect"
        or (
            source_page_id is not None
            and (pages is None or pages.get_active_page_id() != source_page_id)
        )
    ):
        raise GalleryRestoreError("The original AI Effect layer is not on the current page.")

    if (
        state.preset_id != payload.get("preset_id")
        or state.gateway_id != payload.get("gateway_id")
        or state.gateway_file_hash != payload.get("gateway_file_hash")
    ):
        raise GalleryRestoreError(
            "The original AI Effect preset no longer matches this history entry."
        )
    if state.state in {"queued", "generating"}:
        raise GalleryRestoreError(
            "Wait for the AI Effect layer to finish generating before restoring settings."
        )

    param_values = payload.get("param_values")
    saved_slots = payload.get("slot_refs")
    if not isinstance(param_values, dict) or not isinstance(saved_slots, dict):
        raise GalleryRestoreError("Could not restore AI Effect settings.")
    slot_refs = _restore_slot_refs(canvas, source_layer_id, saved_slots)
    # LivePrompt editor data is absent from Gallery records. Keep the current
    # chips only where the underlying parameter still has the same value.
    param_ui_state = _restore_param_ui_state(state, param_values)
    before = AIEffectDraft(state.param_values, state.slot_refs, state.param_ui_state)
    after = AIEffectDraft(param_values, slot_refs, param_ui_state)
    if before != after and not canvas.submit(
        _RestoreAIEffectDraftCommand(
            source_layer_id, state.preset_id, state.gateway_file_hash, before, after
        )
    ):
        raise GalleryRestoreError("Could not restore AI Effect settings.")
    return source_layer_id


def _restore_param_ui_state(state: AIEffectState, param_values: dict[str, Any]) -> dict[str, Any]:
    missing = object()
    restored = dict(state.param_ui_state)
    for key, ui_state in state.param_ui_state.items():
        if (
            isinstance(ui_state, dict)
            and "live_prompt" in ui_state
            and param_values.get(key, missing) != state.param_values.get(key, missing)
        ):
            settings = {name: value for name, value in ui_state.items() if name != "live_prompt"}
            if settings:
                restored[key] = settings
            else:
                restored.pop(key)
    return restored


def _restore_slot_refs(
    canvas: Any, source_layer_id: str, saved_slots: dict[str, Any]
) -> dict[str, SlotRef | None]:
    slots: dict[str, SlotRef | None] = {}
    for slot_id, saved in saved_slots.items():
        if saved is None:
            slots[slot_id] = None
            continue
        if not isinstance(saved, dict) or not isinstance(saved.get("layer_id"), str):
            raise GalleryRestoreError("Could not restore AI Effect settings.")
        ref = SlotRef.from_dict(saved)
        layer = find_layer(canvas, ref.layer_id)
        if layer is None or ref.layer_id == source_layer_id:
            raise GalleryRestoreError(
                "An AI Effect input layer is not available on the current page."
            )
        slots[slot_id] = ref
    return slots
