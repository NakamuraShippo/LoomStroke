"""Export or replace editable contents from one imported Smart Object layer."""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from pathlib import Path, PureWindowsPath
from threading import Event
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QFileDialog, QMenu, QMessageBox

from loomstroke.core.layer_command_commit_context import _LayerCommandContext
from loomstroke.core.linked_assets import ResourcePlacePlanner
from loomstroke.core.psd_smart_object_edit import (
    export_smart_object_contents,
    get_smart_object,
    has_smart_object,
    replace_smart_object_contents,
    replace_smart_object_contents_async,
    smart_object_contents_suffix,
)
from loomstroke.platform.photoshop_smart_object_renderer import PhotoshopSmartObjectRenderError
from loomstroke.ui._dock_safe import is_valid
from loomstroke.ui.document_path_locator import DocumentPathLocator
from loomstroke.ui.translations import translate_with_fallback

logger = logging.getLogger(__name__)


def _ts(text: str) -> str:
    return translate_with_fallback("LayerPanel", text)


class _SmartObjectScope:
    """Keep a modal dialog's result attached to the original asset and layer."""

    def __init__(self, panel: Any, canvas: Any, layer: Any, asset: Any) -> None:
        self.panel, self.canvas, self.layer, self.asset = panel, canvas, layer, asset
        self.host = panel._host_api
        self.pages = getattr(self.host, "pages", None)
        self.context = _LayerCommandContext(canvas, (layer,))
        self.texture_version = layer.texture_version
        self.metadata = layer.metadata

    def current(self) -> bool:
        return (
            self.panel._host_api is self.host
            and self.panel._get_canvas() is self.canvas
            and getattr(self.host, "pages", None) is self.pages
            and self.context.current()
            and self.panel._resolve_canvas_layer(self.layer.id) is self.layer
            and self.layer.texture_version == self.texture_version
            and self.layer.metadata is self.metadata
            and get_smart_object(self.layer) == self.asset
        )


def add_smart_object_actions(panel: Any, menu: QMenu, layer: Any) -> None:
    if not has_smart_object(layer):
        return
    export = menu.addAction(_ts("Export Smart Object Contents…"))
    export.triggered.connect(lambda: _export_contents(panel, layer))
    replace = menu.addAction(_ts("Replace Smart Object Contents…"))
    replace.triggered.connect(lambda: _replace_contents(panel, layer))


def _capture_scope(panel: Any, layer: Any, title: str) -> _SmartObjectScope | None:
    if not is_valid(panel):
        return None
    canvas = panel._get_canvas()
    asset = get_smart_object(layer)
    if canvas is None or panel._resolve_canvas_layer(layer.id) is not layer or asset is None:
        _warn_target_changed(panel, title)
        return None
    return _SmartObjectScope(panel, canvas, layer, asset)


def _warn_target_changed(panel: Any, title: str) -> None:
    QMessageBox.warning(
        panel,
        title,
        _ts("The smart object changed while the dialog was open. Select it again and retry."),
    )


def _suggested_name(asset: Any, extension: str) -> str:
    stem = ResourcePlacePlanner.sanitize_name(PureWindowsPath(asset.source_name).stem)
    # Keep Unicode display names within common UTF-8 filesystem limits. The
    # prefix also makes DOS device-name stems safe when proposing a new file.
    stem = stem.encode("utf-8", errors="ignore")[:160].decode("utf-8", errors="ignore").rstrip(" .")
    return f"smart-object-{stem}{extension}"


def _export_contents(panel: Any, layer: Any) -> None:
    title = _ts("Export Smart Object Contents…")
    scope = _capture_scope(panel, layer, title)
    if scope is None:
        return
    extension = smart_object_contents_suffix(scope.asset)
    selected, _ = QFileDialog.getSaveFileName(
        panel,
        title,
        _suggested_name(scope.asset, extension),
        _ts("Photoshop (*.psd *.psb)"),
    )
    if not selected or not is_valid(panel):
        return
    if not scope.current():
        _warn_target_changed(panel, title)
        return
    try:
        target = Path(selected)
        if not target.suffix:
            # A different completed path did not receive Qt's overwrite prompt.
            completed = target.with_suffix(extension)
            if not completed.exists() and not completed.is_symlink():
                target = completed
        if target.suffix.lower() != extension:
            QMessageBox.warning(
                panel,
                title,
                _ts("Choose a filename ending in {extension}.").format(extension=extension),
            )
            return
        if scope.asset.link is not None:
            export_smart_object_contents(
                scope.asset, target, document_dir=DocumentPathLocator().document_dir()
            )
        else:
            export_smart_object_contents(scope.asset, target)
    except Exception:
        logger.exception("Smart object contents export failed")
        QMessageBox.warning(
            panel,
            title,
            _ts(
                "Could not export the smart object contents. Choose a writable location and retry."
            ),
        )


