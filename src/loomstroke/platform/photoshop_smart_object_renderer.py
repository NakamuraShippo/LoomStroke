"""Run one isolated Smart Object render in installed Windows Photoshop."""

from __future__ import annotations

import os
import shutil
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from threading import Event

if sys.platform == "win32":
    import winreg

_APP_PATH = r"Software\Microsoft\Windows\CurrentVersion\App Paths\Photoshop.exe"
_PROCESS_TIMEOUT = 90.0
_POLL_INTERVAL = 0.1
_PSD_LIMIT = 256 * 1024 * 1024
_PSD_HEADER = b"8BPS\x00\x01"
_PSB_HEADER = b"8BPS\x00\x02"

# Read only fixed files beside this script. A terminal status is published
# after closing the scratch document and restoring the original UI state.
_RENDER_SCRIPT = """\
#target photoshop
(function () {
    var folder = new File($.fileName).parent;
    function file(name) { return new File(folder.fsName + '/' + name); }
    function c(id) { return charIDToTypeID(id); }
    function s(id) { return stringIDToTypeID(id); }
    function ensureRunning() {
        if (!file('run').exists) throw new Error('Cancelled');
    }

    var prior = app.documents.length ? app.activeDocument : null;
    var dialogs = app.displayDialogs;
    var doc = null;
    var stage = 'open';
    var status = '';
    try {
        ensureRunning();
        var original = file('template.psd');
        var replacement = file('source.psd');
        if (!replacement.exists) replacement = file('source.psb');
        var output = file('rendered.psd');
        if (!original.exists || !replacement.exists || output.exists) throw new Error('Files');
        app.displayDialogs = DialogModes.NO;
        var opened = app.open(original);
        if (opened.fullName.fsName.toLowerCase() !== original.fsName.toLowerCase()) {
            throw new Error('Unexpected document');
        }
        doc = opened;
        stage = 'template';
        if (doc.layers.length !== 1 || doc.layers[0].typename !== 'ArtLayer' ||
            doc.layers[0].kind !== LayerKind.SMARTOBJECT) throw new Error('Expected Smart Object');
        doc.activeLayer = doc.layers[0];
        var reference = new ActionReference();
        reference.putEnumerated(c('Lyr '), c('Ordn'), c('Trgt'));
        var smartObject = executeActionGet(reference).getObjectValue(s('smartObject'));
        if (smartObject.hasKey(s('linked')) && smartObject.getBoolean(s('linked'))) {
            throw new Error('Expected embedded contents');
        }

        stage = 'replace';
        ensureRunning();
        var descriptor = new ActionDescriptor();
        descriptor.putPath(c('null'), replacement);
        executeAction(s('placedLayerReplaceContents'), descriptor, DialogModes.NO);

        stage = 'save';
        ensureRunning();
        var options = new PhotoshopSaveOptions();
        options.layers = true;
        options.embedColorProfile = true;
        doc.saveAs(output, options, true, Extension.LOWERCASE);
        status = 'ok';
    } catch (error) {
        status = 'error:' + stage;
    } finally {
        try {
            if (doc) doc.close(SaveOptions.DONOTSAVECHANGES);
        } catch (error) {
            status = 'error:restore';
        }
        try {
            if (prior) app.activeDocument = prior;
        } catch (error) {
            status = 'error:restore';
        }
        try {
            app.displayDialogs = dialogs;
        } catch (error) {
            status = 'error:restore';
        }
    }

    if (!file('run').exists) return;
    var finished = file('status.part');
    finished.encoding = 'ASCII';
    if (finished.open('w')) {
        var written = finished.writeln(status);
        var closed = finished.close();
        if (written && closed) finished.rename('status.txt');
    }
}());
"""


class PhotoshopSmartObjectRenderError(ValueError):
    """Photoshop could not safely produce the requested native preview."""


def _registered_executables() -> Iterator[str]:
    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            try:
                with winreg.OpenKey(hive, _APP_PATH, 0, winreg.KEY_READ | view) as key:
                    value, value_type = winreg.QueryValueEx(key, "")
                if value_type in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) and isinstance(value, str):
                    yield os.path.expandvars(value).strip().strip('"')
            except OSError:
                continue


def _local_executable(path: Path) -> bool:
    return (
        path.is_absolute()
        and not path.drive.startswith("\\\\")
        and path.name.casefold() == "photoshop.exe"
        and path.is_file()
    )


def _find_photoshop() -> Path | None:
    if sys.platform != "win32":
        return None
    for value in _registered_executables():
        executable = Path(value)
        if _local_executable(executable):
            return executable
    program_files = os.environ.get("PROGRAMW6432") or os.environ.get("PROGRAMFILES")
    if not program_files:
        return None
    adobe = Path(program_files) / "Adobe"
    candidates = sorted(adobe.glob("Adobe Photoshop*/Photoshop.exe"), reverse=True)
    return next((path for path in candidates if _local_executable(path)), None)


