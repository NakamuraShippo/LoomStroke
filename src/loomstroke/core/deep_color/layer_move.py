"""Moving a 16-bit layer, or a group of them (Step 5-7c), and transforming one (5-7d-3).

The move itself is the 8-bit command (`MoveLayerCommand`, or `TransformLayerCommand` with a
translation only): it changes where the layer lies and leaves its pixels alone. Here a layer
that no longer covers the page is widened with transparency in the same Undo step
(`placement.cover_page`), and Undo and Redo put back its pixels as they were before and after.
A scale, a turn or a move between pixels resamples the layer instead (Step 5-7d-3,
`deep_color.layer_transform`).
"""

from __future__ import annotations

from typing import Any

from loomstroke.core import commands
from loomstroke.core.command_layer_access import _layer_allows_edit
from loomstroke.core.command_types import Command
from loomstroke.core.commands_layer_lookup import find_layer
from loomstroke.core.commands_layer_transform import _transform_target
from loomstroke.engine.tiles import tile_size

from .edit_guard import refuse
from .layer_transform import DeepColorLayerTransformCommand
from .placement import cover_page, lies_on_page, placed, restore_placed

_LABELS: dict[type, str] = {
    commands.MoveLayerCommand: "Move Layer",
    commands.TransformLayerCommand: "Transform Layer",
}


class DeepColorLayerMoveCommand(Command):
    """A move of the 8-bit command, and the layers it widened, before and after."""

    def __init__(self, move: Any) -> None:
        super().__init__()
        self.move = move
        self._widened: dict[str, tuple[Any, Any]] = {}
        self._done_once = False

    @property
    def retained_bytes(self) -> int:
        size = 0
        for before, after in self._widened.values():
            for pixels, image, *_ in (before, after):
                bytes_per_pixel = int(pixels.pixel_format.bytes_per_pixel)
                size += pixels.layer().stored_tiles * tile_size() ** 2 * bytes_per_pixel
                size += int(image.sizeInBytes())
        return size

    def apply(self, canvas: Any) -> bool:
        if self._executed:
            return False
        first = not self._done_once
        before = {layer.id: placed(layer) for layer in self._layers(canvas)} if first else {}
        if not self.move.apply(canvas):
            return False
        if first:
            page = (int(canvas._width), int(canvas._height))
            for layer in self._layers(canvas):
                if cover_page(layer, page):
                    self._widened[layer.id] = (before[layer.id], placed(layer))
            self._done_once = True
        else:
            for identifier, (_before, after) in self._widened.items():
                layer = find_layer(canvas, identifier)
                if layer is not None:
                    restore_placed(layer, after)
        self._dirty_region = self.move._dirty_region
        self._executed = True
        return True

    def revert(self, canvas: Any) -> bool:
        if not self._executed or not self.move.revert(canvas):
            return False
        for identifier, (before, _after) in self._widened.items():
            layer = find_layer(canvas, identifier)
            if layer is not None:
                restore_placed(layer, before)
        self._dirty_region = self.move._dirty_region
        self._executed = False
        return True

    def _layers(self, canvas: Any) -> list[Any]:
        """The 16-bit layers the move takes along: the layer, or every one in the group."""
        # Found as the 8-bit move finds it, nested layers and groups included.
        target = _transform_target(canvas, self.move.layer_id)
        found, pending = [], [target] if target is not None else []
        while pending:
            layer = pending.pop()
            if getattr(layer, "deep_color", None) is not None:
                found.append(layer)
            pending.extend(getattr(layer, "children", None) or ())
        return found


def _whole_pixels(transform: Any) -> bool:
    return (
        (transform.scale_x, transform.scale_y, transform.rotation) == (1.0, 1.0, 0.0)
        and float(transform.tx).is_integer()
        and float(transform.ty).is_integer()
    )


def submit(canvas: Any, command: Any) -> bool:
    """Move the layer of `command` and record it, or refuse it aloud.

    A scale, a turn or a move between pixels resamples the layer (`layer_transform`).
    """
    name = type(command).__name__
    target = _transform_target(canvas, command.layer_id)
    if target is None:
        return False
    page = (int(canvas._width), int(canvas._height))
    if isinstance(command, commands.TransformLayerCommand) and not _whole_pixels(
        command.new_transform
    ):
        return _submit_resampled(canvas, command, target, page)
    move = DeepColorLayerMoveCommand(command)
    if any(not lies_on_page(layer, page) for layer in move._layers(canvas)):
        refuse(canvas, name)
        return False
    return bool(canvas._simple_layer_command_submit().submit(move, _LABELS[type(command)]))


def _submit_resampled(canvas: Any, command: Any, layer: Any, page: tuple[int, int]) -> bool:
    """Resample one 16-bit raster layer where the transform puts it (5-7d-3)."""
    name = type(command).__name__
    usable = (
        getattr(layer, "deep_color", None) is not None
        and _layer_allows_edit(layer)
        and lies_on_page(layer, page)
        and command.new_transform.to_affine().inverse() is not None
    )
    if not usable:
        refuse(canvas, name)
        return False
    command.layer_id = layer.id
    edit = DeepColorLayerTransformCommand(command)
    return bool(canvas._simple_layer_command_submit().submit(edit, _LABELS[type(command)]))
