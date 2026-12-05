"""Identify visible native CMYK fills with mismatched settings and stored coverage."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from typing import Any

import numpy as np

from ..core.appearance import AppearanceLayerMetadataCodec, FillRenderer


def _visible_rasters(layers: Sequence[Any]) -> Iterator[Any]:
    for layer in layers:
        if not layer.visible or layer.opacity <= 0:
            continue
        mask = getattr(layer, "layer_mask_image", None)
        if mask is not None and layer.mask_enabled and not np.any(mask[..., 3]):
            continue
        if layer.layer_type == "group":
            yield from _visible_rasters(layer.children)
        elif layer.layer_type == "raster":
            yield layer


def empty_native_fill_names(page: Any) -> list[str]:
    """Report unexpected empty native coverage, including fills saved by older versions."""
    codec = AppearanceLayerMetadataCodec()
    renderer = FillRenderer()
    names = []
    for layer in _visible_rasters(getattr(page, "layers", ())):
        native = layer.native_cmyk
        if native is None:
            continue
        spec = codec.read_fill(layer.metadata)
        if spec is None or np.any(native.alpha):
            continue
        height, width = native.alpha.shape
        if renderer.has_coverage(spec, width, height):
            names.append(layer.name)
    return names
