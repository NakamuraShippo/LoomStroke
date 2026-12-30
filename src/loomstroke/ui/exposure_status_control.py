"""The exposure slider in the status bar, shown while a 32-bit document is open (Step 5-9b)."""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import QEvent, Qt, QTimer
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import QHBoxLayout, QLabel, QSizePolicy, QSlider, QToolButton, QWidget

from loomstroke.core.deep_color.edit_guard import is_view_only_document
from loomstroke.core.deep_color.view_exposure import (
    MAX_STOPS,
    MIN_STOPS,
    set_view_exposure,
    view_exposure,
)
from loomstroke.core.events import Events
from loomstroke.ui.translations import translate_with_fallback

LABEL = "Exposure"
RESET = "Reset to 0"
TOOLTIP = "Changes only how bright the image is shown, in stops. The image itself stays the same."
NO_GPU_MESSAGE = "The exposure cannot be changed because the GPU display is not in use."

_STEPS_PER_STOP = 10
_SLIDER_WIDTH_PX = 180
# The navigator follows at most this often while the slider moves.
_NAVIGATOR_INTERVAL_MS = 100


class ExposureStatusControl(QWidget):
    """Label, slider, value and reset button. Changes the display only, never the document."""

    def __init__(self, window: Any) -> None:
        bar = window.statusBar()
        super().__init__(bar)
        self.setObjectName("exposureStatusControl")
        self._window = window
        self._handlers: tuple[tuple[str, Any], ...] = ()
        self._label = QLabel(self)
        self.slider = QSlider(Qt.Orientation.Horizontal, self)
        self.slider.setObjectName("exposureSlider")
        self.slider.setRange(round(MIN_STOPS * _STEPS_PER_STOP), round(MAX_STOPS * _STEPS_PER_STOP))
        self.slider.setSingleStep(1)
        self.slider.setPageStep(_STEPS_PER_STOP)
        self.slider.setFixedWidth(_SLIDER_WIDTH_PX)
        self.value = QLabel(self)
        self.value.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.value.setMinimumWidth(self.value.fontMetrics().horizontalAdvance("+10.0 EV") + 4)
        self.reset = QToolButton(self)
        self.reset.setObjectName("exposureReset")
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        for widget in (self._label, self.slider, self.value, self.reset):
            row.addWidget(widget)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Preferred)
        self._navigator = QTimer(self)
        self._navigator.setSingleShot(True)
        self._navigator.setInterval(_NAVIGATOR_INTERVAL_MS)
        self._navigator.timeout.connect(self._refresh_navigator)
        self.slider.valueChanged.connect(self._changed)
        self.reset.clicked.connect(lambda: self.slider.setValue(0))
        self._retranslate()
        self._show_value(0.0)
        bar.addPermanentWidget(self)
        self.hide()

    def follow(self, event_bus: Any) -> None:
        """Show, hide and set the control whenever another document is open."""
        subscribe = getattr(event_bus, "on", None)
        if not callable(subscribe):
            return
        # The bus keeps weak references: the bound methods are owned here.
        self._handlers = (
            (Events.DOC_LOADED, self._document_changed),
            (Events.DOC_CREATED, self._document_changed),
            (Events.DOC_CLOSED, self._document_closed),
        )
        for event, handler in self._handlers:
            subscribe(event, handler)
        self.sync()

    def sync(self) -> None:
        canvas = self._canvas()
        stops = view_exposure(canvas)
        self._set_slider(stops)
        self.setVisible(is_view_only_document(canvas))

    def _canvas(self) -> Any:
        return getattr(getattr(self._window, "host", None), "canvas", None)

    def _document_changed(self, _payload: Any = None) -> None:
        self.sync()

    def _document_closed(self, _payload: Any = None) -> None:
        self._set_slider(0.0)
        self.hide()

    def _set_slider(self, stops: float) -> None:
        self.slider.blockSignals(True)
        self.slider.setValue(round(stops * _STEPS_PER_STOP))
        self.slider.blockSignals(False)
        self._show_value(stops)

    def _changed(self, position: int) -> None:
        view: Any = getattr(self._window, "canvas", None)
        if not getattr(view, "native_surface_active", False):
            # The bitmap display draws the 8-bit copy, which holds nothing above white.
            self._set_slider(view_exposure(self._canvas()))
            self._window.statusBar().showMessage(_text(NO_GPU_MESSAGE), 5000)
            return
        self._show_value(set_view_exposure(self._canvas(), position / _STEPS_PER_STOP))
        view.update()
        if not self._navigator.isActive():
            self._navigator.start()

    def _refresh_navigator(self) -> None:
        self._window._on_canvas_composited_changed(QPixmap())  # noqa: SLF001

    def _show_value(self, stops: float) -> None:
        self.value.setText(f"{stops:+.1f} EV" if round(stops, 1) else "0.0 EV")
        self.reset.setEnabled(bool(round(stops, 1)))

    def _retranslate(self) -> None:
        self._label.setText(_text(LABEL))
        self.reset.setText(_text(RESET))
        self.slider.setAccessibleName(_text(LABEL))
        for widget in (self._label, self.slider, self.value):
            widget.setToolTip(_text(TOOLTIP))

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802
        if event.type() == QEvent.Type.LanguageChange:
            self._retranslate()
        super().changeEvent(event)


def _text(source: str) -> str:
    return translate_with_fallback("NewDocumentColor", source)


def install_exposure_status_control(window: Any) -> None:
    if not callable(getattr(window, "statusBar", None)):
        return
    control = ExposureStatusControl(window)
    window._exposure_status_control = control
    control.follow(getattr(window, "_event_bus", None))
