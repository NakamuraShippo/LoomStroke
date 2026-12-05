"""Prepare the original layer area used by the liquify stroke worker."""

from dataclasses import replace
from typing import Any

from PySide6.QtCore import QRect

from loomstroke.core.command_types import SelectionRect

from .selection_layer_preview import SelectionLayerFrame, SelectionLayerPreview

# Retain the original import path for the liquify frame and its additive composition.
LiquifyLayerFrame = SelectionLayerFrame


class LiquifyLayerPreview(SelectionLayerPreview):
    def __init__(
        self, original: SelectionLayerFrame, canvas: Any, bounds: SelectionRect, whole: bool
    ):
        super().__init__(original)
        self.base = replace(original)
        if not whole:
            # Expand only the private backing image just as the selection command does.
            expand = getattr(canvas, "_ensure_layer_image_bounds", None)
            if callable(expand):
                expand(self.base, QRect(*bounds))
