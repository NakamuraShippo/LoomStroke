"""Worker-side coverage union for finite, deduplicated symmetry seeds."""

from dataclasses import replace

import numpy as np

from .flood_fill import _bounds_from_spans


def calculate_seed_union(request, calculate, spans_from_mask):
    height, width = request.reference.shape[:2]
    mask = np.zeros((height, width), dtype=np.uint8)
    colors = set()
    for x, y in tuple(dict.fromkeys(request.seeds))[:17]:
        if not 0 <= x < width or not 0 <= y < height:
            continue
        color = tuple(request.reference[y, x])
        if mask[y, x] and color in colors:
            continue
        colors.add(color)
        result = calculate(replace(request, seed=(x, y), seeds=()))
        if len(result) > 2:
            # Anti-aliased: the copies overlap at their soft edges, so the larger coverage wins.
            left, top, width_, height_ = result[1]
            window = mask[top : top + height_, left : left + width_]
            np.maximum(window, result[2], out=window)
            continue
        for row, left, right in result[0]:
            mask[row, left : right + 1] = 255
    spans = spans_from_mask(mask)
    bounds = _bounds_from_spans(spans)
    if request.anti_alias and request.mode == "Bucket" and bounds is not None:
        left, top, width_, height_ = bounds
        return spans, bounds, mask[top : top + height_, left : left + width_].copy()
    return spans, bounds
