"""The document rectangle that a pure paint history group changes, for a regional recompose.

A full recompose re-uploads the whole texture of the edited layer: for an 8K layer this
is most of the time after a stroke ends, and of an Undo or Redo of it. A group made only
of paint patches changes the pixels of one raster layer inside the patches' rectangles,
so the GPU texture can take the same regional upload that the live stroke frames use.

A regional upload costs more per pixel than the full one (a tiled texture checks and
writes the rectangle tile by tile, after copying it out of the image), so a rectangle
larger than a quarter of the canvas keeps the full upload. Measured on an 8K dense layer
with tiled textures (D3D12): 256 px square 3 ms vs 63 ms full, a quarter of the canvas
39 ms vs 60 ms, half of it 87 ms vs 64 ms.

Anything else keeps the full recompose: masks, selections, a grown backing, a layer that
is rotated or scaled (its patches are not in texture space), a rectangle that reaches
outside the canvas (the regional dirty rect is clipped to the canvas, which would leave
the texture stale where the backing extends past it), and a deferred recompose.
"""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import QRect

from .command_layer_access import _layer_transform


def _recompose_is_deferred(canvas: Any) -> bool:
    return int(getattr(canvas, "_defer_recompose_depth", 0) or 0) > 0


def _canvas_rect(canvas: Any) -> QRect:
    return QRect(0, 0, int(canvas._width), int(canvas._height))


def _cheaper_than_full(canvas: Any, rect: QRect) -> bool:
    canvas_rect = _canvas_rect(canvas)
    if not canvas_rect.contains(rect):
        return False
    area = rect.width() * rect.height()
    return area * 4 <= canvas_rect.width() * canvas_rect.height()


def _plain_raster(canvas: Any, layer_id: str | None) -> Any | None:
    layer = canvas._get_layer_by_id(layer_id) if layer_id else None
    if layer is None or getattr(layer, "layer_type", None) != "raster":
        return None
    if getattr(layer, "native_cmyk", None) is not None:
        return None
    transform = _layer_transform(layer)
    if transform.scale_x != 1 or transform.scale_y != 1 or transform.rotation != 0:
        return None
    return layer


def _paint_patch(entry: Any, patch_type: Any, layer_id: str) -> bool:
    return (
        isinstance(entry, patch_type)
        and entry.layer_id == layer_id
        and entry.metadata.get("command") == "paint"
        and not entry.metadata.get("mask_edit")
        and getattr(entry, "backing_expansion", None) is None
    )


def stroke_release_region(
    canvas: Any, layer_id: str | None, dirty: QRect | None, patch_type: Any
) -> QRect | None:
    """Return *dirty* when the open stroke group may end with a regional recompose."""
    group = canvas._active_history_group
    if dirty is None or dirty.isEmpty() or not group or not group.entries:
        return None
    if _recompose_is_deferred(canvas) or not _cheaper_than_full(canvas, dirty):
        return None
    layer = _plain_raster(canvas, layer_id)
    if layer is None:
        return None
    if not all(_paint_patch(entry, patch_type, layer.id) for entry in group.entries):
        return None
    return QRect(dirty)


def restored_paint_region(canvas: Any, group: Any, patch_type: Any) -> QRect | None:
    """Return the rectangle an Undo or Redo of *group* changed, when it may recompose there."""
    entries = list(getattr(group, "entries", None) or ())
    if not entries or _recompose_is_deferred(canvas):
        return None
    layer = _plain_raster(canvas, getattr(entries[0], "layer_id", None))
    if layer is None or not all(_paint_patch(entry, patch_type, layer.id) for entry in entries):
        return None
    region = QRect()
    for entry in entries:
        region = region.united(entry.rect)
    if region.isEmpty() or not _cheaper_than_full(canvas, region):
        return None
    return region
