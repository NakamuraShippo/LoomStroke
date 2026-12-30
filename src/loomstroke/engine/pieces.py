"""Pieces of stored images in the engine: what they hold, and copies of them.

An image is `height` rows of `stride` bytes; a piece is the bytes `left..right` of the rows
`top..bottom`. The functions release the interpreter and use the workers of the engine, so
the buffers must not change while a call runs.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from .loading import load_engine

BEFORE_HOLDS = 1
AFTER_HOLDS = 2
DIFFERENT = 4


def piece_flags(
    before: Any,
    after: Any,
    stride: int,
    height: int,
    columns: Sequence[tuple[int, int]],
    rows: Sequence[tuple[int, int]],
) -> bytes:
    """One byte for every piece, row-major over `rows` and `columns`.

    `BEFORE_HOLDS` / `AFTER_HOLDS`: the piece of that image holds a byte that is not
    zero. `DIFFERENT`: the two pieces differ.
    """
    result: bytes = load_engine().piece_flags(
        before, after, stride, height, list(columns), list(rows)
    )
    return result


def copy_pieces(
    source: Any,
    stride: int,
    height: int,
    pieces: Sequence[tuple[int, int, int, int]],
    dests: Sequence[Any],
) -> None:
    """Copy the pieces `(top, bottom, left, right)` of `source` into `dests`.

    Every destination holds exactly the bytes of its piece, row after row.
    """
    load_engine().copy_pieces(source, stride, height, list(pieces), list(dests))
