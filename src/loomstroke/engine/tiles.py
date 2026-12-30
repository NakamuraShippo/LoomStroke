"""Layers whose pixels live in the engine, in tiles that are copied only when written.

A layer holds no memory for a fully transparent tile. `snapshot()` and an open transaction
share the tiles, so a write copies only the tiles it touches, and the delta that `commit()`
returns keeps only the tiles the transaction changed. That delta is one Undo step: wrap it
in a Command (AGENTS.md §9).

Rectangles are read and written as bytes, row by row, in the byte order of the machine:
`width * height * pixel_format.bytes_per_pixel` of them, without padding between rows.
"""

from __future__ import annotations

from typing import Any

from .loading import load_engine
from .pixel_format import PixelFormat


def tile_size() -> int:
    """Side of one tile in pixels."""
    return int(load_engine().TILE_SIZE)


def new_tile_layer(pixel_format: PixelFormat, width: int, height: int) -> Any:
    """Return a fully transparent engine layer (`_loomstroke_engine.TileLayer`)."""
    return load_engine().TileLayer(pixel_format.value, width, height)
