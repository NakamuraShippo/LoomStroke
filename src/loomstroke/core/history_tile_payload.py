"""Copy-on-write tile payloads for large undo/redo patches.

A ``_HistoryPatch`` keeps the before and after pixels of its rectangle. For
a large rectangle the pixels are cut on a 256 px grid aligned to the canvas
(not to the rectangle), and each piece is kept as an immutable
``HistoryTile``. Tiles are shared by reference instead of copied:

- a piece whose after bytes equal its before bytes is one tile;
- an all-zero piece is one tile per byte length, shared by every patch;
- a before piece equal to the after piece that the previous patch of the
  same layer recorded at the same place is that tile.

A shared piece is found by comparing bytes, so it is never copied, and the
lookup key only finds the candidate. Tiles are read-only arrays that nothing
writes to, so sharing never changes what a patch restores: ``to_qimage``
rebuilds the exact stored bytes of the original image, row padding included.
Small rectangles keep the zlib payload.
"""

from __future__ import annotations

import threading
import weakref
from dataclasses import dataclass
from itertools import pairwise, product

import numpy as np
from PySide6.QtCore import QRect
from PySide6.QtGui import QImage

from loomstroke import engine

HISTORY_TILE = 256
# Below one tile of pixels the legacy payload is as small and simpler.
MIN_TILED_PIXELS = HISTORY_TILE * HISTORY_TILE

# The pieces to copy from one image and the arrays that take them.
_Copies = tuple[list[tuple[int, int, int, int]], list[np.ndarray]]


class HistoryTile:
    """Stored bytes of one tile piece: a flat read-only ``uint8`` array."""

    __slots__ = ("__weakref__", "data")

    def __init__(self, data: np.ndarray) -> None:
        data.flags.writeable = False
        self.data = data


@dataclass(frozen=True, slots=True)
class TiledImagePayload:
    """Stored bytes of an image cut into canvas-aligned tile pieces.

    ``columns`` and ``rows`` are the byte column and pixel row ranges of the
    pieces; ``tiles`` is row-major over them.
    """

    width: int
    height: int
    row_bytes: int
    columns: tuple[tuple[int, int], ...]
    rows: tuple[tuple[int, int], ...]
    tiles: tuple[HistoryTile, ...]

    def to_qimage(self, fmt: QImage.Format) -> QImage:
        image = QImage(self.width, self.height, fmt)
        if image.bytesPerLine() != self.row_bytes:
            raise ValueError("history tile payload does not match its image format")
        target = np.frombuffer(image.bits(), dtype=np.uint8).reshape(self.height, self.row_bytes)
        index = 0
        for top, bottom in self.rows:
            for left, right in self.columns:
                piece = self.tiles[index].data.reshape(bottom - top, right - left)
                target[top:bottom, left:right] = piece
                index += 1
        return image


_lock = threading.Lock()
# Last after tile recorded per (layer, format, canvas piece): the candidate
# for the next patch's before tile at the same place.
_recent: weakref.WeakValueDictionary[tuple[object, ...], HistoryTile] = (
    weakref.WeakValueDictionary()
)
_zero_tiles: weakref.WeakValueDictionary[int, HistoryTile] = weakref.WeakValueDictionary()


def _same(piece: np.ndarray, tile: HistoryTile | None) -> bool:
    return (
        tile is not None
        and tile.data.size == piece.size
        and np.array_equal(tile.data.reshape(piece.shape), piece)
    )


def _zero_tile(size: int) -> HistoryTile:
    tile = _zero_tiles.get(size)
    if tile is None:
        tile = HistoryTile(np.zeros(size, dtype=np.uint8))
        _zero_tiles[size] = tile
    return tile


def _stored(image: QImage) -> np.ndarray:
    return np.frombuffer(image.constBits(), dtype=np.uint8).reshape(
        image.height(), image.bytesPerLine()
    )


def _ranges(origin: int, length: int, scale: int, end: int) -> tuple[tuple[int, int], ...]:
    """Pieces of ``[0, length)`` cut where ``origin + x`` is a tile edge.

    Ranges are scaled to bytes by ``scale``; the last one ends at ``end``.
    """

    cuts = [0]
    edge = HISTORY_TILE - origin % HISTORY_TILE
    while edge < length:
        cuts.append(edge)
        edge += HISTORY_TILE
    bounds = [cut * scale for cut in cuts] + [end]
    return tuple(pairwise(bounds))


