"""Growing, shrinking and feathering a selection in the engine.

A plane is a contiguous buffer of `height` rows of `width` bytes: the coverage of a
selection, as a C-contiguous uint8 NumPy array holds it. The functions release the
interpreter and use the workers of the engine, so the buffers must not change while a call
runs.
"""

from __future__ import annotations

from typing import Any

from .loading import load_engine


def selection_spread(
    dest: Any, source: Any, width: int, height: int, radius: int, *, grow: bool
) -> None:
    """Write the largest (`grow`) or smallest coverage within `radius` pixels into `dest`.

    The distance is counted along both axes (a square); outside the plane the coverage is
    zero, so shrinking clears the pixels at the edge of the plane.
    """
    load_engine().selection_spread(dest, source, width, height, radius, grow)


def selection_feather(dest: Any, source: Any, width: int, height: int, weights: Any) -> None:
    """Blur `source` into `dest` with float32 `weights` along the columns, then the rows.

    `weights` holds an odd number of values. The pixels of the edge repeat outwards and the
    fraction of a sum is dropped. The additions are those NumPy made for the expression
    this replaces, so a result is the same on every processor.
    """
    load_engine().selection_feather(dest, source, width, height, weights)
