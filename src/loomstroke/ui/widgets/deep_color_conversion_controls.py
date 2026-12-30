"""Convert the whole document between 8 and 16 bits, inside the Document Mode dialog."""

import logging
from concurrent.futures import ThreadPoolExecutor

from PySide6.QtCore import QEvent, QTimer, Signal
from PySide6.QtWidgets import QLabel, QPushButton, QVBoxLayout, QWidget

from loomstroke.core.deep_color.document_convert_check import (
    REASONS,
    DeepColorConversionRefused,
)
from loomstroke.core.deep_color.document_convert_command import DeepColorDocumentConvertCommand
from loomstroke.core.deep_color.edit_guard import is_deep_color_document
from loomstroke.ui.translations import TranslationBinder, translate_with_fallback

# How many refused layers the status names before "and N more".
_NAMED_LAYERS = 5


class DeepColorConversionControls(QWidget):
    converted = Signal(str)  # The mode id the document now has.

    def __init__(self, canvas, pages, parent=None):
        super().__init__(parent)
        self.canvas, self.pages = canvas, pages
        self._future = None
        self._executor = None
        self._command = None
        self._status: list[tuple[str, dict]] = []
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._complete_conversion)
        self.destroyed.connect(self._shutdown)
        self._translations = TranslationBinder(self._ts)
        layout = QVBoxLayout(self)
        self.description = QLabel(self)
        self.description.setWordWrap(True)
        self._translations.register(
            self.description.setText, "Convert all pages between 8 and 16 bits per channel."
        )
        layout.addWidget(self.description)
        self.convert_button = QPushButton(self)
        self.convert_button.clicked.connect(self.convert)
        layout.addWidget(self.convert_button)
        self.status = QLabel(self)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.refresh()

    @staticmethod
    def _ts(source):
        return translate_with_fallback("DeepColorConversion", source)

    def _available(self):
        return (
            self.canvas is not None
            and hasattr(self.canvas, "native_cmyk")
            and self.pages is not None
            and hasattr(self.pages, "_book_history")
        )

    def _target_bits(self):
        return 8 if self._available() and is_deep_color_document(self.canvas) else 16

    def refresh(self):
        """Decide the button's text and state from the document; the only place that does."""
        self._translations.retranslate()
        available = self._available()
        self.convert_button.setText(
            self._ts("Convert Document to 8-bit")
            if self._target_bits() == 8
            else self._ts("Convert Document to 16-bit")
        )
        cmyk = available and self.canvas.native_cmyk().profile() is not None
        self.convert_button.setEnabled(self._future is None and available and not cmyk)
        if cmyk:
            self._status = [("CMYK documents cannot be converted to 16-bit.", {})]
        self.status.setText(
            "\n".join(self._line(source, values) for source, values in self._status)
        )
        self.status.setVisible(bool(self._status))  # No empty line until there is something to say.

    def _line(self, source, values):
        # A reason is kept as its source text, so that it follows a change of language too.
        if "reason" in values:
            values = {**values, "reason": self._ts(values["reason"])}
        return self._ts(source).format(**values)

    def _set_status(self, lines):
        self._status = lines
        self.refresh()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.LanguageChange and hasattr(self, "status"):
            self.refresh()

    def convert(self):
        if self._future is not None:
            return
        command = DeepColorDocumentConvertCommand(self._target_bits())
        try:
            if not command.prepare(self.pages):
                raise ValueError("Nothing to convert")
        except DeepColorConversionRefused as refused:
            self._show_refusal(refused.issues)
            return
        except (ValueError, RuntimeError, MemoryError):
            logging.getLogger(__name__).exception("Bit depth conversion failed")
            self._set_status([("The document could not be converted.", {})])
            return
        self._command = command
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="bit-depth")
        self._future = self._executor.submit(command.prepare_pixels)
        self._set_status([("Preparing the conversion...", {})])
        self._timer.start(10)

    def _show_refusal(self, issues):
        if not issues:
            self._set_status([("The document could not be converted.", {})])
            return
        lines = [("These layers cannot be 16-bit yet:", {})]
        for issue in issues[:_NAMED_LAYERS]:
            values = {"layer": issue.layer_name, "reason": REASONS[issue.reason]}
            lines.append(("{layer}: {reason}", values))
        if len(issues) > _NAMED_LAYERS:
            lines.append(("and {count} more", {"count": len(issues) - _NAMED_LAYERS}))
        self._set_status(lines)

    def _complete_conversion(self):
        if self._future is None or not self._future.done():
            return
        self._timer.stop()
        bits = self._command.bits
        try:
            self._future.result()
            result = self.pages._book_history.execute(self._command)
        except (ValueError, RuntimeError, MemoryError):
            logging.getLogger(__name__).exception("Bit depth conversion failed")
            result = False
        finally:
            self._executor.shutdown(wait=False)
            self._executor = None
            self._future = None
            self._command = None
        if not result:
            self._set_status([("The document could not be converted.", {})])
            return
        self._set_status(
            [
                (
                    (
                        "Converted to 16-bit. Undo restores 8-bit."
                        if bits == 16
                        else "Converted to 8-bit. Undo restores 16-bit."
                    ),
                    {},
                )
            ]
        )
        self.converted.emit("rgba16" if bits == 16 else "rgba8")

    def _shutdown(self):
        if self._executor is not None:
            self._executor.shutdown(wait=False, cancel_futures=True)
