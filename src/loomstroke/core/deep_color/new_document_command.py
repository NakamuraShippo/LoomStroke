"""Create a deep colour document at the existing new-document history boundary."""

from __future__ import annotations

import time
from typing import Any

from PySide6.QtGui import QColor

from ..events import DocumentChangeEvent
from ..new_document_color_spec import NewDocumentColorSpec
from .buffer import DeepColorBuffer
from .pixels import DeepColorPixels, format_of_mode


class NewDeepColorDocumentCommand:
    """Creation clears history, as for every new document."""

    def __init__(
        self, width: int, height: int, dpi: int, background: QColor, color: NewDocumentColorSpec
    ):
        self.pixel_format = format_of_mode(color.mode_id)
        self.width, self.height, self.dpi = int(width), int(height), int(dpi)
        if min(self.width, self.height, self.dpi) < 1:
            raise ValueError("A document needs a positive size and resolution")
        self.background = QColor(background)

    def apply(self, canvas: Any) -> bool:
        if not callable(getattr(canvas, "suspend_doc_events", None)):
            raise ValueError("This canvas does not support deep colour creation")
        if canvas._in_transaction:
            raise ValueError("Finish the current operation before creating a document")
        # The engine is asked before the current document is touched.
        empty = DeepColorPixels.transparent(self.pixel_format, self.width, self.height)
        with canvas.suspend_doc_events():
            canvas.reset_document(
                width=self.width, height=self.height, dpi=self.dpi, background=self.background
            )
            for layer in canvas._layer_tree().flatten_layers():
                layer.deep_color = DeepColorBuffer(empty)
                layer.texture_version += 1
            canvas.channels().reset()
            canvas._invalidate_layer_cache()
            canvas._recompose()
        canvas._emit_doc_changed(
            DocumentChangeEvent(
                change_type="new_document",
                affected_area=(0, 0, self.width, self.height),
                layer_id=canvas._get_active_layer().id,
                source="canvas",
                timestamp=time.time(),
            )
        )
        return True
