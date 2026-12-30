"""Merge Down, Merge Visible and Flatten Image of a deep colour document (Step 5-5c).

The pixels are composited in 16 bits (`composite`); the layers change the way the 8-bit
merges change them (`CanvasMergeFlattenService`):

- Merge Down blends the source onto the target with the source's blend mode and opacity
  and removes the source. The target keeps its own settings. The source is a top-level
  layer. When either is moved (Step 5-7c), the result holds both where they lie, the
  pixels off the page included.
- Merge Visible adds the composite of the visible layers on transparency as a new layer
  "Merged" on top.
- Flatten Image adds the composite on the paper as a new layer "Flattened" on top and
  hides the layers it was made from.

A document whose layers the 16-bit composite cannot draw yet refuses the operation.
"""

from __future__ import annotations

from typing import Any

from ..command_layer_access import _layer_transform
from ..command_types import Command
from ..commands_layer_lookup import find_layer
from ..events import Events
from ..layer_creation_history import CreatedLayerHistory
from .buffer import DeepColorBuffer
from .composite import (
    DeepColorCompositeUnsupported,
    blend_mode_name,
    composite,
    raster_tiles,
)
from .display import display_image
from .edit_guard import refuse, view_only_refused
from .pixels import DeepColorPixels
from .placement import layer_rect, placed, restore_placed

_OPERATIONS = {"down": "Merge Down", "stamp": "Merge Visible", "flatten": "Flatten Image"}


class DeepColorMergeCommand(Command):
    """One merge of a deep colour document; its pixels are computed before it is made."""

    def __init__(
        self,
        mode: str,
        pixels: DeepColorPixels,
        *,
        source_id: str | None = None,
        target_id: str | None = None,
        hidden_ids: tuple[str, ...] = (),
        origin: tuple[int, int] = (0, 0),
    ) -> None:
        super().__init__()
        self.mode = mode
        self._pixels = pixels
        self._source_id = source_id
        self._target_id = target_id
        self._hidden_ids = hidden_ids
        self._origin = origin
        self._created = CreatedLayerHistory()
        # Merge Down: the removed source, its parent and index; the target's pixels before.
        self._source: tuple[Any, str | None, int] | None = None
        self._target_before: tuple[Any, ...] | None = None
        self.result_id: str | None = target_id

    @property
    def retained_bytes(self) -> int:
        size = self._pixels.width * self._pixels.height
        return size * 8 + size * 4  # The pixels and their display copy.

    def apply(self, canvas: Any) -> bool:
        succeeded = self._merge_down(canvas) if self.mode == "down" else self._add_result(canvas)
        self._executed = self._executed or succeeded
        return succeeded

    def revert(self, canvas: Any) -> bool:
        if not self._executed:
            return False
        succeeded = self._unmerge(canvas) if self.mode == "down" else self._remove_result(canvas)
        self._executed = not succeeded
        return succeeded

    def _add_result(self, canvas: Any) -> bool:
        self._show(canvas, False)
        values = {"deep_color": DeepColorBuffer(self._pixels), "image": display_image(self._pixels)}
        name = "Flattened" if self.mode == "flatten" else "Merged"
        if not self._created.create(canvas, name, "raster", values):
            self._show(canvas, True)
            CreatedLayerHistory._refresh(canvas)
            return False
        self.result_id = self._created.layer.id
        return True

    def _remove_result(self, canvas: Any) -> bool:
        self._show(canvas, True)
        if self._created.remove(canvas):
            return True
        self._show(canvas, False)
        CreatedLayerHistory._refresh(canvas)
        return False

    def _show(self, canvas: Any, visible: bool) -> None:
        for identifier in self._hidden_ids:
            layer = find_layer(canvas, identifier)
            if layer is not None:
                layer.visible = visible

    def _merge_down(self, canvas: Any) -> bool:
        target = find_layer(canvas, self._target_id)
        location = canvas._find_parent(self._source_id)
        if target is None or location is None:
            return False
        siblings, index = location
        source = siblings.pop(index)
        self._source = (source, source.parent_id, index)
        self._target_before = placed(target)
        x, y = self._origin
        transform = _layer_transform(target).with_translation(x, y)
        restore_placed(target, (self._pixels, display_image(self._pixels), x, y, transform))
        if canvas._active_layer_id == source.id:
            canvas._active_layer_id = target.id
        CreatedLayerHistory._refresh(canvas)
        canvas._publish_layer_event(Events.LAYER_REMOVED, layer=source, change_type="removed")
        return True

    def _unmerge(self, canvas: Any) -> bool:
        target = find_layer(canvas, self._target_id)
        if target is None or self._source is None or self._target_before is None:
            return False
        source, parent_id, index = self._source
        parent = find_layer(canvas, parent_id) if parent_id is not None else None
        siblings = canvas._layers if parent_id is None else getattr(parent, "children", None)
        if siblings is None or find_layer(canvas, source.id) is not None:
            return False
        siblings.insert(min(index, len(siblings)), source)
        restore_placed(target, self._target_before)
        CreatedLayerHistory._refresh(canvas)
        canvas._publish_layer_event(Events.LAYER_ADDED, layer=source, change_type="restored")
        return True


