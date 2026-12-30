"""Premultiplied BGRA8 to straight RGBA8 in the engine, by a table of the caller.

The engine does not divide: it looks every channel up in the 65,536 bytes the caller
supplies, entry `alpha * 256 + value`. A caller that fills the table from a reference
conversion (Qt's) gets that conversion's bytes. The function releases the interpreter and
uses the workers of the engine, so the buffers must not change while a call runs.
"""

from __future__ import annotations

from typing import Any

from .loading import load_engine


def straight_rgba(
    dest: Any,
    dest_stride: int,
    source: Any,
    source_stride: int,
    width: int,
    height: int,
    table: Any,
) -> None:
    """Write the straight RGBA of premultiplied BGRA `source` into `dest`.

    A pixel without alpha becomes four zeros. Bytes of `dest` between its rows are left
    as they are.
    """
    load_engine().straight_rgba(dest, dest_stride, source, source_stride, width, height, table)
