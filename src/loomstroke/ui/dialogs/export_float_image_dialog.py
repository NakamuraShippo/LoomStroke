"""Choose how a 32-bit document is exported (Step 5-9c)."""

from __future__ import annotations

from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QVBoxLayout,
    QWidget,
)

from ...io.float_image_export import FloatExport
from ..translations import translate_with_fallback

LABELS = {
    FloatExport.EXR: "32-bit values (OpenEXR)",
    FloatExport.TIFF: "32-bit values (TIFF)",
    FloatExport.HDR: "32-bit values (Radiance HDR)",
    FloatExport.PNG_16: "As shown, 16-bit (PNG)",
    FloatExport.PNG_8: "As shown, 8-bit (PNG)",
}
VALUES_NOTE = "Keeps every value, also those above 1.0. The exposure is not applied."
HDR_NOTE = (
    "Keeps values above 1.0 less precisely, without transparency. The exposure is not applied."
)
SHOWN_NOTE = "Writes the image as it looks now, at an exposure of {exposure} EV."


class ExportFloatImageDialog(QDialog):
    """The formats that keep the values, and those that hold the picture as it is shown."""

    def __init__(self, *, exposure: float, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._exposure = f"{exposure:+.1f}" if round(exposure, 1) else "0"
        self.setWindowTitle(translate_with_fallback("ExportImageDialog", "Export Image"))
        self.format_combo = QComboBox(self)
        for choice, label in LABELS.items():
            self.format_combo.addItem(_text(label), choice.name)
        self.note = QLabel(self)
        self.note.setWordWrap(True)
        self.format_combo.currentIndexChanged.connect(self._refresh)

        form = QFormLayout()
        form.addRow(translate_with_fallback("ExportImageDialog", "Format:"), self.format_combo)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel, self
        )
        for button, label in (
            (QDialogButtonBox.StandardButton.Ok, "Export..."),
            (QDialogButtonBox.StandardButton.Cancel, "Cancel"),
        ):
            buttons.button(button).setText(translate_with_fallback("ExportImageDialog", label))
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(self.note)
        layout.addWidget(buttons)
        self._refresh()

    def choice(self) -> FloatExport:
        return FloatExport[self.format_combo.currentData()]

    def _refresh(self) -> None:
        choice = self.choice()
        if choice.as_shown:
            note = _text(SHOWN_NOTE).format(exposure=self._exposure)
        else:
            note = _text(HDR_NOTE if choice is FloatExport.HDR else VALUES_NOTE)
        self.note.setText(note)


def _text(source: str) -> str:
    return translate_with_fallback("NewDocumentColor", source)
