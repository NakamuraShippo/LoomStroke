"""Command dispatch and history adapters for ``SimpleCanvasService``.

The adapters keep the public facade stable while giving future core splits a
single place to replace command routing or history storage.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from PySide6.QtCore import QRect
from PySide6.QtGui import QPainter

from loomstroke.core.canvas_history_clear_continuation import (
    _HistoryClearContinuation,
    _HistoryClearSuperseded,
)
from loomstroke.core.canvas_history_entry_outcome import (
    EntryRestoreOutcome,
    legacy_restore_outcome,
    uses_default_restore_method,
)
from loomstroke.core.canvas_history_group_restore import restore_history_group
from loomstroke.core.canvas_history_restore_state import HistoryRestoreOwner
from loomstroke.core.channels.channel_command_policy import ChannelCommandPolicy
from loomstroke.core.deep_color.command_dispatcher import DeepColorCommandDispatcher
from loomstroke.core.deep_color.tile_edit import DeepColorTileCommand
from loomstroke.core.gradient_preview_boundary import (
    close_gradient_preview_before_edit,
    dispatch_with_gradient_preview,
)
from loomstroke.core.layer_opacity_preview_boundary import _close_opacity_before_edit
from loomstroke.core.native_cmyk.command_dispatcher import NativeCmykCommandDispatcher
from loomstroke.core.native_cmyk.patch_command import NativeCmykPatchCommand
from loomstroke.core.paint_tool_preview import discard_detached_paint_shadow
from loomstroke.core.paint_tool_session import PaintToolCommand, cancel_pending_paint
from loomstroke.core.selection_edit_boundary import interrupt_selection_edit

logger = logging.getLogger(__name__)


class CanvasCommandDispatcher:
    """Thin command submission boundary around the legacy dispatch table."""

    def __init__(self, canvas: Any) -> None:
        self._canvas = canvas

    def submit(self, cmd: Any, *, merge_key: str | None = None) -> bool:
        if not isinstance(cmd, PaintToolCommand):
            cancel_pending_paint(self._canvas, commit=True)
        return dispatch_with_gradient_preview(
            self._canvas, cmd, lambda: self._submit_original(cmd, merge_key=merge_key)
        )

    def _submit_original(self, cmd: Any, *, merge_key: str | None = None) -> bool:
        if not _close_opacity_before_edit(self._canvas, cmd):
            return False
        deep_result = DeepColorCommandDispatcher.submit(self._canvas, cmd)
        if deep_result is not None:
            return deep_result
        native_result = NativeCmykCommandDispatcher.submit(self._canvas, cmd)
        if native_result is not None:
            return native_result
        if not ChannelCommandPolicy.allows(self._canvas, cmd):
            logger.warning(
                "Return to RGB before applying %s to selection pixels", type(cmd).__name__
            )
            return False
        return bool(self._canvas._submit_command_direct(cmd, merge_key=merge_key))


class HistoryAdapter:
    """Undo/redo boundary around the current history implementation."""

    def __init__(self, canvas: Any) -> None:
        self._canvas = canvas

    def can_undo(self) -> bool:
        return bool(self._canvas._undo_stack) and not self._canvas._history()._restore_blocked()

    def can_redo(self) -> bool:
        return bool(self._canvas._redo_stack) and not self._canvas._history()._restore_blocked()

    def undo(self) -> bool:
        if not interrupt_selection_edit(self._canvas):
            return False
        cancel_pending_paint(self._canvas)
        if not close_gradient_preview_before_edit(self._canvas):
            return False
        if not _close_opacity_before_edit(self._canvas):
            return False
        filter_pen = getattr(
            self._canvas, "_filter_pen_service", getattr(self._canvas, "_effect_pen_service", None)
        )
        if filter_pen is not None:
            filter_pen.finalize()
        return bool(self._canvas._history_undo_direct())

    def redo(self) -> bool:
        if not interrupt_selection_edit(self._canvas):
            return False
        cancel_pending_paint(self._canvas)
        if not close_gradient_preview_before_edit(self._canvas):
            return False
        if not _close_opacity_before_edit(self._canvas):
            return False
        filter_pen = getattr(
            self._canvas, "_filter_pen_service", getattr(self._canvas, "_effect_pen_service", None)
        )
        if filter_pen is not None:
            filter_pen.finalize()
        return bool(self._canvas._history_redo_direct())

    def undo_count(self) -> int:
        return len(self._canvas._undo_stack)

    def redo_count(self) -> int:
        return len(self._canvas._redo_stack)

    def clear(self) -> None:
        cancel_pending_paint(self._canvas)
        discard_detached_paint_shadow(self._canvas)
        if not close_gradient_preview_before_edit(self._canvas):
            raise _HistoryClearSuperseded(
                "Gradient preview could not be restored before history clear"
            )
        if not _close_opacity_before_edit(self._canvas):
            raise _HistoryClearSuperseded(
                "Opacity preview could not be restored before history clear"
            )
        continuation = _HistoryClearContinuation(self._canvas)
        filter_pen = getattr(
            self._canvas, "_filter_pen_service", getattr(self._canvas, "_effect_pen_service", None)
        )
        if filter_pen is not None:
            filter_pen.finalize()
        if not continuation.is_current():
            raise _HistoryClearSuperseded("History clear superseded by a different runtime owner")
        self._canvas._history_clear_direct()


class CanvasHistoryBookkeepingService:
    """Own history stack bookkeeping and changed-event emission."""

    def __init__(
        self,
        canvas: Any,
        *,
        history_group_type: Callable[..., Any],
        history_command_type: type[Any],
        history_changed_event_type: Callable[..., Any],
        events: Any,
    ) -> None:
        self._canvas = canvas
        self._history_group_type = history_group_type
        self._history_command_type = history_command_type
        self._history_changed_event_type = history_changed_event_type
        self._events = events

    def snapshot(self) -> tuple[bool, bool, int, int]:
        undo_count = len(self._canvas._undo_stack)
        redo_count = len(self._canvas._redo_stack)
        length = undo_count + redo_count
        cursor = undo_count
        available = not self._canvas._history()._restore_blocked()
        return bool(undo_count) and available, bool(redo_count) and available, length, cursor

    def emit_changed(self) -> None:
        # CT-05 H5b: with the unified-history callback connected
        # (production wiring through PageServiceImpl), canvas history
        # changes are routed to the document-history notifier instead of
        # publishing a raw content-only HISTORY_CHANGED — the unified
        # service owns the public event pair and a raw payload must not
        # override it.  Standalone/legacy canvases (no callback) keep the
        # direct EventBus emission unchanged.
        callback = getattr(self._canvas, "_history_changed_callback", None)
        if callable(callback):
            callback()
            return
        if not self._canvas._event_bus:
            return
        can_undo, can_redo, length, cursor = self.snapshot()
        payload = self._history_changed_event_type(
            can_undo=can_undo,
            can_redo=can_redo,
            length=length,
            cursor=cursor,
        )
        publish = getattr(self._canvas._event_bus, "publish", None)
        if callable(publish):
            publish(self._events.HISTORY_CHANGED, payload)
            return
        emit = getattr(self._canvas._event_bus, "emit", None)
        if callable(emit):
            emit(self._events.HISTORY_CHANGED, payload)

    def clear_direct(self) -> None:
        self._canvas._undo_stack.clear()
        self._canvas._redo_stack.clear()
        self._canvas._active_history_group = None
        self._canvas._emit_history_changed()

    def record_patch(self, label: str, patch: Any) -> None:
        if patch.rect.isEmpty():
            return

        if self._canvas._in_transaction:
            if self._canvas._active_history_group is None:
                title = self._canvas._transaction_label or label
                self._canvas._active_history_group = self._history_group_type(label=title)
            self._canvas._active_history_group.entries.append(patch)
        else:
            group = self._history_group_type(label=label, entries=[patch])
            self._canvas._push_history_group(group)

    def record_command(self, label: str, command: Any) -> None:
        entry = self._history_command_type(command=command)
        if self._canvas._in_transaction:
            if self._canvas._active_history_group is None:
                title = self._canvas._transaction_label or label
                self._canvas._active_history_group = self._history_group_type(label=title)
            self._canvas._active_history_group.entries.append(entry)
        else:
            group = self._history_group_type(label=label, entries=[entry])
            self._canvas._push_history_group(group)

    def push_group(self, group: Any) -> None:
        if not group.entries:
            return

        # CT-05 H5a: assign the document-local sequence exactly when a
        # non-empty group actually enters the undo stack.  Every record
        # path (patch, command, selection, transaction commit, pending
        # close, vector, resize/merge/flatten) funnels through here, so
        # no per-tool wiring exists.  Groups that already carry a
        # sequence (bundle re-attach flows) are never re-claimed, and a
        # canvas without an injected source (standalone/legacy use)
        # keeps pushing unsequenced groups unchanged.
        if getattr(group, "sequence", 0) <= 0:
            source = getattr(self._canvas, "_history_sequence_source", None)
            if callable(source):
                try:
                    group.sequence = int(source())
                except Exception:
                    logger.exception(
                        "History sequence source failed; group %r stays unsequenced",
                        group.label,
                    )

        self._canvas._undo_stack.append(group)
        self._canvas._redo_stack.clear()
        # CT-05 H6 (single document timeline): a brand-new content
        # operation invalidates every redo branch in the document, not
        # just this canvas'.  The callback (wired by PageServiceImpl)
        # drops the book redo and all inactive pages' redo branches; it
        # never touches this canvas' stacks, so no recursion.
        new_operation = getattr(self._canvas, "_history_new_operation_callback", None)
        if callable(new_operation):
            new_operation()
        self._canvas._emit_history_changed()


class CanvasHistoryTransactionService:
    """Own transaction lifecycle and deferred paint history flushing."""

    def __init__(
        self,
        canvas: Any,
        *,
        history_patch_type: Any,
        bookkeeping: CanvasHistoryBookkeepingService,
    ) -> None:
        self._canvas = canvas
        self._history_patch_type = history_patch_type
        self._bookkeeping = bookkeeping

    def begin_transaction(self, label: str) -> None:
        self._canvas._stroke_coverage = None
        if self._canvas._in_transaction:
            logger.warning(
                "begin_transaction(%r) called while already in transaction %r; "
                "flushing previous transaction first",
                label,
                self._canvas._transaction_label,
            )
            self.flush_deferred_paint()
            native_owner, native_damage = self._push_transaction_group()
            if native_owner is not None and not native_owner.is_current():
                return
            self._canvas._active_history_group = None
            self._canvas._in_transaction = False
            self._canvas._stroke_painting_active = False
            self._publish_native_damage(native_owner, native_damage)
            if native_owner is not None and not native_owner.is_current():
                return
        self._canvas._in_transaction = True
        self._canvas._transaction_label = label
        self._canvas._active_history_group = None
        logger.debug("Transaction started: %s", label)

    def end_transaction(self) -> None:
        self._canvas._stroke_coverage = None
        if not self._canvas._in_transaction:
            logger.debug("end_transaction called outside transaction; ignoring")
            return
        capture = self._canvas._txn_preimage_capture
        deferred_layer_id = capture.pending_layer_id
        deferred_dirty = capture.pending_dirty_rect()
        if deferred_dirty is None:
            from .raster_stroke_command import placed_stroke_history_dirty  # noqa: PLC0415

            placed = placed_stroke_history_dirty(self._canvas)
            if placed is not None:
                deferred_layer_id, deferred_dirty = placed
        self.flush_deferred_paint()
        from .comic_panels.stroke_upload import panel_paint_history_only  # noqa: PLC0415

        panel_paint = deferred_dirty is not None and panel_paint_history_only(
            self._canvas, deferred_layer_id, self._history_patch_type
        )
        from .paint_history_region import stroke_release_region  # noqa: PLC0415

        paint_region = (
            None
            if panel_paint
            else stroke_release_region(
                self._canvas, deferred_layer_id, deferred_dirty, self._history_patch_type
            )
        )
        native_owner, native_damage = self._push_transaction_group()
        if native_owner is not None and not native_owner.is_current():
            return
        self._canvas._active_history_group = None
        self._canvas._in_transaction = False
        self._canvas._stroke_painting_active = False
        if panel_paint:
            self._canvas._recompose_region(deferred_dirty)
        elif paint_region is not None:
            # Only this layer's stroke pixels changed: upload them as the live frames did.
            self._canvas._recompose_region(paint_region)
        else:
            self._canvas._recompose()
        if native_owner is not None and not native_owner.is_current():
            return
        if deferred_layer_id and deferred_dirty:
            layer = self._canvas._get_layer_by_id(deferred_layer_id)
            if layer is not None:
                native = native_damage.pop(deferred_layer_id, None)
                if native is not None and native[0] is layer:
                    deferred_dirty = deferred_dirty.united(native[1])
                self._canvas._emit_layer_content_changed(
                    layer,
                    deferred_dirty,
                    {"command": "paint"},
                )
        self._publish_native_damage(native_owner, native_damage)
        if native_owner is not None and not native_owner.is_current():
            return
        logger.debug("Transaction ended: %s", self._canvas._transaction_label)
        self._canvas._transaction_label = ""

    def _push_transaction_group(
        self,
    ) -> tuple[_HistoryClearContinuation | None, dict[str, tuple[Any, QRect]]]:
        group = self._canvas._active_history_group
        damage: dict[str, tuple[Any, QRect]] = {}
        if not group or not group.entries:
            return None, damage
        # Native patches have no RGB preimage and suppress content events while painting.
        # Retain the original layers before history subscribers can change the canvas.
        for entry in group.entries:
            command = getattr(entry, "command", None)
            if (
                not isinstance(command, (NativeCmykPatchCommand, DeepColorTileCommand))
                or command.dirty_region is None
            ):
                continue
            dirty = command.dirty_region
            rect = QRect(dirty.x, dirty.y, dirty.width, dirty.height)
            previous = damage.get(command.layer_id)
            if previous is not None:
                damage[command.layer_id] = (previous[0], previous[1].united(rect))
            elif (layer := self._canvas._get_layer_by_id(command.layer_id)) is not None:
                damage[command.layer_id] = (layer, rect)
        owner = _HistoryClearContinuation(self._canvas) if damage else None
        self._bookkeeping.push_group(group)
        return owner, damage

    def _publish_native_damage(
        self,
        owner: _HistoryClearContinuation | None,
        damage: dict[str, tuple[Any, QRect]],
    ) -> None:
        for layer_id, (layer, rect) in damage.items():
            if owner is None or not owner.is_current():
                return
            if self._canvas._get_layer_by_id(layer_id) is layer:
                self._canvas._emit_layer_content_changed(layer, rect, {"command": "paint"})

    def flush_deferred_paint(self) -> None:
        result = self._canvas._txn_preimage_capture.take()
        if result is None:
            return

        # The layer lookup only checks that the layer still exists and can
        # record history; the pixels below come from the capture itself.
        layer = self._canvas._get_layer_by_id(result.layer_id)
        if layer is None or layer.image is None:
            return

        offset_x, offset_y = result.offset
        local_dirty = QRect(result.dirty)
        local_dirty.translate(-offset_x, -offset_y)

        img_rect = QRect(0, 0, result.img_key[0], result.img_key[1])
        local_dirty = local_dirty.intersected(img_rect)
        if local_dirty.isEmpty():
            return

        before_patch = result.materialize_before(local_dirty)

        # The capture's source/offset are authoritative for the after crop
        # too: segments mutate the captured QImage object in place, so
        # ``result.source`` holds this capture's post-mutation pixels even
        # when the layer has already moved on to the next source or offset
        # (mask swap, image replacement, offset change) by flush time.
        # Cropping the same ``local_dirty`` also guarantees the before and
        # after payloads share width/height/format, which
        # ``_HistoryPatch.from_images`` requires.
        after_patch = result.source.copy(local_dirty)
        meta: dict[str, Any] = {"command": "paint"}
        if result.mask_edit:
            meta["mask_edit"] = True
        self._canvas._record_history_patch(
            "Paint Stroke",
            self._history_patch_type.from_images(
                result.layer_id,
                QRect(result.dirty),
                before_patch,
                after_patch,
                meta,
            ),
        )


class CanvasHistoryFloodFillRestoreHelper:
    """Preserve alpha-lock side effects when replaying flood/pattern fills."""

    def __init__(
        self,
        canvas: Any,
        *,
        flood_fill_alpha_command_types: tuple[Any, ...],
        flood_fill_refresh_command_types: tuple[Any, ...],
        pattern_fill_command_type: Any,
    ) -> None:
        self._canvas = canvas
        self._flood_fill_alpha_command_types = flood_fill_alpha_command_types
        self._flood_fill_refresh_command_types = flood_fill_refresh_command_types
        self._pattern_fill_command_type = pattern_fill_command_type

    def save_alpha_for_redo(self, command: Any) -> tuple[Any | None, Any | None]:
        if not isinstance(command, self._flood_fill_alpha_command_types):
            return None, None
        layer_id = getattr(command, "target_layer_id", None) or getattr(
            command,
            "reference_layer_id",
            None,
        )
        layer = (
            self._canvas._get_layer_by_id(layer_id)
            if layer_id
            else self._canvas._get_active_layer()
        )
        if layer is None or layer.image is None:
            return None, None
        bounds = QRect(0, 0, layer.image.width(), layer.image.height())
        saved_alpha = self._canvas._save_alpha(layer, bounds)
        if saved_alpha is None:
            return None, None
        return saved_alpha, layer

    def restore_saved_alpha(self, saved_alpha: Any | None, alpha_layer: Any | None) -> None:
        if saved_alpha is None or alpha_layer is None or alpha_layer.image is None:
            return
        restore_bounds = QRect(0, 0, alpha_layer.image.width(), alpha_layer.image.height())
        self._canvas._restore_alpha(alpha_layer, restore_bounds, saved_alpha)

    def refresh_history_restore(self, command: Any) -> None:
        if not isinstance(command, self._flood_fill_refresh_command_types):
            return
        dirty = command.dirty_region
        target_layer_id = getattr(command, "target_layer_id", None)
        if dirty is None or not target_layer_id:
            return
        layer = self._canvas._get_layer_by_id(target_layer_id)
        if layer is None:
            return
        layer.texture_version += 1
        rect = QRect(dirty.x, dirty.y, dirty.width, dirty.height)
        self._canvas._emit_layer_content_changed(
            layer,
            rect,
            {
                "command": (
                    "pattern_fill"
                    if isinstance(command, self._pattern_fill_command_type)
                    else "bucket_fill"
                )
            },
        )


class CanvasHistoryRestoreService:
    """Own history entry dispatch and patch/command restoration."""

    def __init__(
        self,
        canvas: Any,
        *,
        history_command_type: type[Any],
        history_patch_type: Any,
        resize_entry_type: Any,
        merge_entry_type: Any,
        merge_visible_entry_type: Any,
        flatten_all_entry_type: Any,
        layer_visibility_command_type: Any,
        flood_fill_alpha_command_types: tuple[Any, ...],
        flood_fill_refresh_command_types: tuple[Any, ...],
        pattern_fill_command_type: Any,
        events: Any,
    ) -> None:
        self._canvas = canvas
        self._history_command_type = history_command_type
        self._history_patch_type = history_patch_type
        self._resize_entry_type = resize_entry_type
        self._merge_entry_type = merge_entry_type
        self._merge_visible_entry_type = merge_visible_entry_type
        self._flatten_all_entry_type = flatten_all_entry_type
        self._layer_visibility_command_type = layer_visibility_command_type
        self._events = events
        self._flood_fill_restore = CanvasHistoryFloodFillRestoreHelper(
            canvas,
            flood_fill_alpha_command_types=flood_fill_alpha_command_types,
            flood_fill_refresh_command_types=flood_fill_refresh_command_types,
            pattern_fill_command_type=pattern_fill_command_type,
        )

    def restore_entry(self, entry: Any, *, use_after: bool) -> bool:
        return self._restore_entry_outcome(entry, use_after=use_after).restored

    def _restore_entry_outcome(self, entry: Any, *, use_after: bool) -> EntryRestoreOutcome:
        try:
            if isinstance(entry, self._history_patch_type):
                self.restore_patch(entry, use_after=use_after)
            elif isinstance(entry, self._resize_entry_type):
                snapshot = entry.after if use_after else entry.before
                self._canvas._restore_resize_snapshot(snapshot)
            elif isinstance(entry, self._merge_entry_type):
                self._canvas._restore_merge(entry, use_after=use_after)
            elif isinstance(entry, self._merge_visible_entry_type):
                self._canvas._restore_merge_visible(entry, use_after=use_after)
            elif isinstance(entry, self._flatten_all_entry_type):
                if use_after:
                    self._canvas._do_flatten_all_forward(entry)
                else:
                    self._canvas._do_flatten_all_undo(entry)
            elif isinstance(entry, self._history_command_type):
                if not uses_default_restore_method(self.restore_command, _DEFAULT_RESTORE_COMMAND):
                    return legacy_restore_outcome(
                        self.restore_command(entry.command, use_after=use_after)
                    )
                return self._restore_command_outcome(entry.command, use_after=use_after)
            else:
                return EntryRestoreOutcome(False)
            # These legacy image restoration helpers intentionally return None.
            return EntryRestoreOutcome(True)
        except Exception as exc:
            logger.warning("History entry restore failed: %s", exc)
            return EntryRestoreOutcome(False)

    def restore_command(self, command: Any, *, use_after: bool) -> bool:
        return self._restore_command_outcome(command, use_after=use_after).restored

    def _restore_command_outcome(self, command: Any, *, use_after: bool) -> EntryRestoreOutcome:
        primary_confirmed = False
        try:
            saved_alpha: Any | None = None
            alpha_layer: Any | None = None
            if use_after:
                saved_alpha, alpha_layer = self._flood_fill_restore.save_alpha_for_redo(command)

            if uses_default_restore_method(self._run_history_command, _DEFAULT_RUN_HISTORY_COMMAND):
                primary = self._execute_history_command(command, use_after=use_after)
            else:
                primary = legacy_restore_outcome(
                    self._run_history_command(command, use_after=use_after)
                )
            if not primary.restored:
                return primary
            primary_confirmed = primary.primary_confirmed
            self._flood_fill_restore.restore_saved_alpha(saved_alpha, alpha_layer)
            self._flood_fill_restore.refresh_history_restore(command)
            self._bump_vector_command_texture_versions(command)
            self._publish_visibility_restore(command)
            return EntryRestoreOutcome(True, primary_confirmed)
        except Exception as exc:
            logger.warning("History command restore failed: %s", exc)
            return EntryRestoreOutcome(False, primary_confirmed)

    def _run_history_command(self, command: Any, *, use_after: bool) -> bool:
        return self._execute_history_command(command, use_after=use_after).restored

    def _execute_history_command(self, command: Any, *, use_after: bool) -> EntryRestoreOutcome:
        try:
            raw = command.apply(self._canvas) if use_after else command.revert(self._canvas)
            return EntryRestoreOutcome(bool(raw), raw is True)
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("History command failed: %s", exc)
            return EntryRestoreOutcome(False)

    def _bump_vector_command_texture_versions(self, command: Any) -> None:
        if self._canvas._is_vector_command(command):
            target_layer_id = getattr(command, "layer_id", None) or getattr(
                command,
                "_layer_id",
                None,
            )
            if target_layer_id:
                vector_layer = self._canvas._get_layer_by_id(target_layer_id)
                if vector_layer is not None:
                    vector_layer.texture_version += 1
            else:
                for layer in self._canvas._layers:
                    if layer.layer_type == "vector":
                        layer.texture_version += 1

    def _publish_visibility_restore(self, command: Any) -> None:
        if isinstance(command, self._layer_visibility_command_type):
            visibility_layer = self._canvas._get_layer_by_id(command.layer_id)
            if visibility_layer is not None:
                self._canvas._publish_layer_event(
                    self._events.LAYER_CHANGED,
                    layer=visibility_layer,
                    change_type="visibility",
                )

    def save_flood_fill_alpha_for_history_redo(self, command: Any) -> tuple[Any | None, Any | None]:
        return self._flood_fill_restore.save_alpha_for_redo(command)

    def refresh_flood_fill_history_restore(self, command: Any) -> None:
        self._flood_fill_restore.refresh_history_restore(command)

    def restore_patch(self, patch: Any, *, use_after: bool) -> None:
        if patch.layer_id == self._canvas._selection_id:
            replacement = patch.after if use_after else patch.before
            extent = patch.metadata.get("after_extent" if use_after else "before_extent")
            if extent is not None:
                extent.restore(self._canvas, replacement)
            else:
                bounds = self._canvas._selection_bounds_from_mask(replacement)
                self._canvas.set_selection_mask(replacement, bounds)
            return
        layer = self._canvas._get_layer_by_id(patch.layer_id)
        if layer is None or layer.image is None:
            return

        replacement = patch.after if use_after else patch.before
        expansion = getattr(patch, "backing_expansion", None)
        if expansion is not None:
            geometry = expansion.after if use_after else expansion.before
            geometry.restore_pixels(layer, patch.rect.x(), patch.rect.y(), replacement)
        else:
            is_mask_patch = bool(patch.metadata.get("mask_edit"))
            if use_after and not is_mask_patch:
                from .comic_panels.raster_history import prepare_edge_patch_restore  # noqa: PLC0415

                prepare_edge_patch_restore(self._canvas, layer, patch.rect)
            target = (
                layer.layer_mask if is_mask_patch and layer.layer_mask is not None else layer.image
            )
            offset_x, offset_y = self._canvas._layer_offset(layer)
            local_rect = patch.rect.translated(-offset_x, -offset_y)
            painter = QPainter(target)
            painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
            painter.drawImage(local_rect.topLeft(), replacement)
            painter.end()
        layer.texture_version += 1
        self._canvas._emit_layer_content_changed(layer, patch.rect, patch.metadata)


# Keep definition-time identities: replacing a declaring class method is also
# an existing hook, rather than a new definition of the standard boundary.
_DEFAULT_RESTORE_ENTRY = CanvasHistoryRestoreService.restore_entry
_DEFAULT_RESTORE_COMMAND = CanvasHistoryRestoreService.restore_command
_DEFAULT_RUN_HISTORY_COMMAND = CanvasHistoryRestoreService._run_history_command


class CanvasHistoryService:
    """Facade for history helpers retained behind the canvas facade."""

    def __init__(
        self,
        canvas: Any,
        *,
        history_group_type: Callable[..., Any],
        history_command_type: type[Any],
        history_patch_type: Any,
        resize_entry_type: Any,
        merge_entry_type: Any,
        merge_visible_entry_type: Any,
        flatten_all_entry_type: Any,
        layer_visibility_command_type: Any,
        flood_fill_alpha_command_types: tuple[Any, ...],
        flood_fill_refresh_command_types: tuple[Any, ...],
        pattern_fill_command_type: Any,
        history_changed_event_type: Callable[..., Any],
        events: Any,
    ) -> None:
        self._canvas = canvas
        self._restore_in_progress = False
        self._restore_owner = HistoryRestoreOwner()
        self._restore_generation = 0
        self._failure_scope_factory: Callable[[Any], Any] | None = None
        self._bookkeeping = CanvasHistoryBookkeepingService(
            canvas,
            history_group_type=history_group_type,
            history_command_type=history_command_type,
            history_changed_event_type=history_changed_event_type,
            events=events,
        )
        self._transaction = CanvasHistoryTransactionService(
            canvas,
            history_patch_type=history_patch_type,
            bookkeeping=self._bookkeeping,
        )
        self._restore = CanvasHistoryRestoreService(
            canvas,
            history_command_type=history_command_type,
            history_patch_type=history_patch_type,
            resize_entry_type=resize_entry_type,
            merge_entry_type=merge_entry_type,
            merge_visible_entry_type=merge_visible_entry_type,
            flatten_all_entry_type=flatten_all_entry_type,
            layer_visibility_command_type=layer_visibility_command_type,
            flood_fill_alpha_command_types=flood_fill_alpha_command_types,
            flood_fill_refresh_command_types=flood_fill_refresh_command_types,
            pattern_fill_command_type=pattern_fill_command_type,
            events=events,
        )

    def snapshot(self) -> tuple[bool, bool, int, int]:
        return self._bookkeeping.snapshot()

    def emit_changed(self) -> None:
        self._bookkeeping.emit_changed()

    def clear_direct(self) -> None:
        self._restore_owner = HistoryRestoreOwner()
        self._restore_generation += 1
        self._bookkeeping.clear_direct()

    def _restore_blocked(self) -> bool:
        return self._restore_owner.blocked

    def _peek_group(self, *, redo: bool) -> Any | None:
        stack = self._canvas._redo_stack if redo else self._canvas._undo_stack
        return self._restore_owner.peek(stack, redo=redo)

    def _undo_direct(self) -> bool:
        if self._restore_in_progress or self._restore_blocked():
            return False
        self._restore_in_progress = True
        capture_owner = (
            self._restore_owner if type(self._restore_owner) is HistoryRestoreOwner else None
        )
        previous_capture = (
            capture_owner._capture_in_progress if capture_owner is not None else False
        )
        if capture_owner is not None:
            capture_owner._capture_in_progress = True
        try:
            canvas = self._canvas
            if canvas._active_history_group and canvas._active_history_group.entries:
                canvas._push_history_group(canvas._active_history_group)
                canvas._active_history_group = None
            return self._restore_group(use_after=False)
        except Exception as exc:
            logger.warning("History undo failed: %s", exc)
            return False
        finally:
            if capture_owner is not None:
                capture_owner._capture_in_progress = previous_capture
            self._restore_in_progress = False

    def _redo_direct(self) -> bool:
        if self._restore_in_progress or self._restore_blocked():
            return False
        self._restore_in_progress = True
        capture_owner = (
            self._restore_owner if type(self._restore_owner) is HistoryRestoreOwner else None
        )
        previous_capture = (
            capture_owner._capture_in_progress if capture_owner is not None else False
        )
        if capture_owner is not None:
            capture_owner._capture_in_progress = True
        try:
            return self._restore_group(use_after=True)
        except Exception as exc:
            logger.warning("History redo failed: %s", exc)
            return False
        finally:
            if capture_owner is not None:
                capture_owner._capture_in_progress = previous_capture
            self._restore_in_progress = False

    def _restore_group(self, *, use_after: bool) -> bool:
        document = getattr(self._canvas, "_doc", None)
        owner = self._restore_owner
        scope = self._failure_scope_factory(owner) if self._failure_scope_factory else None
        outcome = restore_history_group(self._canvas, self, use_after=use_after, scope=scope)
        if outcome.reason is not None:
            notify = (
                scope is None
                and self._restore_owner is owner
                and getattr(self._canvas, "_doc", None) is document
            )
            try:
                if scope is not None:
                    notify = scope.report(outcome)
            except Exception as exc:
                logger.warning("History failure reporting failed (%s)", type(exc).__name__)
            finally:
                if notify:
                    self.emit_changed()
        return outcome.committed

    def record_patch(self, label: str, patch: Any) -> None:
        self._bookkeeping.record_patch(label, patch)

    def record_command(self, label: str, command: Any) -> None:
        self._bookkeeping.record_command(label, command)

    def push_group(self, group: Any) -> None:
        self._bookkeeping.push_group(group)

    def begin_transaction(self, label: str) -> None:
        self._transaction.begin_transaction(label)

    def end_transaction(self) -> None:
        self._transaction.end_transaction()

    def flush_deferred_paint(self) -> None:
        self._transaction.flush_deferred_paint()

    def restore_entry(self, entry: Any, *, use_after: bool) -> bool:
        return self._restore.restore_entry(entry, use_after=use_after)

    def _restore_entry_outcome(self, entry: Any, *, use_after: bool) -> EntryRestoreOutcome:
        if not uses_default_restore_method(self.restore_entry, _DEFAULT_HISTORY_RESTORE_ENTRY):
            return legacy_restore_outcome(self.restore_entry(entry, use_after=use_after))
        if not uses_default_restore_method(self._restore.restore_entry, _DEFAULT_RESTORE_ENTRY):
            return legacy_restore_outcome(self._restore.restore_entry(entry, use_after=use_after))
        return self._restore._restore_entry_outcome(entry, use_after=use_after)

    def restore_command(self, command: Any, *, use_after: bool) -> bool:
        return self._restore.restore_command(command, use_after=use_after)

    def save_flood_fill_alpha_for_history_redo(self, command: Any) -> tuple[Any | None, Any | None]:
        return self._restore.save_flood_fill_alpha_for_history_redo(command)

    def refresh_flood_fill_history_restore(self, command: Any) -> None:
        self._restore.refresh_flood_fill_history_restore(command)

    def restore_patch(self, patch: Any, *, use_after: bool) -> None:
        self._restore.restore_patch(patch, use_after=use_after)


_DEFAULT_HISTORY_RESTORE_ENTRY = CanvasHistoryService.restore_entry
