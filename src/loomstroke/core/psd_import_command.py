"""Append a fully prepared PSD hierarchy as one reversible tree operation."""

from __future__ import annotations

import uuid

import numpy as np
from PySide6.QtGui import QImage

from loomstroke.io.psd_layer_node import PsdLayerNode

from .appearance import AppearanceLayerMetadataCodec, LayerStyleStack
from .canvas_layer_model import _Layer
from .clip_balloon_import import apply_imported_balloon
from .commands import AddLayerCommand, BlendMode
from .filters import FILTER_LAYER_TYPE
from .psd_shape_conversion import apply_imported_solid_shape
from .psd_smart_object_metadata import encode_smart_object
from .psd_text_import import PsdTextFonts, apply_imported_point_text


class ClipTextNeedsComposite(ValueError):
    """A CLIP file supplied editable text without its raster cache or font."""


class PsdImportCommand(AddLayerCommand):
    def __init__(
        self,
        document,
        *,
        adjustment_group_name: str | None = None,
        description: str = "PSD Import",
    ) -> None:
        super().__init__(description)
        fonts = PsdTextFonts()
        nodes = document.layers
        if adjustment_group_name is not None and self._contains_levels(nodes):
            # Adjustment layers from another document must not change the
            # existing content below the imported hierarchy.
            nodes = (PsdLayerNode(adjustment_group_name, group=True, children=nodes),)
        self.layers = [self._layer(node, fonts=fonts) for node in nodes]
        self.before = None
        self.active_before = None

    @classmethod
    def _contains_levels(cls, nodes: tuple[PsdLayerNode, ...]) -> bool:
        return any(node.levels is not None or cls._contains_levels(node.children) for node in nodes)

    @classmethod
    def _layer(cls, node, parent_id=None, *, fonts):
        layer = _Layer(
            id=f"layer-{uuid.uuid4().hex}",
            name=node.name,
            layer_type="group" if node.group else "raster",
            opacity=node.opacity,
            visible=node.visible,
            blend_mode=BlendMode(node.blend_mode),
            offset_x=node.offset[0],
            offset_y=node.offset[1],
            parent_id=parent_id,
            clipping=node.clipping,
            locked=node.locked,
            alpha_lock=node.alpha_lock,
        )
        if node.image is not None:
            rgba = np.ascontiguousarray(node.image, dtype=np.uint8)
            height, width = rgba.shape[:2]
            layer.image = (
                QImage(rgba.data, width, height, width * 4, QImage.Format.Format_RGBA8888)
                .copy()
                .convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
            )
        if node.mask is not None:
            mask = np.ascontiguousarray(node.mask, dtype=np.uint8)
            height, width = mask.shape
            layer.layer_mask = QImage(
                mask.data, width, height, width, QImage.Format.Format_Grayscale8
            ).copy()
            layer.mask_enabled = node.mask_enabled
        if node.styles:
            codec = AppearanceLayerMetadataCodec()
            layer.metadata = {
                codec.NAMESPACE: codec.payload_with_styles(None, LayerStyleStack(node.styles))
            }
        if node.clip_oval_balloon is not None:
            if not apply_imported_balloon(layer, node.clip_oval_balloon, node.text, fonts):
                raise ClipTextNeedsComposite("The CLIP balloon could not be converted")
            return layer
        if node.text is not None:
            apply_imported_point_text(layer, node.text, fonts, align_clip_text=node.clip_point_text)
            if node.clip_point_text and layer.image is None:
                raise ClipTextNeedsComposite("The CLIP text font could not be resolved")
        if node.shape is not None:
            apply_imported_solid_shape(layer, node.shape)
        if node.levels is not None:
            layer.layer_type = FILTER_LAYER_TYPE
            layer.filter_type = "levels"
            layer.filter_params = node.levels.to_params()
        if node.smart_object is not None:
            assert layer.image is not None
            layer.metadata = encode_smart_object(layer.metadata, node.smart_object, layer.image)
            layer.locked = True
        layer.children = [cls._layer(child, layer.id, fonts=fonts) for child in node.children]
        return layer

    @property
    def created_ids(self):
        def walk(layers):
            return [
                identifier for layer in layers for identifier in [layer.id, *walk(layer.children)]
            ]

        return walk(self.layers)

    def apply(self, canvas) -> bool:
        if not self.layers:
            return False
        if self.before is None:
            self.before = list(canvas._layers)
            self.active_before = canvas.current_layer().id
        self._replace_layers(canvas, [*self.before, *self.layers])
        canvas.set_active_layer(self.created_ids[-1])
        return True

    def revert(self, canvas) -> bool:
        self._replace_layers(canvas, self.before)
        if self.active_before:
            canvas.set_active_layer(self.active_before)
        return True

    @staticmethod
    def _replace_layers(canvas, layers) -> None:
        replace = getattr(canvas, "_replace_layers_for_history", None)
        if not callable(replace):
            replace = canvas.replace_layers
        replace(layers)
