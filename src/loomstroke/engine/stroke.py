"""Build stroke coverage and composite it once over the start of the stroke."""

from __future__ import annotations

from typing import Any

import numpy as np

from .loading import load_engine


def blend_stroke_dab(
    view: Any,
    alpha: Any,
    tone_bgr: Any,
    *,
    backdrop: Any = None,
    opacity: float = 1.0,
    mixing: float = 0.0,
    mask: Any = None,
) -> None:
    """Deposit into a premultiplied BGRA8 patch, picking up visible color if requested."""
    if mask is not None:
        mask = np.ascontiguousarray(mask, dtype=np.float32)
    load_engine().blend_stroke_dab(
        view,
        np.ascontiguousarray(alpha, dtype=np.float32),
        tone_bgr,
        opacity,
        mixing,
        backdrop,
        mask,
    )


def composite_stroke(
    base: Any,
    coverage: Any,
    opacity: float,
    *,
    erase: bool = False,
    mask: Any = None,
) -> None:
    """Apply premultiplied BGRA8 coverage to the original BGRA8 patch in place."""
    if mask is not None:
        mask = np.ascontiguousarray(mask, dtype=np.float32)
    load_engine().composite_stroke(base, coverage, opacity, erase, mask)


def merge_erase_coverage(coverage: Any, segment: Any) -> None:
    """Extend the BGRA8 eraser mask in place, keeping the stronger alpha at overlaps."""
    load_engine().merge_erase_coverage(coverage, segment)


def composite_cmyk(
    inks: Any,
    alpha: Any,
    color: Any,
    coverage: Any,
    opacity: float,
    *,
    plate_mask: int = 15,
    erase: bool = False,
    alpha_lock: bool = False,
) -> None:
    """Apply 8-bit coverage to straight CMYK and alpha, both 8-bit or both 16-bit."""
    load_engine().composite_cmyk(
        inks, alpha, color, coverage, opacity, plate_mask, erase, alpha_lock
    )
