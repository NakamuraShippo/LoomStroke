"""Grow, shrink and feather the coverage of a selection: a 2-D uint8 array.

The pixels are computed by the engine and are the bytes of the NumPy expressions that
`ModifySelectionMaskCommand` held until 2026-12-11 (tests/support/selection_modify_reference.py
keeps those for the tests).
"""

from __future__ import annotations

from typing import Any

import numpy as np
from numpy.typing import NDArray

from loomstroke import engine


def _plane(mask: NDArray[Any]) -> NDArray[np.uint8]:
    return np.ascontiguousarray(mask, dtype=np.uint8)


def _spread(mask: NDArray[Any], radius: int, *, grow: bool) -> NDArray[np.uint8]:
    if radius <= 0:
        return mask.copy()
    source = _plane(mask)
    height, width = source.shape
    result = np.empty_like(source)
    engine.selection_spread(result, source, width, height, int(radius), grow=grow)
    return result


def dilate(mask: NDArray[Any], radius: int) -> NDArray[np.uint8]:
    """The largest coverage in the square of `radius` pixels around every pixel."""
    return _spread(mask, radius, grow=True)


def erode(mask: NDArray[Any], radius: int) -> NDArray[np.uint8]:
    """The smallest coverage in that square; outside the array the coverage is zero."""
    return _spread(mask, radius, grow=False)


def feather_weights(radius: int) -> NDArray[np.float32]:
    """A Gaussian over `2 * radius + 1` pixels whose deviation is a third of the radius."""
    sigma = max(radius / 3.0, 0.1)
    axis = np.arange(-radius, radius + 1, dtype=np.float32)
    kernel = np.exp(-(axis**2) / (2.0 * sigma**2))
    return np.asarray(kernel / np.sum(kernel), dtype=np.float32)


def feather(mask: NDArray[Any], radius: int) -> NDArray[np.uint8]:
    """Blur the coverage with `feather_weights(radius)`, columns first; the edge repeats."""
    if radius <= 0:
        return mask.copy()
    source = _plane(mask)
    height, width = source.shape
    result = np.empty_like(source)
    # Reversed as the convolution took them; a Gaussian reads the same both ways.
    weights = np.ascontiguousarray(feather_weights(radius)[::-1])
    engine.selection_feather(result, source, width, height, weights)
    return result
