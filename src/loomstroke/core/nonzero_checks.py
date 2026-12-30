"""`np.any` for planes of bytes, at the speed of a maximum.

NumPy reduces `any` over uint8 one element at a time, while its maximum uses the vector
instructions of the processor: on an 8K selection 9 ms against 0.25 ms. Selection commands,
their bounds and the tiles of the history ask whether anything is set several times per
command. For other element types the functions are `np.any` itself.
"""

from __future__ import annotations

from typing import Any

import numpy as np
from numpy.typing import NDArray


def any_nonzero(values: NDArray[Any]) -> bool:
    """`bool(np.any(values))`."""
    if values.dtype == np.uint8 and values.size:
        return bool(values.max())
    return bool(np.any(values))


def nonzero_lines(values: NDArray[Any], axis: int) -> NDArray[np.bool_]:
    """`np.any(values, axis=axis)`: which lines along the other axes hold anything."""
    if values.dtype == np.uint8 and values.size:
        return np.asarray(values.max(axis=axis) != 0)
    return np.asarray(np.any(values, axis=axis))