def _validate_document(path: Path, *, psd_only: bool) -> None:
    formats = {".psd": _PSD_HEADER, ".psb": _PSB_HEADER}
    suffix = path.suffix.lower()
    if suffix not in formats or (psd_only and suffix != ".psd") or not path.is_file():
        raise PhotoshopSmartObjectRenderError("Photoshop preview requires a valid PSD or PSB file.")
    if not 26 <= path.stat().st_size <= _PSD_LIMIT:
        raise PhotoshopSmartObjectRenderError(
            "Photoshop preview file exceeds the supported limits."
        )
    with path.open("rb") as stream:
        if stream.read(6) != formats[suffix]:
            raise PhotoshopSmartObjectRenderError("Photoshop preview file has an invalid header.")


def _launch(executable: Path, script: Path) -> None:
    try:
        os.startfile(str(executable), "open", f'-r "{script}"', str(executable.parent), 0)
    except OSError as error:
        raise PhotoshopSmartObjectRenderError(
            "Photoshop could not start the preview script."
        ) from error


def _check_cancelled(cancelled: Event | None, marker: Path | None = None) -> None:
    if cancelled is not None and cancelled.is_set():
        if marker is not None:
            marker.unlink(missing_ok=True)
        raise PhotoshopSmartObjectRenderError("Photoshop preview was cancelled.")


def _wait_for_photoshop(scratch: Path, cancelled: Event | None) -> None:
    status = scratch / "status.txt"
    marker = scratch / "run"
    deadline = time.monotonic() + _PROCESS_TIMEOUT
    while True:
        _check_cancelled(cancelled, marker)
        if status.is_file():
            with status.open("rb") as stream:
                value = stream.read(64).strip()
            if value == b"ok":
                return
            stage = {
                b"error:open": "open the preview template",
                b"error:template": "identify its embedded Smart Object",
                b"error:replace": "replace the contents",
                b"error:save": "save the preview",
                b"error:restore": "restore the previous document",
            }.get(value)
            if stage is None:
                raise PhotoshopSmartObjectRenderError(
                    "Photoshop returned an invalid preview status."
                )
            raise PhotoshopSmartObjectRenderError(f"Photoshop could not {stage}.")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            marker.unlink(missing_ok=True)
            raise PhotoshopSmartObjectRenderError("Photoshop did not finish rendering in time.")
        interval = min(remaining, _POLL_INTERVAL)
        if cancelled is None:
            time.sleep(interval)
        else:
            cancelled.wait(interval)


def render_with_photoshop(
    template: Path,
    replacement: Path,
    result: Path,
    *,
    cancelled: Event | None = None,
) -> None:
    """Render one prepared, local, single-embedded-layer template into a new PSD.

    The template and replacement must already have passed PSD content validation
    in the caller. Run this blocking operation off the GUI thread.
    """
    try:
        _check_cancelled(cancelled)
        if result.suffix.lower() != ".psd" or result.exists() or result.is_symlink():
            raise PhotoshopSmartObjectRenderError("A new PSD path is required for the preview.")
        _validate_document(template, psd_only=True)
        _validate_document(replacement, psd_only=False)
        executable = _find_photoshop()
        if executable is None:
            raise PhotoshopSmartObjectRenderError("Installed Windows Photoshop was not found.")
        with TemporaryDirectory(
            prefix=".loomstroke-photoshop-", dir=result.parent, ignore_cleanup_errors=True
        ) as directory:
            scratch = Path(directory).resolve()
            local_source = scratch / ("source" + replacement.suffix.lower())
            local_template = scratch / "template.psd"
            shutil.copyfile(template, local_template)
            shutil.copyfile(replacement, local_source)
            script = scratch / "render.jsx"
            script.write_text(_RENDER_SCRIPT, encoding="ascii")
            marker = scratch / "run"
            marker.touch(exist_ok=False)
            _check_cancelled(cancelled, marker)
            _launch(executable, script)
            # The Windows launcher may forward to an existing instance.
            _wait_for_photoshop(scratch, cancelled)
            output = scratch / "rendered.psd"
            _validate_document(output, psd_only=True)
            _check_cancelled(cancelled, marker)
            if result.exists() or result.is_symlink():
                raise PhotoshopSmartObjectRenderError("The preview path is already in use.")
            # Windows rename publishes on the same volume and refuses to
            # overwrite a result that appeared while Photoshop was running.
            output.rename(result)
    except OSError as error:
        raise PhotoshopSmartObjectRenderError(
            "Could not exchange Smart Object files with Photoshop."
        ) from error
