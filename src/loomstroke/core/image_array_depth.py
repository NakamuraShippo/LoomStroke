"""Bring a decoded picture's samples down to eight bits."""

from __future__ import annotations

from typing import Any

import numpy as np
from numpy.typing import NDArray


def eight_bit(data: NDArray[Any]) -> NDArray[np.uint8]:
    """Sixteen-bit samples map to the nearest eight-bit value; others clamp as before."""
    if data.dtype == np.uint16:
        return ((data.astype(np.uint32) + 128) // 257).astype(np.uint8)
    return np.clip(data, 0, 255).astype(np.uint8)
