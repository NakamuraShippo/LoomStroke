"""Selection content command submit helpers for ``SimpleCanvasService``."""

from __future__ import annotations

from typing import Any

from loomstroke.core.commands import Command

from .canvas_history_clear_continuation import _HistoryClearContinuation
from .command_layer_access import _resolve_target_layer
from .raster_history_commit import RasterBackingState, record_raster_history


class CanvasSelectionContentSubmitService:
    """Submit selection commands that mutate active layer content."""

    def __init__(self, owner: Any) -> None:
        self._owner = owner

    def submit(self, cmd: Command, label: str) -> bool:
        target = _resolve_target_layer(self._owner, getattr(cmd, "layer_id", None))
        original = RasterBackingState(target) if target is not None else None
        active = self._owner._get_active_layer()
        active_version = getattr(active, "texture_version", None)
        success = bool(cmd.apply(self._owner))
        if not success:
            return False

        self._owner._bump_active_texture_version()

        def restore() -> None:
            if not cmd.revert(self._owner):
                raise RuntimeError("Could not restore rejected selection edit")
            if original is not None:
                original.restore()
            if active_version is not None:
                active.texture_version = active_version

        owns_transaction = not self._owner._in_transaction
        damage = None

        def record() -> bool | None:
            nonlocal damage
            if not owns_transaction:
                self._owner._record_selection_command_history(cmd, label=label)
                return None
            owner = _HistoryClearContinuation(self._owner)
            self._owner.begin_transaction(label)
            try:
                damage = self._owner._record_selection_command_history(cmd, label=label)
                if not owner.is_current():
                    return False
                self._owner.end_transaction()
            except Exception:
                if owner.is_current():
                    # The history guard restores the pending group. Do not
                    # publish its partial patches through end_transaction().
                    self._owner._in_transaction = False
                    self._owner._transaction_label = ""
                raise
            return owner.is_current()

        if not record_raster_history(
            self._owner,
            record,
            restore,
        ):
            return False
        if not owns_transaction:
            self._owner._recompose()
        elif damage is not None:
            self._owner._emit_layer_content_changed(*damage)
        return True
