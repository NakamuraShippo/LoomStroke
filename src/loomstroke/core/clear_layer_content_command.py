"""Clear a raster or vector layer without replacing its identity or metadata."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtGui import QImage

from .command_types import Command
from .commands_layer_lookup import find_layer


class ClearLayerContentCommand(Command):
    def __init__(self, layer: Any) -> None:
        super().__init__()
        self.layer_id = layer.id
        self._is_vector = layer.layer_type == "vector"
        self._before_objects = deepcopy(layer.vector_objects) if self._is_vector else None
        self._before_image = QImage(layer.image) if not self._is_vector else None
        self._cleared_image: QImage | None = None
        if self._before_image is not None:
            image = self._before_image
            fmt = image.format() if image.hasAlphaChannel() else QImage.Format.Format_ARGB32
            self._cleared_image = QImage(image.size(), fmt)
            self._cleared_image.setDevicePixelRatio(image.devicePixelRatio())
            self._cleared_image.setColorSpace(image.colorSpace())
            self._cleared_image.fill(Qt.GlobalColor.transparent)

    @property
    def retained_bytes(self) -> int:
        return sum(
            image.sizeInBytes()
            for image in (self._before_image, self._cleared_image)
            if image is not None
        )

    def apply(self, canvas: Any) -> bool:
        layer = self._target(canvas)
        if layer is None or layer.locked or layer.alpha_lock:
            return False
        if self._is_vector:
            if not layer.vector_objects:
                return False
            self._replace_vectors(canvas, layer, [])
            selection = getattr(canvas, "_vector_selection", None)
            if selection is not None and (
                not isinstance(selection, Mapping) or selection.get("layer_id") in (None, layer.id)
            ):
                canvas._vector_selection = None
            if getattr(canvas, "_vector_preview_layer_id", None) == layer.id:
                canvas._vector_preview = None
                canvas._vector_preview_layer_id = None
        else:
            cleared = self._cleared_image
            if cleared is None or cleared.isNull() or layer.image == cleared:
                return False
            layer.image = QImage(cleared)
        self._executed = True
        self._changed(canvas, layer)
        return True

    def revert(self, canvas: Any) -> bool:
        layer = self._target(canvas)
        if not self._executed or layer is None:
            return False
        if self._before_objects is not None:
            self._replace_vectors(canvas, layer, deepcopy(self._before_objects))
        elif self._before_image is not None:
            layer.image = QImage(self._before_image)
        self._executed = False
        self._changed(canvas, layer)
        return True

    def _target(self, canvas: Any) -> Any | None:
        layer = find_layer(canvas, self.layer_id)
        if layer is None or (layer.layer_type == "vector") != self._is_vector:
            return None
        if getattr(layer, "native_cmyk", None) is not None:
            return None
        return layer

    @staticmethod
    def _replace_vectors(canvas: Any, layer: Any, objects: list[Any]) -> None:
        for obj in layer.vector_objects:
            canvas._qpath_cache.pop(id(obj), None)
        layer.vector_objects = objects

    @staticmethod
    def _changed(canvas: Any, layer: Any) -> None:
        layer.texture_version += 1
        canvas._invalidate_layer_cache()
