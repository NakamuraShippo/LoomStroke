"""Undoable changes to AI Effect parameters and input connections."""

from __future__ import annotations

import logging
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

from .applied_layer_history import AppliedLayerHistoryAttempt
from .command_types import Command
from .commands_layer_lookup import find_layer
from .document_capture_guard import is_document_capture_blocked
from .layer_command_commit_context import _LayerCommandContext

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AIEffectDraft:
    param_values: dict[str, Any]
    slot_refs: dict[str, Any]
    param_ui_state: dict[str, Any]


class _RestoreAIEffectDraftCommand(Command):
    def __init__(
        self,
        layer_id: str,
        preset_id: str,
        gateway_file_hash: str,
        before: AIEffectDraft,
        after: AIEffectDraft,
    ) -> None:
        super().__init__()
        self.layer_id = layer_id
        self._preset_id = preset_id
        self._gateway_file_hash = gateway_file_hash
        self._before = deepcopy(before)
        self._after = deepcopy(after)

    def apply(self, canvas: Any) -> bool:
        return self._set_draft(canvas, self._after)

    def revert(self, canvas: Any) -> bool:
        return self._set_draft(canvas, self._before)

    def _set_draft(self, canvas: Any, draft: AIEffectDraft) -> bool:
        layer = find_layer(canvas, self.layer_id)
        state = getattr(layer, "ai_effect", None)
        if (
            state is None
            or layer.layer_type != "ai_effect"
            or state.preset_id != self._preset_id
            or state.gateway_file_hash != self._gateway_file_hash
        ):
            return False
        return bool(
            canvas._ai_effect_state().set_ai_effect_layer_state(
                self.layer_id,
                param_values=deepcopy(draft.param_values),
                slot_refs=deepcopy(draft.slot_refs),
                param_ui_state=draft.param_ui_state,
                notify=False,
            )
        )


def _submit_ai_effect_draft(canvas: Any, command: _RestoreAIEffectDraftCommand) -> bool:
    layer = find_layer(canvas, command.layer_id)
    if layer is None or is_document_capture_blocked(canvas):
        return False
    scope = _LayerCommandContext(canvas, (layer,))
    notifier = getattr(scope.pages, "_history_state_notifier", None)
    batch = notifier.batch() if notifier is not None else nullcontext()
    attempt = AppliedLayerHistoryAttempt(canvas)
    with batch:
        if not scope.current() or not command.apply(canvas):
            return False
        if not attempt.record(command, "Restore AI Effect Settings", confirmed=True):
            return False
        try:
            if scope.current():
                canvas._recompose()
            if scope.current():
                canvas._ai_effect_state().notify_state_changed(layer)
        except Exception:
            logger.exception("AI Effect draft notification failed after commitment")
    return True


class _DraftRestoreNotice(_LayerCommandContext):
    def __init__(self, canvas: Any, layer_ids: tuple[str, ...], inner: Any) -> None:
        super().__init__(canvas)
        self.layer_ids = layer_ids
        self.inner = inner

    def emit_document_change(self) -> None:
        if self.inner is not None:
            self.inner.emit_document_change()
        for layer_id in self.layer_ids:
            if not self.current():
                return
            layer = find_layer(self.canvas, layer_id)
            if layer is not None:
                self.canvas._ai_effect_state().notify_state_changed(layer)


def _capture_draft_restore_notice(canvas: Any, group: Any, inner: Any) -> Any:
    layer_ids = tuple(
        dict.fromkeys(
            entry.command.layer_id
            for entry in getattr(group, "entries", ())
            if isinstance(getattr(entry, "command", None), _RestoreAIEffectDraftCommand)
        )
    )
    return _DraftRestoreNotice(canvas, layer_ids, inner) if layer_ids else inner
