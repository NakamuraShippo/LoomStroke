"""Pick the eraser's tip from the pen's brushes, or the round tip."""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import QSize, Signal
from PySide6.QtGui import QIcon, QPixmap, QShowEvent
from PySide6.QtWidgets import QComboBox, QGridLayout, QLabel, QWidget

from .eraser_tip_source import EraserTip, pen_tips


def _ts(text: str) -> str:
    from loomstroke.ui.translations import translated_literal_domain  # noqa: PLC0415

    return translated_literal_domain("BasicEraser", text, use_fallback=True)


class EraserTipPicker(QWidget):
    # The id of the pen's swatch, or "" for the round tip.
    tip_selected = Signal(str)

    def __init__(
        self,
        selected: str = "",
        *,
        tips: Callable[[], list[EraserTip]] = pen_tips,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._tips = tips
        layout = QGridLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        self.label = QLabel(_ts("Brush Tip"), self)
        self.combo = QComboBox(self)
        self.combo.setIconSize(QSize(28, 28))
        layout.addWidget(self.label, 0, 0)
        layout.addWidget(self.combo, 0, 1)
        self.refresh(selected)
        self.combo.currentIndexChanged.connect(self._selected)

    def refresh(self, selected: str | None = None) -> None:
        """Read the pen's list again: a brush added there shows up here."""
        if selected is None:
            selected = self.combo.currentData() or ""
        previous = self.combo.blockSignals(True)
        try:
            self.combo.clear()
            self.combo.addItem(_ts("Round"), "")
            for tip in self._tips():
                self.combo.addItem(QIcon(QPixmap(str(tip.path))), tip.label, tip.id)
            self.combo.setCurrentIndex(max(0, self.combo.findData(selected)))
        finally:
            self.combo.blockSignals(previous)

    def showEvent(self, event: QShowEvent) -> None:  # noqa: N802 - Qt override
        self.refresh()
        super().showEvent(event)

    def _selected(self, _index: int) -> None:
        self.tip_selected.emit(self.combo.currentData() or "")
