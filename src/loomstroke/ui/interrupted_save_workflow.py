"""Offer a separate copy or explicit deletion of verified interrupted saves."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Literal
from zipfile import BadZipFile

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFileDialog, QMessageBox, QWidget

from ..core.interrupted_save_archive import interrupted_archive_candidates, is_owned_staging_path
from ..io.interrupted_save_file import (
    FileIdentity,
    check_interrupted_file,
    copy_interrupted_file,
    delete_interrupted_file,
    interrupted_file_identity,
)
from ..io.layer_io import LayerIO
from ..io.lstroke_paths import document_save_path
from .translations import translate_with_fallback


def _ts(text: str) -> str:
    return translate_with_fallback("RecoveryDialog", text)


def _message_box(window: QWidget | None, text: str) -> QMessageBox:
    box = QMessageBox(window)
    box.setWindowTitle(_ts("Interrupted Save"))
    box.setTextFormat(Qt.TextFormat.PlainText)
    box.setText(text)
    return box


def _choose_action(
    window: QWidget | None, path: Path, *, can_delete: bool
) -> Literal["copy", "delete", "later"]:
    box = _message_box(
        window,
        _ts("A possible interrupted save file was found for this document.\n\n{file_name}").format(
            file_name=path.name
        ),
    )
    copy = box.addButton(
        translate_with_fallback("MainWindow", "Save As..."), QMessageBox.ButtonRole.ActionRole
    )
    delete = (
        box.addButton(
            translate_with_fallback("LayerPanel", "Delete"), QMessageBox.ButtonRole.DestructiveRole
        )
        if can_delete
        else None
    )
    later = box.addButton(_ts("Later"), QMessageBox.ButtonRole.RejectRole)
    box.setDefaultButton(later)
    box.setEscapeButton(later)
    box.exec()
    selected = box.clickedButton()
    if selected is copy:
        return "copy"
    if delete is not None and selected is delete:
        return "delete"
    return "later"


def _copy_destination(window: QWidget | None, target: Path) -> Path | None:
    default = target.with_name(f"{target.stem}-recovered.lstroke")
    name, _filter = QFileDialog.getSaveFileName(
        window,
        translate_with_fallback("MainWindow", "Save As..."),
        str(default),
        translate_with_fallback("MainWindow", "LoomStroke Project (*.lstroke)"),
        options=QFileDialog.Option.DontConfirmOverwrite,
    )
    if not name:
        return None
    return document_save_path(name)


def _confirm_delete(window: QWidget | None, path: Path) -> bool:
    box = _message_box(
        window,
        _ts("Delete the interrupted save file {file_name}? This cannot be undone.").format(
            file_name=path.name
        ),
    )
    box.setIcon(QMessageBox.Icon.Warning)
    box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
    box.setDefaultButton(QMessageBox.StandardButton.No)
    box.exec()
    return box.clickedButton() is box.button(QMessageBox.StandardButton.Yes)


def _warn(window: QWidget | None, text: str) -> None:
    box = _message_box(window, text)
    box.setIcon(QMessageBox.Icon.Warning)
    box.setStandardButtons(QMessageBox.StandardButton.Ok)
    box.exec()


def _protected(path: Path, protected_paths: Callable[[], Iterable[Path]]) -> bool:
    try:
        resolved = path.resolve()
        return any(resolved == protected.resolve() for protected in protected_paths())
    except (OSError, RuntimeError, TypeError):
        # If ownership is unclear, offer preservation only.
        return True


def _recheck(target: Path, candidate: Path, identity: FileIdentity) -> None:
    if candidate.resolve() == target.resolve() or candidate not in interrupted_archive_candidates(
        target
    ):
        raise OSError("Interrupted save archive is no longer eligible")
    check_interrupted_file(candidate, identity)


def _save_copy(
    window: QWidget | None, target: Path, candidate: Path, identity: FileIdentity
) -> None:
    destination = _copy_destination(window, target)
    if destination is None:
        return
    try:
        _recheck(target, candidate, identity)
        if destination.resolve() == target.resolve():
            raise FileExistsError("The original save destination is reserved")
        copy_interrupted_file(candidate, destination, identity)
    except (OSError, RuntimeError):
        _warn(
            window,
            _ts("Could not save a copy of {file_name}. The interrupted save file was kept.").format(
                file_name=candidate.name
            ),
        )


def _delete_candidate(
    window: QWidget | None,
    target: Path,
    candidate: Path,
    identity: FileIdentity,
    protected_paths: Callable[[], Iterable[Path]],
) -> None:
    if not _confirm_delete(window, candidate):
        return
    try:
        _recheck(target, candidate, identity)
        if not is_owned_staging_path(target, candidate) or _protected(candidate, protected_paths):
            raise OSError("The interrupted save archive is in use")
        delete_interrupted_file(candidate, identity)
    except (OSError, RuntimeError):
        _warn(
            window,
            _ts("Could not delete the interrupted save file {file_name}.").format(
                file_name=candidate.name
            ),
        )


def offer_interrupted_save_archives(
    window: QWidget | None, target: Path, *, protected_paths: Callable[[], Iterable[Path]]
) -> None:
    """Offer older candidates before saving; dismissal and failures leave saving available."""
    layer_io = LayerIO()
    for candidate in interrupted_archive_candidates(target):
        try:
            identity = interrupted_file_identity(candidate)
            _recheck(target, candidate, identity)
            metadata, _entries = layer_io.read_page_directory(candidate)
            if metadata.missing_mask_count:
                raise ValueError("Interrupted save archive contains missing layer masks")
            check_interrupted_file(candidate, identity)
        except (OSError, ValueError, BadZipFile, RuntimeError):
            _warn(
                window,
                _ts("Could not verify the interrupted save file {file_name}. It was kept.").format(
                    file_name=candidate.name
                ),
            )
            continue
        can_delete = is_owned_staging_path(target, candidate) and not _protected(
            candidate, protected_paths
        )
        action = _choose_action(window, candidate, can_delete=can_delete)
        if action == "later":
            return
        if action == "copy":
            _save_copy(window, target, candidate, identity)
        elif can_delete:
            _delete_candidate(window, target, candidate, identity, protected_paths)
