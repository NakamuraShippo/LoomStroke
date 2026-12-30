"""Composite the layers of a deep colour document with the engine (Step 5-5c).

The steps and their order are those of `canvas_merge_plan`, which the 8-bit merges and the
wgpu compositor follow: a group composites its children on a transparent layer and blends
that; a clipping run draws its base and the layers clipped to it on a transparent layer,
then blends it once with the base's blend mode; Flatten starts from the paper. The colour
arithmetic is the engine's 16-bit blending (`TileLayer.blend`, Step 5-5a).

A layer moved by whole pixels is drawn where it lies (Step 5-7c). What a deep colour document
cannot hold yet (a mask, an effect, a scaled or turned layer, vector objects) is not
composited: `DeepColorCompositeUnsupported` says so, and the caller refuses the operation.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import numpy as np
from PySide6.QtGui import QColor

from loomstroke.engine.tiles import new_tile_layer, tile_size

from ..canvas_blend_service import CanvasBlendService
from ..canvas_layer_query_service import CanvasLayerQueryService
from .pixels import DeepColorPixels
from .placement import lies_on_page, page_view


class DeepColorCompositeUnsupported(ValueError):
    """A layer holds something the 16-bit composite does not draw yet."""


def composite(canvas: Any, layers: Sequence[Any], *, paper: QColor | None) -> DeepColorPixels:
    """The visible content of `layers` (one sibling list) on transparency, or on `paper`."""
    pixel_format = _pixel_format(layers)
    size = (int(canvas._width), int(canvas._height))
    target = new_tile_layer(pixel_format, *size)
    if paper is not None and paper.alpha() > 0:
        _fill(target, paper, size)
    _run(_visible(layers), target, pixel_format, size)
    return DeepColorPixels(pixel_format, target.width, target.height, target.snapshot())


def _pixel_format(layers: Sequence[Any]) -> Any:
    pending = list(layers)
    while pending:
        layer = pending.pop()
        deep = getattr(layer, "deep_color", None)
        if deep is not None:
            return deep.pixel_format
        pending.extend(getattr(layer, "children", None) or ())
    raise DeepColorCompositeUnsupported("No 16-bit layer to composite")


def _visible(layers: Sequence[Any]) -> list[Any]:
    return [layer for _, layer in CanvasLayerQueryService.collect_visible_content_layers(layers)]


def _fill(target: Any, paper: QColor, size: tuple[int, int]) -> None:
    alpha = paper.alpha() * 257
    colour = [round(value * 257 * alpha / 65535) for value in paper.getRgb()[:3]]
    pixel = np.array([*colour, alpha], np.uint16)
    width, height = size
    step = tile_size()
    for top in range(0, height, step):
        rows = min(step, height - top)
        band = np.broadcast_to(pixel, (rows, width, 4))
        target.write(0, top, width, rows, np.ascontiguousarray(band).view(np.uint8))


def blend_mode_name(layer: Any) -> str:
    """The engine's name of the blend mode of `layer`."""
    return str(CanvasBlendService.normalize_blend_mode(layer.blend_mode).value)


def _run(visible: list[Any], target: Any, pixel_format: Any, size: tuple[int, int]) -> None:
    start = 0
    while start < len(visible):
        layer = visible[start]
        end = start + 1
        while end < len(visible) and visible[end].clipping:
            end += 1
        base = _content(layer, pixel_format, size)
        if end == start + 1:
            if base is not None:
                target.blend(base, blend_mode_name(layer), float(layer.opacity))
        else:
            together = new_tile_layer(pixel_format, *size)
            if base is not None:
                together.blend(base, blend_mode_name(layer), float(layer.opacity))
            for clipped in visible[start + 1 : end]:
                content = _content(clipped, pixel_format, size)
                if content is not None:
                    together.blend(
                        content, blend_mode_name(clipped), float(clipped.opacity), clip=True
                    )
            target.blend(together, blend_mode_name(layer), 1.0)
        start = end


def _content(layer: Any, pixel_format: Any, size: tuple[int, int]) -> Any | None:
    """The engine layer that `layer` contributes before blending, or None."""
    if not layer.visible:
        return None
    mask = getattr(layer, "layer_mask", None)
    if mask is not None and not mask.isNull() and getattr(layer, "mask_enabled", True):
        raise DeepColorCompositeUnsupported("A layer mask is not composited in 16 bits yet")
    if layer.layer_type == "group":
        children = _visible(layer.children)
        if not children:
            return None
        group = new_tile_layer(pixel_format, *size)
        _run(children, group, pixel_format, size)
        return group
    return raster_tiles(layer, size)


def raster_tiles(layer: Any, size: tuple[int, int]) -> Any:
    """The engine layer of a raster layer where it lies on the page of `size`.

    `DeepColorCompositeUnsupported` when the layer cannot be drawn in 16 bits yet.
    """
    mask = getattr(layer, "layer_mask", None)
    if mask is not None and not mask.isNull() and getattr(layer, "mask_enabled", True):
        raise DeepColorCompositeUnsupported("A layer mask is not composited in 16 bits yet")
    deep = getattr(layer, "deep_color", None)
    if (
        layer.layer_type != "raster"
        or deep is None
        or getattr(layer, "vector_objects", None)
        or getattr(layer, "children", None)
        or getattr(layer, "_preview_transform", None) is not None
        or not lies_on_page(layer, size)
    ):
        raise DeepColorCompositeUnsupported(
            f"Layer {layer.name!r} is not composited in 16 bits yet"
        )
    return page_view(layer, size)
