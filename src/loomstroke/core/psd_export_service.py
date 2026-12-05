"""Capture PSD export pixels and hierarchy without altering live layers."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import numpy as np
from PIL import Image
from PySide6.QtGui import QImage, QPainter, QTransform

from loomstroke.io.export_color_policy import ExportColorPolicy
from loomstroke.io.psd_document_data import PsdDocumentData
from loomstroke.io.psd_document_writer import PsdDocumentWriter
from loomstroke.io.psd_layer_effects import UsePsdMergedAppearance, validate_psd_style_pixels
from loomstroke.io.psd_layer_node import PsdLayerNode
from loomstroke.io.psd_layer_style_writer import SHADOW_KINDS, STYLE_EXPORT_ERROR, STYLE_KEYS
from loomstroke.io.psd_levels import PsdLevels

from .appearance.live_styles import layer_styles
from .command_layer_access import _canvas_dpi
from .commands import _layer_transform
from .filters import FILTER_LAYER_TYPE
from .mask_coverage import mask_coverage_array
from .psd_shape_conversion import capture_solid_shape
from .psd_smart_object_metadata import (
    get_smart_object,
    has_smart_object,
    smart_object_cache_matches,
)
from .psd_text_export import capture_point_text


class PsdExportService:
    @classmethod
    def export(
        cls, canvas, path: Path, *, render_composite: Callable[[], np.ndarray] | None = None
    ) -> None:
        width, height = canvas.get_canvas_size()
        roots = list(canvas._layers)
        nodes = tuple(cls._node(canvas, layer, width, height) for layer in roots)
        if not nodes:
            raise ValueError("No layers to export.")
        merged = None
        if any(cls._needs_rendered_preview(node) for node in nodes):
            if render_composite is None:
                raise ValueError("PSD export requires the merged appearance of layer effects.")
            merged = render_composite()
        profile = getattr(getattr(canvas, "color_profile", None), "data", None)
        icc_profile = (
            ExportColorPolicy().resolve("embed", document_profile=bytes(profile)).icc_bytes
            if isinstance(profile, (bytes, bytearray)) and profile
            else None
        )
        document = PsdDocumentData(
            width, height, nodes, dpi=_canvas_dpi(canvas), icc_profile=icc_profile
        )
        PsdDocumentWriter.write(path, document, merged_rgba=merged)

    @classmethod
    def _needs_rendered_preview(cls, node: PsdLayerNode) -> bool:
        return node.visible and (
            node.levels is not None
            or node.smart_object is not None
            or any(style.enabled for style in node.styles)
            or any(cls._needs_rendered_preview(child) for child in node.children)
        )

    @classmethod
    def _node(cls, canvas, layer, width, height) -> PsdLayerNode:
        values = dict(
            name=layer.name,
            opacity=layer.opacity,
            visible=layer.visible,
            blend_mode=layer.blend_mode.value,
            clipping=layer.clipping,
            styles=cls._styles(layer),
        )
        if has_smart_object(layer):
            return cls._smart_object_node(layer, values)
        if layer.layer_type == "group":
            return PsdLayerNode(
                **values,
                group=True,
                mask=cls._mask(layer.layer_mask),
                mask_enabled=layer.mask_enabled,
                children=tuple(cls._node(canvas, child, width, height) for child in layer.children),
            )
        if layer.layer_type == FILTER_LAYER_TYPE and layer.filter_type == "levels":
            return cls._levels_node(canvas, layer, values)
        if layer.layer_type in {FILTER_LAYER_TYPE, "filter", "ai_effect"}:
            raise ValueError(
                "PSD export cannot preserve this filter layer. Export a flattened image instead."
            )
        image = (
            canvas._rasterize_vector_layer(layer) if layer.layer_type == "vector" else layer.image
        )
        if image is None or layer.layer_type == "3d":
            raise ValueError("A layer could not be rendered for PSD export.")
        transform = _layer_transform(layer).to_affine()
        has_linear_transform = any(
            abs(value) > 1e-9
            for value in (transform.b, transform.c, transform.a - 1, transform.d - 1)
        )
        offset = round(transform.tx), round(transform.ty)
        if layer.layer_type == "vector" and not has_linear_transform:
            vector = cls._editable_vector_node(canvas, layer, width, height, image, offset, values)
            if vector is not None:
                return vector
        if has_linear_transform:
            output = QImage(width, height, QImage.Format.Format_ARGB32_Premultiplied)
            output.fill(0)
            painter = QPainter(output)
            painter.setTransform(
                QTransform(
                    transform.a, transform.c, transform.b, transform.d, transform.tx, transform.ty
                )
            )
            painter.drawImage(0, 0, image)
            painter.end()
            image, offset = output, (0, 0)
            if layer.layer_mask is not None and layer.mask_enabled:
                raise ValueError("PSD export cannot preserve a transformed layer mask.")
        rgba = cls._array(image)
        if values["styles"]:
            try:
                validate_psd_style_pixels(values["styles"], Image.fromarray(rgba))
            except UsePsdMergedAppearance as error:
                raise ValueError(STYLE_EXPORT_ERROR) from error
        return PsdLayerNode(
            **values,
            image=rgba,
            offset=offset,
            mask=cls._mask(layer.layer_mask),
            mask_enabled=layer.mask_enabled,
        )

    @classmethod
    def _smart_object_node(cls, layer, values) -> PsdLayerNode:
        smart_object = get_smart_object(layer)
        if (
            smart_object is None
            or values["styles"]
            or not smart_object_cache_matches(layer, smart_object)
        ):
            raise ValueError("PSD export cannot preserve this edited smart object.")
        return PsdLayerNode(
            **values,
            image=cls._array(layer.image),
            offset=smart_object.origin,
            smart_object=smart_object,
        )

    @staticmethod
    def _levels_node(canvas, layer, values) -> PsdLayerNode:
        if (
            canvas.native_cmyk().profile() is not None
            or values["opacity"] != 1.0
            or values["blend_mode"] != "normal"
            or values["clipping"]
            or layer.layer_mask is not None
            or layer.filter_mask is not None
        ):
            raise ValueError("PSD export cannot preserve this Levels adjustment.")
        return PsdLayerNode(**values, levels=PsdLevels.from_params(layer.filter_params))

    @classmethod
    def _editable_vector_node(cls, canvas, layer, width, height, image, offset, values):
        rgba = cls._array(image)
        text = capture_point_text(canvas, layer, rgba, offset)
        if text is not None:
            spec, pixels, text_offset = text
            return PsdLayerNode(**values, image=pixels, offset=text_offset, text=spec)
        shape = capture_solid_shape(canvas, layer, width, height, offset)
        if shape is not None:
            return PsdLayerNode(
                **values,
                image=rgba,
                offset=offset,
                shape=shape,
                mask=cls._mask(layer.layer_mask),
                mask_enabled=layer.mask_enabled,
                mask_offset=(0, 0),
            )
        return None

    @staticmethod
    def _styles(layer):
        stack = layer_styles(layer)
        if stack.is_empty:
            return ()
        transform = _layer_transform(layer).to_affine()
        layer_supported = (
            layer.layer_type in {"raster", "group"}
            and layer.blend_mode.value == "normal"
            and layer.layer_mask is None
            and not layer.clipping
            and all(
                abs(value) <= 1e-9
                for value in (
                    transform.b,
                    transform.c,
                    transform.a - 1,
                    transform.d - 1,
                    transform.tx - round(transform.tx),
                    transform.ty - round(transform.ty),
                )
            )
            and (layer.layer_type != "group" or (transform.tx == 0 and transform.ty == 0))
        )
        active = stack.enabled()
        active_kinds = {style.kind for style in active}
        if active and (
            not layer_supported
            or len(active_kinds) != len(active)
            or not active_kinds.issubset(STYLE_KEYS)
            or (active_kinds.intersection(SHADOW_KINDS | {"stroke"}) and layer.opacity != 1.0)
            or (
                layer.layer_type == "group"
                and active_kinds.intersection({"stroke", "inner_shadow"})
            )
        ):
            raise ValueError(STYLE_EXPORT_ERROR)
        if not layer_supported:
            return ()
        result = list(active)
        for style in stack.styles:
            if not style.enabled and style.kind in STYLE_KEYS and style.kind not in active_kinds:
                result.append(style)
                active_kinds.add(style.kind)
        return tuple(result)

    @staticmethod
    def _mask(mask: QImage | None) -> np.ndarray | None:
        return mask_coverage_array(mask) if mask is not None else None

    @staticmethod
    def _array(image: QImage) -> np.ndarray:
        converted = image.convertToFormat(QImage.Format.Format_RGBA8888)
        width, height = converted.width(), converted.height()
        return (
            np.frombuffer(converted.constBits(), np.uint8)
            .reshape(height, converted.bytesPerLine())[:, : width * 4]
            .reshape(height, width, 4)
            .copy()
        )
