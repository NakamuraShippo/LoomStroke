"""Handle recovery selection without equating dismissal with data deletion."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from ..io.autosave import RecoveryInfo
from .dialogs.recovery_dialog import RecoveryDialog

logger = logging.getLogger(__name__)


def handle_recovery_dialog(
    recoveries: list[Any],
    *,
    manager: Any,
    window: Any = None,
    dialog_factory: Callable[..., Any] | None = None,
) -> None:
    valid = [entry for entry in recoveries if isinstance(entry, RecoveryInfo)]
    if manager is None:
        return
    tracker = getattr(manager, "_revision_tracker", None)
    while valid:
        dialog = (dialog_factory or RecoveryDialog)(valid, parent=window)
        if dialog.exec() != dialog.DialogCode.Accepted:
            if dialog.discard_requested is True:
                manager.cleanup_all_old_sessions()
            return
        selected = dialog.selected_recovery
        if selected is None or selected not in valid:
            return
        epoch = getattr(tracker, "document_epoch", None)
        if manager.recover(selected):
            _mark_recovered(window, selected)
            return
        logger.warning("Recovery failed; candidates retained")
        notify = getattr(dialog, "report_recovery_failure", None)
        if callable(notify):
            notify(selected.file_path)
        if getattr(tracker, "document_epoch", None) != epoch:
            return
        valid = [entry for entry in valid if entry.file_path != selected.file_path]


def _mark_recovered(window: Any, selected: RecoveryInfo) -> None:
    marker = getattr(window, "mark_document_recovered_from_autosave", None)
    if callable(marker):
        original_identity = selected.original_file_identity
        if original_identity is None:
            marker(original_path=selected.original_path, recovery_path=selected.file_path)
        else:
            marker(
                original_path=selected.original_path,
                recovery_path=selected.file_path,
                original_identity=original_identity,
            )
    logger.info("Document recovered; recovery sources retained")
