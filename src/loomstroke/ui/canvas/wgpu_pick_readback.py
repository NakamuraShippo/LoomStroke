"""Read back only a small tile of the export render for colour picking.

The eyedropper used to render and read back the whole document for every pointer move
and then sample one pixel of it. The export render reads each pixel the same way whether
it reads the whole target or a region of it, so a tile around the pointer gives the
picked pixel bit for bit. A drag reuses the tile while the presented scene is the same
object and the pointer stays inside it.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

from PySide6.QtCore import QRect
from PySide6.QtGui import QImage

from loomstroke.core.canvas_invalidation import RenderInvalidation

#: Side of the square tile read back around the picked pixel.
PICK_TILE = 128


@dataclass(frozen=True)
class PickTile:
    """A read-back region of the export image, in document coordinates."""

    scene: Any
    rect: QRect
    image: QImage

    def contains(self, scene: Any, x: int, y: int) -> bool:
        return scene is self.scene and self.rect.contains(x, y)


class PickTileReadback:
    """Cache the last pick tile of one presenter's export renderer."""

    def __init__(self) -> None:
        self._tile: PickTile | None = None

    def clear(self) -> None:
        self._tile = None

    def tile(
        self,
        scene: Any,
        renderer: Any,
        x: int,
        y: int,
        to_qimage: Callable[[Any, int, int], QImage],
    ) -> PickTile | None:
        """Return a tile holding document pixel (*x*, *y*), or None outside the document."""
        tile = self._tile
        if tile is not None and tile.contains(scene, x, y):
            return tile
        # An empty region would make the renderer read the whole target back instead.
        if not (0 <= x < scene.width and 0 <= y < scene.height):
            return None
        from .panel_frame_preview_export import without_frame_preview  # noqa: PLC0415

        export_scene = replace(without_frame_preview(scene), channel_view=None)
        half = PICK_TILE // 2
        result = renderer.render_scene(
            export_scene,
            RenderInvalidation(full_recompose=True),
            readback_rect=QRect(x - half, y - half, PICK_TILE, PICK_TILE),
        )
        if result.readback_rect is None:
            return None
        left, top, width, height = result.readback_rect
        rect = QRect(left, top, width, height)
        if not rect.contains(x, y):
            return None
        self._tile = PickTile(scene, rect, to_qimage(result.rgba, width, height))
        return self._tile
