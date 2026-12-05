"""Additional layer references for NovelAI V5."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFormLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from .model_features import OUTFIT_PREFERENCE_TYPES, PRECISE_REFERENCE_TYPES


@dataclass
class _ReferenceRow:
    widget: QWidget
    layer: QComboBox
    reference_type: QComboBox
    strength: QDoubleSpinBox
    same_outfit: QCheckBox
    strength_label: QLabel
    remove: QPushButton


class PreciseReferencesWidget(QWidget):
    """Combine more layers with the primary Precise Reference."""

    changed = Signal()

    def __init__(self, translate: Callable[[str], str], parent: QWidget) -> None:
        super().__init__(parent)
        self._tr = translate
        self._layers: list[tuple[str, str]] = []
        self._rows: list[_ReferenceRow] = []
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self.add_button = QPushButton(self)
        self.add_button.clicked.connect(self._add_row)
        self._layout.addWidget(self.add_button)
        self.retranslate()

    def set_layers(self, layers: list[tuple[str, str]]) -> None:
        if layers == self._layers:
            return
        self._layers = layers
        for row in self._rows:
            self._populate_layers(row.layer)

    def _populate_layers(self, combo: QComboBox) -> None:
        selected = combo.currentData()
        combo.clear()
        combo.addItem(self._tr("Nothing"))
        for name, layer_id in self._layers:
            combo.addItem(name, layer_id)
        combo.setCurrentIndex(max(0, combo.findData(selected)))

    def _add_row(self) -> None:
        widget = QWidget(self)
        form = QFormLayout(widget)
        layer = QComboBox(widget)
        layer.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self._populate_layers(layer)
        layer.currentIndexChanged.connect(self.changed)
        reference_type = QComboBox(widget)
        reference_type.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        for label, value in PRECISE_REFERENCE_TYPES:
            reference_type.addItem(self._tr(label), value)
        strength = QDoubleSpinBox(widget)
        strength.setRange(0, 5)
        strength.setValue(1)
        strength.setSingleStep(0.05)
        strength_label = QLabel(widget)
        same_outfit = QCheckBox(widget)
        reference_type.currentIndexChanged.connect(
            lambda: same_outfit.setVisible(reference_type.currentData() in OUTFIT_PREFERENCE_TYPES)
        )
        remove = QPushButton(widget)
        row = _ReferenceRow(
            widget, layer, reference_type, strength, same_outfit, strength_label, remove
        )
        remove.clicked.connect(lambda: self._remove_row(row))
        form.addRow(layer)
        form.addRow(reference_type)
        form.addRow(strength_label, strength)
        form.addRow(same_outfit)
        form.addRow(remove)
        self._layout.insertWidget(len(self._rows), widget)
        self._rows.append(row)
        self._translate_row(row)

    def _remove_row(self, row: _ReferenceRow) -> None:
        self._rows.remove(row)
        self._layout.removeWidget(row.widget)
        row.widget.hide()
        row.widget.deleteLater()
        self.changed.emit()

    def values(self) -> list[dict[str, str | float | bool]]:
        return [
            {
                "layer_id": row.layer.currentData(),
                "type": row.reference_type.currentData(),
                "strength": row.strength.value(),
                "same_outfit": row.same_outfit.isChecked(),
            }
            for row in self._rows
            if row.layer.currentData()
        ]

    def retranslate(self) -> None:
        self.add_button.setText(self._tr("Add precise reference"))
        for row in self._rows:
            self._translate_row(row)

    def _translate_row(self, row: _ReferenceRow) -> None:
        row.layer.setItemText(0, self._tr("Nothing"))
        for index, (label, _value) in enumerate(PRECISE_REFERENCE_TYPES):
            row.reference_type.setItemText(index, self._tr(label))
        row.strength_label.setText(self._tr("Reference strength"))
        row.same_outfit.setText(self._tr("Prefer same outfit"))
        row.remove.setText(self._tr("Remove"))
