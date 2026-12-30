"""Decode nested PSD groups, raw layer opacity, masks, and clipping."""

from __future__ import annotations

from pathlib import Path

import numpy as np
from PIL import Image

from .psd_document_data import PsdDocumentData
from .psd_layer_effects import (
    UsePsdMergedAppearance,
    read_psd_layer_styles,
    validate_psd_style_pixels,
)
from .psd_layer_node import PsdLayerNode
from .psd_levels import read_psd_levels
from .psd_point_text_reader import read_point_text
from .psd_shape_mask import read_shape_mask
from .psd_smart_object import MAX_SMART_OBJECT_DOCUMENT_BYTES, PsdSmartObjectReader
from .psd_smart_object_preview import SmartObjectValidationBudget
from .psd_solid_shape import read_solid_shape


class PsdDocumentReader:
    MAX_LAYERS = 2048
    MAX_DEPTH = 64
    MAX_PIXELS = 128_000_000

    def __init__(
        self,
        validate_image=None,
        *,
        shape_mask_size: tuple[int, int] | None = None,
        allow_levels: bool = True,
        smart_object_budget: SmartObjectValidationBudget | None = None,
        smart_object_depth: int = 0,
    ) -> None:
        self._validate = validate_image
        self._shape_mask_size = shape_mask_size
        self._allow_levels = allow_levels
        self._count = 0
        self._pixels = 0
        self._smart_object_budget = smart_object_budget
        self._smart_object_depth = smart_object_depth
        self._smart_objects: PsdSmartObjectReader | None = None

    def read(self, path: Path) -> PsdDocumentData:
        from psd_tools import PSDImage  # noqa: PLC0415

        return self.read_opened(path, PSDImage.open(path))

    def read_opened(self, path: Path, psd) -> PsdDocumentData:
        """Prepare a hierarchy from the same parsed source used by appearance fallback."""
        self._count, self._pixels = 0, 0
        self._check(path, psd.width, psd.height)
        self._width, self._height = psd.width, psd.height
        self._rgb8 = psd.color_mode.name == "RGB" and psd.depth == 8
        self._smart_objects = PsdSmartObjectReader(
            self._smart_object_budget or SmartObjectValidationBudget(),
            self._smart_object_depth,
            MAX_SMART_OBJECT_DOCUMENT_BYTES,
        )
        try:
            return PsdDocumentData(
                psd.width, psd.height, tuple(self._node(layer, path, 0) for layer in psd)
            )
        finally:
            self._smart_objects = None

    def _check(self, path: Path, width: int, height: int) -> None:
        if width <= 0 or height <= 0 or width * height > self.MAX_PIXELS:
            raise ValueError("PSD image dimensions exceed the import limit")
        if self._validate is not None:
            self._validate(path, width, height)

    def _consume_pixels(self, width: int, height: int) -> None:
        self._pixels += width * height
        if self._pixels > self.MAX_PIXELS:
            raise ValueError("PSD decoded layers exceed the import budget")

    def _consume_mask_pixels(self, source) -> None:
        """Charge the stored mask size before ``topil()`` decodes it."""
        width, height = max(0, int(source.width)), max(0, int(source.height))
        if width * height > self.MAX_PIXELS:
            raise ValueError("PSD layer mask exceeds the import limit")
        self._consume_pixels(width, height)

    def _node(self, layer, path: Path, depth: int) -> PsdLayerNode:
        self._count += 1
        if depth > self.MAX_DEPTH or self._count > self.MAX_LAYERS:
            raise ValueError("PSD hierarchy exceeds the import limit")
        blend = getattr(layer.blend_mode, "name", "NORMAL").lower()
        values = dict(
            name=layer.name,
            blend_mode=blend,
            opacity=layer.opacity / 255.0,
            visible=bool(layer.visible),
            clipping=bool(layer.clipping),
        )
        if layer.kind == "levels":
            self._consume_pixels(1, 1)
            return PsdLayerNode(
                **values,
                image=np.zeros((1, 1, 4), np.uint8),
                levels=read_psd_levels(layer, rgb8=self._rgb8 and self._allow_levels),
            )
        styles = read_psd_layer_styles(layer, rgb8=self._rgb8)
        if layer.is_group():
            return self._group(layer, path, depth, values, styles)
        width, height = max(1, layer.width), max(1, layer.height)
        self._check(path, width, height)
        self._consume_pixels(width, height)
        return self._leaf(layer, path, values, styles)

    def _group(self, layer, path: Path, depth: int, values, styles) -> PsdLayerNode:
        if layer.has_vector_mask():
            raise UsePsdMergedAppearance("The PSD group vector mask needs the stored composite")
        mask, enabled = None, True
        if layer.has_mask():
            source = layer.mask
            self._consume_pixels(self._width, self._height)
            self._consume_mask_pixels(source)
            mask, enabled = _raster_mask(source, (self._width, self._height), (0, 0))
        return PsdLayerNode(
            **values,
            group=True,
            mask=mask,
            mask_enabled=enabled,
            children=tuple(self._node(child, path, depth + 1) for child in layer),
            styles=styles or (),
        )

    @staticmethod
    def _composite_leaf(layer):
        opacity, visible = layer.opacity, layer.visible
        try:
            layer.opacity, layer.visible = 255, True
            return layer.composite(force=True)
        except ImportError as exc:
            if not layer.has_vector_mask():
                raise
            raise UsePsdMergedAppearance(
                "The PSD has vector masks that need the stored composite"
            ) from exc
        finally:
            layer.opacity, layer.visible = opacity, visible

    def _leaf(self, layer, path: Path, values, styles) -> PsdLayerNode:
        if self._rgb8 and styles == ():
            shape = read_solid_shape(layer, self._width, self._height)
            if shape is not None:
                mask, enabled = None, True
                if layer.has_mask():
                    source_size = self._width, self._height
                    mask_size = self._shape_mask_size or source_size
                    self._consume_pixels(*mask_size)
                    mask, enabled = read_shape_mask(layer, source_size, mask_size)
                # The existing PSD staging path requires an image for each leaf.
                return PsdLayerNode(
                    **values,
                    image=np.zeros((1, 1, 4), np.uint8),
                    shape=shape,
                    mask=mask,
                    mask_enabled=enabled,
                )
        image = layer.topil()
        validate_psd_style_pixels(styles, image)
        warnings = ()
        if image is None and styles:
            if any(style.enabled for style in styles):
                raise UsePsdMergedAppearance("The PSD has styled layers without stored pixels")
            styles = ()
        has_special = styles is None or layer.has_vector_mask() or image is None
        if has_special:
            image = self._composite_leaf(layer)
            warnings = ("PSD appearance was baked into raster pixels.",)
        if image is None:
            raise ValueError(f"PSD layer could not be rendered: {layer.name}")
        image = image.convert("RGBA")
        rgba = np.asarray(image).copy()
        smart_object = None
        if self._rgb8 and not has_special and styles == () and self._smart_objects is not None:
            smart_object, rgba = self._smart_objects.read(layer, path, rgba)
        mask_data, mask_enabled = None, True
        if layer.has_mask() and not has_special:
            self._consume_mask_pixels(layer.mask)
            mask_data, mask_enabled = _raster_mask(layer.mask, image.size, (layer.left, layer.top))
        return PsdLayerNode(
            **values,
            image=rgba,
            offset=(layer.left, layer.top),
            mask=mask_data,
            mask_enabled=mask_enabled,
            warnings=warnings,
            styles=styles or (),
            smart_object=smart_object,
            text=(
                read_point_text(layer)
                if self._rgb8 and not has_special and mask_data is None
                else None
            ),
        )


def _raster_mask(source, size, origin):
    mask = Image.new("L", size, source.background_color)
    pixels = source.topil()
    if pixels is None:
        if source.background_color >= 255:
            return None, True  # An empty, fully revealing mask has no effect.
        return np.asarray(mask).copy(), not source.disabled
    mask.paste(pixels, (source.left - origin[0], source.top - origin[1]))
    return np.asarray(mask).copy(), not source.disabled
