"""Find the pixels a deep colour document is exported from.

A document whose picture is one layer, as after opening a 16-bit image, is that layer's
pixels as they are. Every other one is composited in 16 bits onto its paper, as Flatten
Image does (Step 5-5c); one the composite cannot draw yet has none here.
"""

from __future__ import annotations

from typing import Any

from ..commands import BlendMode
from .composite import DeepColorCompositeUnsupported, composite
from .edit_guard import is_deep_color_document
from .pixels import DeepColorPixels


def _shown_as_it_is(layer: Any, by_id: dict[str, Any], size: tuple[int, int]) -> bool:
    deep = layer.deep_color.snapshot()
    if (deep.width, deep.height) != size or (layer.offset_x, layer.offset_y) != (0, 0):
        return False
    if layer.clipping or (layer.layer_mask is not None and layer.mask_enabled):
        return False
    node = layer
    while node is not None:
        if not node.visible or node.opacity != 1.0 or node.blend_mode is not BlendMode.NORMAL:
            return False
        node = by_id.get(node.parent_id) if node.parent_id else None
    return True


def sole_layer_pixels(canvas: Any) -> DeepColorPixels | None:
    """The pixels of the one layer that is the whole picture, or None."""
    tree = getattr(canvas, "_layer_tree", None)
    if not callable(tree):
        return None
    layers = tree().flatten_layers()
    by_id = {layer.id: layer for layer in layers}
    background = getattr(canvas, "_background", None)
    if background is None or background.alpha() != 0:
        return None
    found: DeepColorPixels | None = None
    for layer in layers:
        if layer.layer_type == "group":
            continue
        deep = getattr(layer, "deep_color", None)
        if deep is None:
            return None
        if deep.tiles.stored_tiles == 0 and layer.layer_mask is None:
            continue  # Nothing to show, whatever its settings are.
        hidden = any(not node.visible for node in _chain(layer, by_id))
        if hidden:
            continue
        if found is not None or not _shown_as_it_is(layer, by_id, (canvas._width, canvas._height)):
            return None
        found = deep.snapshot()
    return found


def _chain(layer: Any, by_id: dict[str, Any]) -> list[Any]:
    chain = []
    node = layer
    while node is not None:
        chain.append(node)
        node = by_id.get(node.parent_id) if node.parent_id else None
    return chain


def export_pixels(canvas: Any) -> DeepColorPixels | None:
    """The pixels of a 16-bit export of the picture, or None."""
    sole = sole_layer_pixels(canvas)
    if sole is not None or not is_deep_color_document(canvas):
        return sole
    try:
        return composite(canvas, canvas._layers, paper=getattr(canvas, "_background", None))
    except DeepColorCompositeUnsupported:
        return None