def _replace_contents(panel: Any, layer: Any) -> None:
    previous = getattr(panel, "_smart_object_replacement_task", None)
    if previous is not None and not previous.done():
        return
    title = _ts("Replace Smart Object Contents…")
    scope = _capture_scope(panel, layer, title)
    if scope is None:
        return
    selected, _ = QFileDialog.getOpenFileName(panel, title, "", _ts("Photoshop (*.psd *.psb)"))
    if not selected or not is_valid(panel):
        return
    if not scope.current():
        _warn_target_changed(panel, title)
        return
    path = Path(selected)
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        _replace_synchronously(scope, title, path)
    else:
        _start_async_replacement(loop, scope, title, path)


def _start_async_replacement(
    loop: asyncio.AbstractEventLoop, scope: _SmartObjectScope, title: str, path: Path
) -> None:
    cancelled = Event()
    panel = scope.panel
    task = loop.create_task(_replace_async(scope, title, path, cancelled))
    panel._smart_object_replacement_task = task

    app = QApplication.instance()
    closing = getattr(panel.window(), "window_closing", None)
    signals = tuple(signal for signal in (closing, app.aboutToQuit if app else None) if signal)

    def stop() -> None:
        cancelled.set()
        task.cancel()

    def disconnect(_task: asyncio.Task) -> None:
        for signal in signals:
            with suppress(RuntimeError, TypeError):
                signal.disconnect(stop)

    for signal in signals:
        signal.connect(stop)
    task.add_done_callback(disconnect)


def _replace_synchronously(scope: _SmartObjectScope, title: str, path: Path) -> None:
    try:
        if replace_smart_object_contents(scope.canvas, scope.layer, scope.asset, path):
            return
    except PhotoshopSmartObjectRenderError:
        logger.warning("Photoshop Smart Object preview failed", exc_info=True)
        _warn_replacement_failure(scope, title, photoshop=True)
        return
    except Exception:
        logger.exception("Smart object contents replacement failed")
    _warn_replacement_failure(scope, title)


async def _replace_async(
    scope: _SmartObjectScope, title: str, path: Path, cancelled: Event
) -> None:
    panel = scope.panel
    if not is_valid(panel):
        return
    if not scope.current():
        _warn_target_changed(panel, title)
        return
    panel.setCursor(Qt.CursorShape.WaitCursor)
    try:
        if await replace_smart_object_contents_async(
            scope.canvas, scope.layer, scope.asset, path, cancelled=cancelled
        ):
            return
    except PhotoshopSmartObjectRenderError:
        logger.warning("Photoshop Smart Object preview failed", exc_info=True)
        _warn_replacement_failure(scope, title, photoshop=True)
        return
    except Exception:
        logger.exception("Smart object contents replacement failed")
    finally:
        if is_valid(panel):
            panel.unsetCursor()
    _warn_replacement_failure(scope, title)


def _warn_replacement_failure(
    scope: _SmartObjectScope, title: str, *, photoshop: bool = False
) -> None:
    panel = scope.panel
    if not is_valid(panel):
        return
    if not scope.current():
        _warn_target_changed(panel, title)
        return
    if photoshop:
        QMessageBox.warning(
            panel,
            title,
            _ts(
                "Photoshop could not update the Smart Object preview. "
                "Check that Photoshop is available and try again."
            ),
        )
        return
    QMessageBox.warning(
        panel,
        title,
        _ts(
            "Could not replace the smart object contents. "
            "Choose a supported PSD or PSB with the original canvas size and retry."
        ),
    )
