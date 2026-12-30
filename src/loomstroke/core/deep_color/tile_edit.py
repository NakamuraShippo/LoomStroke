"""One history step of a deep colour layer: the tiles a transaction of the engine changed.

The step keeps only those tiles, before and after. Undo and redo put them back and remake
the display image of the same tiles only.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from PySide6.QtCore import QRect

from loomstroke.core.command_types import Command, DirtyRegion
from loomstroke.core.raster_history_commit import record_raster_history

from .display import refresh_display


class DeepColorTileCommand(Command):
    """The delta of one committed transaction, already applied when it is recorded."""

    def __init__(self, layer_id: str, delta: Any) -> None:
        super().__init__()
        self.layer_id = layer_id
        self.delta = delta
        self._executed = True

    @property
    def retained_bytes(self) -> int:
        return int(self.delta.byte_size)

    def cover(self, rect: QRect) -> None:
        """Add a rectangle of the document to what this step changed."""
        region = DirtyRegion(rect.x(), rect.y(), rect.width(), rect.height())
        self._dirty_region = (
            region if self._dirty_region is None else self._dirty_region.union(region)
        )

    def apply(self, canvas: Any) -> bool:
        return not self._executed and self._move(canvas, self.delta.redo, True)

    def revert(self, canvas: Any) -> bool:
        return self._executed and self._move(canvas, self.delta.undo, False)

    def _move(self, canvas: Any, move: Callable[[Any], None], executed: bool) -> bool:
        layer = canvas._get_layer_by_id(self.layer_id)
        if layer is None or getattr(layer, "deep_color", None) is None or layer.image is None:
            return False
        # The engine refuses a layer that is not in the state this step applies to.
        move(layer.deep_color.tiles)
        self._executed = executed
        self._dirty_region = show_tiles(canvas, layer, self.delta.tiles)
        return True


def show_tiles(canvas: Any, layer: Any, tiles: list[tuple[int, int]]) -> DirtyRegion | None:
    """Remake the display of the changed tiles and tell the canvas what changed."""
    x, y, width, height = refresh_display(layer.image, layer.deep_color.tiles, tiles)
    if not width or not height:
        return None
    layer.texture_version += 1
    changed = QRect(x + layer.offset_x, y + layer.offset_y, width, height)
    canvas._emit_layer_content_changed(layer, changed, {"command": "deep_color_tiles"})
    canvas._recompose_region(changed)
    return DirtyRegion(changed.x(), changed.y(), changed.width(), changed.height())


def commit_tile_edit(
    canvas: Any, layer: Any, label: str, write: Callable[[Any], None]
) -> DeepColorTileCommand | None:
    """Run `write(tiles)` in one transaction and record what it changed as one Undo step.

    An exception from `write` drops everything it wrote. Writing nothing new records nothing.
    """
    tiles = layer.deep_color.tiles
    tiles.begin()
    try:
        write(tiles)
    except BaseException:
        tiles.rollback()
        raise
    delta = tiles.commit()
    if not delta:
        return None
    command = DeepColorTileCommand(layer.id, delta)
    command._dirty_region = show_tiles(canvas, layer, delta.tiles)

    def restore() -> None:
        if command._executed and not command.revert(canvas):
            raise RuntimeError("Could not restore a rejected deep colour edit")

    recorded = record_raster_history(
        canvas, lambda: canvas._record_history_command(label, command), restore
    )
    return command if recorded else None
