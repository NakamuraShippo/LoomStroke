"""Convert supported CLIP frames to a folder mask and independent outline."""

from __future__ import annotations

from math import ceil

import numpy as np


def _pixel_bounds(rect, padding: float, size: tuple[int, int]) -> tuple[int, int, int, int]:
    width, height = size
    return (
        max(0, min(width, ceil(rect.left - padding - 0.5))),
        max(0, min(height, ceil(rect.top - padding - 0.5))),
        max(0, min(width, ceil(rect.right + padding - 0.5))),
        max(0, min(height, ceil(rect.bottom + padding - 0.5))),
    )


def frame_images(rects, source_size: tuple[int, int], mask_size: tuple[int, int]):
    """Return a page-space coverage mask and a page-space RGBA outline."""
    mask_width, mask_height = mask_size
    width, height = source_size
    mask = np.zeros((mask_height, mask_width), dtype=np.uint8)
    outline = np.zeros((height, width, 4), dtype=np.uint8)
    for rect in rects:
        x0, y0, x1, y1 = _pixel_bounds(rect, rect.radius, source_size)
        outline[y0:y1, x0:x1, 3] = 255
        x0, y0, x1, y1 = _pixel_bounds(rect, rect.radius, mask_size)
        mask[y0:y1, x0:x1] = 255
    for rect in rects:
        x0, y0, x1, y1 = _pixel_bounds(rect, -rect.radius, source_size)
        outline[y0:y1, x0:x1, 3] = 0
    return mask, outline