def merge(
    canvas: Any, mode: str, *, source_id: str | None = None, target_id: str | None = None
) -> str | None:
    """Merge and record it in the history; the id of the merged layer, or None."""
    if view_only_refused(canvas, _OPERATIONS[mode]):
        return None
    try:
        command = _prepare(canvas, mode, source_id, target_id)
    except DeepColorCompositeUnsupported:
        refuse(canvas, _OPERATIONS[mode])
        return None
    if command is None or not command.apply(canvas):
        return None
    canvas._record_history_command(_OPERATIONS[mode], command)
    return command.result_id


def _prepare(
    canvas: Any, mode: str, source_id: str | None, target_id: str | None
) -> DeepColorMergeCommand | None:
    from ..canvas_layer_query_service import CanvasLayerQueryService  # noqa: PLC0415

    size = (int(canvas._width), int(canvas._height))
    if mode == "down":
        source = find_layer(canvas, source_id)
        target = find_layer(canvas, target_id)
        if source is None or target is None or source is target:
            return None
        if all(layer is not source for layer in canvas._layers):
            return None  # As in 8 bits, the source is a top-level layer.
        raster_tiles(target, size)  # Both are drawn as they lie.
        raster_tiles(source, size)
        whole = layer_rect(target).united(layer_rect(source))
        merged = _framed(target, whole).layer()
        merged.blend(_framed(source, whole).layer(), blend_mode_name(source), float(source.opacity))
        pixels = DeepColorPixels(
            target.deep_color.pixel_format, merged.width, merged.height, merged.snapshot()
        )
        return DeepColorMergeCommand(
            mode,
            pixels,
            source_id=source_id,
            target_id=target_id,
            origin=(whole.x(), whole.y()),
        )
    visible = CanvasLayerQueryService.collect_visible_content_layers(canvas._layers)
    if len(visible) < (2 if mode == "stamp" else 1):
        return None
    background = getattr(canvas, "_background", None)
    paper = background if mode == "flatten" and background is not None else None
    pixels = composite(canvas, canvas._layers, paper=paper)
    hidden = tuple(layer.id for _, layer in visible) if mode == "flatten" else ()
    return DeepColorMergeCommand(mode, pixels, hidden_ids=hidden)


def _framed(layer: Any, whole: Any) -> DeepColorPixels:
    """The pixels of `layer` in the rectangle `whole` of the page."""
    from .geometry import reframe  # noqa: PLC0415

    pixels: DeepColorPixels = layer.deep_color.snapshot()
    rect = layer_rect(layer)
    if rect == whole:
        return pixels
    return reframe(
        pixels, whole.width(), whole.height(), rect.x() - whole.x(), rect.y() - whole.y()
    )
