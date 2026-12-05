"""Select a safe first destination for a recovered document."""

from __future__ import annotations

import logging
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from pathlib import Path
from typing import Any

from ..core.recovered_overwrite import (
    RecoveredOverwrite,
    confirm_recovered_overwrite,
    current_file_identity,
)
from ..core.saved_page_source import FileIdentity
from ..io.lstroke_paths import document_save_path

logger = logging.getLogger(__name__)


def _save_path(path: Path) -> Path:
    return document_save_path(path).resolve()


class RecoverySaveSession:
    """Keep one recovered document's source and first-save decisions together."""

    def __init__(
        self,
        original: Path | None,
        source: Path,
        *,
        original_identity: FileIdentity | None,
        allow_original: bool,
    ) -> None:
        self.original = original
        self.source = source
        self._original_identity = original_identity
        self._allow_original = allow_original
        self._approved: RecoveredOverwrite | None = None
        self._selecting = False

    def select(
        self, window: Any, guard: Any, message_box: Callable[[], Any], *, save_as: bool
    ) -> Path | None:
        if self._selecting or guard._save_in_flight():
            return None
        self._selecting = True
        self._approved = None
        scope = guard.capture_state()
        capture_blocked = guard._capture_blocked()

        def current() -> bool:
            return (
                guard.capture_state() == scope
                and not guard._save_in_flight()
                and guard._capture_blocked() == capture_blocked
            )

        target = window._document_path
        try:
            if save_as or target is None:
                target = window._prompt_save_path()
            if target is None or not current():
                return None
            candidate = _save_path(target)
            source = _save_path(self.source)
            if candidate == source:
                self._report_failed_target(window, message_box, candidate)
                return None
            if self.original is None or candidate != _save_path(self.original):
                return target
            return self._choose_original(window, message_box, current, target, source)
        except (OSError, RuntimeError, ValueError):
            logger.warning("Recovered document save target could not be confirmed", exc_info=True)
            if target is not None:
                self._report_failed_target(window, message_box, target)
            return None
        finally:
            self._selecting = False

    def _choose_original(
        self,
        window: Any,
        message_box: Callable[[], Any],
        current: Callable[[], bool],
        target: Path,
        source: Path,
    ) -> Path | None:
        candidate = _save_path(target)
        if not self._allow_original:
            self._report_failed_target(window, message_box, candidate)
            return None
        observed = current_file_identity(candidate)
        choice = self._ask(window, message_box, candidate, observed)
        if not current():
            return None
        if choice == "replace":
            consent = RecoveredOverwrite(candidate, observed)
            consent.assert_current()
            self._approved = consent
            return target
        if choice == "copy":
            copy = window._prompt_save_path()
            if copy is not None and current() and _save_path(copy) not in (source, candidate):
                return copy
        return None

    @staticmethod
    def _report_failed_target(window: Any, message_box: Callable[[], Any], target: Path) -> None:
        message_box().warning(
            window,
            window._ts("Save Failed"),
            window._ts("Failed to write {path}").format(path=target),
        )

    def _ask(
        self,
        window: Any,
        message_box: Callable[[], Any],
        path: Path,
        current_identity: FileIdentity | None,
    ) -> str | None:
        box_type = message_box()
        box = box_type(window)
        box.setWindowTitle(window._ts("Save Project"))
        if current_identity is None:
            message = window._ts("Recovered {name} from autosave. Save to keep recovered changes.")
            box.setText(message.format(name=path.name))
        else:
            box.setText(
                window._ts("{name} already exists and will be replaced. Continue?").format(
                    name=path.name
                )
            )
        if current_identity is not None and current_identity != self._original_identity:
            box.setInformativeText(
                window._ts("The original file may have changed since this autosave.")
            )
        save_copy = box.addButton(window._ts("Save As"), box_type.ButtonRole.AcceptRole)
        replace = box.addButton(window._ts("Replace"), box_type.ButtonRole.DestructiveRole)
        box.addButton(box_type.StandardButton.Cancel)
        box.setDefaultButton(save_copy)
        box.exec()
        clicked = box.clickedButton()
        if clicked is save_copy:
            return "copy"
        if clicked is replace:
            return "replace"
        return None

    def save_context(self, service: object) -> AbstractContextManager[None]:
        pending = self._approved
        self._approved = None
        if pending is not None:
            return confirm_recovered_overwrite(service, pending)
        return nullcontext()
