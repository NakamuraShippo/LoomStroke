"""A run of stamp brush dabs over BGRA8 pixels, in one call of the engine.

The engine keeps the interpreter for the call. Dabs are pressed in order.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from .loading import load_engine

#: Float32 values of one dab: the index of its tip, the pixel under the first value of the
#: tip (x, y), blue, green and red, and a factor on the coverage of the tip.
DAB_FIELDS = 7


def blend_dabs(
    pixels: Any, width: int, height: int, tips: Sequence[Any], dabs: Any, *, over: bool = False
) -> None:
    """Press `dabs` (rows of `DAB_FIELDS` float32) into rows of `width` BGRA8 pixels.

    `pixels` holds `height` rows without gaps and each tip is a contiguous float32 plane.
    Each dab is clipped to the plane. Set `over` to accumulate stroke coverage with
    source-over. The default retains the additive alpha of `blend_abr_dab`.
    """
    load_engine().blend_dabs(pixels, width, height, list(tips), dabs, over=over)
