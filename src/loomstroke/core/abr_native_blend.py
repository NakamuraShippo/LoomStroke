"""Use the optional native kernel for plain BGRA8 image stamps."""

from __future__ import annotations

from collections.abc import Callable

import numpy as np
from numpy.typing import NDArray


def _abr_kernel() -> Callable[..., bool] | None:
    from .paint_media.native import _available_module  # noqa: PLC0415

    # Existing paint binaries can still accelerate watercolor and oil without this kernel.
    blend = getattr(_available_module(), "blend_abr_dab", None)
    return blend if callable(blend) else None


def try_blend_abr_dab(
    region: NDArray[np.uint8], alpha: NDArray[np.float32], tone_bgr: NDArray[np.float32]
) -> bool:
    """Return False before any write when the original NumPy path is needed."""
    if (
        region.dtype != np.uint8
        or region.ndim != 3
        or alpha.dtype != np.float32
        or alpha.ndim != 2
        or tone_bgr.dtype != np.float32
        or tone_bgr.shape != (3,)
    ):
        return False
    blend = _abr_kernel()
    if blend is None:
        return False
    blue, green, red = tone_bgr
    return blend(region, alpha, float(blue), float(green), float(red))