def tiled_payloads(
    layer_id: str, rect: QRect, before: QImage, after: QImage
) -> tuple[TiledImagePayload, TiledImagePayload] | None:
    """Tile ``before`` and ``after`` of ``rect``, or ``None`` to keep zlib.

    Both images must hold the same size, format and row layout, with a whole
    number of bytes per pixel and no colour table, and cover at least one
    tile of pixels.
    """

    width, height, fmt = before.width(), before.height(), before.format()
    depth = before.depth()
    if (
        width * height < MIN_TILED_PIXELS
        or depth % 8 != 0
        or before.colorCount() > 0
        or fmt == QImage.Format.Format_Indexed8
        or (after.width(), after.height(), after.format()) != (width, height, fmt)
        or after.bytesPerLine() != before.bytesPerLine()
    ):
        return None
    row_bytes = before.bytesPerLine()
    columns = _ranges(rect.x(), width, depth // 8, row_bytes)
    rows = _ranges(rect.y(), height, 1, height)
    source_before, source_after = _stored(before), _stored(after)
    # What every piece holds, asked of the engine at once: a tile is the candidate, the
    # zero tile, the tile of the other image, or a copy, as these answers say.
    flags = engine.piece_flags(source_before, source_after, row_bytes, height, columns, rows)
    keys: list[tuple[object, ...]] = []
    before_tiles: list[HistoryTile | np.ndarray] = []
    after_tiles: list[HistoryTile | np.ndarray] = []
    copies: tuple[_Copies, _Copies] = (([], []), ([], []))
    x_bytes = rect.x() * (depth // 8)

    def copy_of(image: int, piece: tuple[int, int, int, int]) -> np.ndarray:
        top, bottom, left, right = piece
        data = np.empty((bottom - top) * (right - left), dtype=np.uint8)
        copies[image][0].append(piece)
        copies[image][1].append(data)
        return data

    with _lock:
        for (top, bottom), (left, right), flag in zip(
            *zip(*product(rows, columns), strict=True), flags, strict=True
        ):
            # The piece's place on the canvas, in stored bytes and rows.
            key = (
                layer_id,
                int(fmt.value),
                x_bytes + left,
                right - left,
                rect.y() + top,
                bottom - top,
            )
            piece = (top, bottom, left, right)
            size = (bottom - top) * (right - left)
            candidate = _recent.get(key)
            before_tile: HistoryTile | np.ndarray
            after_tile: HistoryTile | np.ndarray
            if candidate is not None and _same(source_before[top:bottom, left:right], candidate):
                before_tile = candidate
            elif not flag & engine.BEFORE_HOLDS:
                before_tile = _zero_tile(size)
            else:
                before_tile = copy_of(0, piece)
            if not flag & engine.DIFFERENT:
                after_tile = before_tile
            elif not flag & engine.AFTER_HOLDS:
                after_tile = _zero_tile(size)
            else:
                after_tile = copy_of(1, piece)
            keys.append(key)
            before_tiles.append(before_tile)
            after_tiles.append(after_tile)
        for source, (pieces, dests) in zip((source_before, source_after), copies, strict=True):
            if pieces:
                engine.copy_pieces(source, row_bytes, height, pieces, dests)
        made: dict[int, HistoryTile] = {}

        def tile(item: HistoryTile | np.ndarray) -> HistoryTile:
            if isinstance(item, HistoryTile):
                return item
            return made.setdefault(id(item), HistoryTile(item))

        before_done = tuple(tile(item) for item in before_tiles)
        after_done = tuple(tile(item) for item in after_tiles)
        for place, recorded in zip(keys, after_done, strict=True):
            _recent[place] = recorded
    return (
        TiledImagePayload(width, height, row_bytes, columns, rows, before_done),
        TiledImagePayload(width, height, row_bytes, columns, rows, after_done),
    )


__all__ = [
    "HISTORY_TILE",
    "MIN_TILED_PIXELS",
    "HistoryTile",
    "TiledImagePayload",
    "tiled_payloads",
]
