"""Keep the pages of a deep colour document in the mode of the document."""

from __future__ import annotations

from typing import Any

import numpy as np

from .buffer import DeepColorBuffer
from .pixels import DeepColorPixels


def _live_pixels(canvas: Any) -> Any:
    return next(
        (
            layer.deep_color
            for layer in canvas._layer_tree().flatten_layers()
            if getattr(layer, "deep_color", None) is not None
        ),
        None,
    )


class DeepColorPagePixels:
    @staticmethod
    def copied(pixels: DeepColorPixels | None, *, blank: bool) -> DeepColorPixels | None:
        """The pixels of a duplicated layer; a blank copy keeps only format and size."""
        if pixels is None or not blank:
            return pixels  # Immutable, so the copy may share it.
        return DeepColorPixels.transparent(pixels.pixel_format, pixels.width, pixels.height)

    @staticmethod
    def initialize_layer(canvas: Any, layer: Any) -> None:
        """Give a new, transparent raster layer of a deep colour document its pixels."""
        live = _live_pixels(canvas)
        if live is None or layer.layer_type != "raster" or layer.image is None:
            return
        layer.deep_color = DeepColorBuffer(
            DeepColorPixels.transparent(
                live.pixel_format, layer.image.width(), layer.image.height()
            )
        )

    @staticmethod
    def initialize(canvas: Any, page: Any) -> None:
        """Give the raster layers of a new page transparent pixels of the document's format."""
        live = _live_pixels(canvas)
        if live is None:
            return
        stack = list(page.layers)
        while stack:
            layer = stack.pop()
            stack.extend(layer.children)
            if layer.layer_type != "raster" or layer.deep_color is not None:
                continue
            if np.any(layer.image):
                raise ValueError("A page with 8-bit content cannot join a 16-bit document yet")
            height, width = layer.image.shape[:2]
            layer.deep_color = DeepColorPixels.transparent(live.pixel_format, width, height)
