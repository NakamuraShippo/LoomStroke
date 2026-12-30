"""Detached inputs for fill coverage calculation on a worker."""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np


@dataclass(frozen=True)
class FillRegionRequest:
    reference: np.ndarray
    seed: tuple[int, int]
    tolerance: int = 8
    gap_close: int = 0
    expansion: int = 0
    mode: str = "Bucket"
    enclosure: np.ndarray | None = None
    allowed: np.ndarray | None = None
    seeds: tuple[tuple[int, int], ...] = ()
    # Photoshop's soft edge, for a bucket fill; the result then carries the coverage third.
    anti_alias: bool = False
    # 4 as Photoshop's paint bucket.
    connectivity: int = 4
