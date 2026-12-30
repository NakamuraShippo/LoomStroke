"""Commit an affine selection transform with a high-quality kernel."""

from __future__ import annotations

import numpy as np
from numpy.typing import NDArray

from .command_image_utils import _affine_bounds
from .geometry import Affine2D
from .selection_clipboard import SelectionPayload
from .selection_projective import read_selection_pixels
from .selection_resample import (
    affine_homography,
    high_quality,
    integer_translation,
    resample_homography,
)
from .transform_resample_kernel import ResampleKernel

Raster = tuple[NDArray[np.uint8], NDArray[np.uint8], tuple[int, int, int, int]]


def resample_affine_payload(
    payload: SelectionPayload,
    transform: Affine2D,
    *,
    premultiplied: bool,
    mask_mode: str,
    canvas_size: tuple[int, int] | None,
    kernel: ResampleKernel,
) -> Raster | None:
    """Return the transformed pixels, selection and bounds, or None for the bilinear tiers.

    The bounds are those of the bilinear tiers, clipped to ``canvas_size`` when given. A
    move by whole pixels stays with the tiers, which copy it exactly.
    """
    if not high_quality(kernel) or integer_translation(transform):
        return None
    with read_selection_pixels(payload, premultiplied=premultiplied) as (image, mask):
        if image is None or mask is None or image.shape[:2] != mask.shape or 0 in mask.shape:
            return None
        height, width = mask.shape
        bounds = _affine_bounds(transform, width, height)
        if bounds is None:
            return None
        x, y, w, h = bounds
        if canvas_size is not None:
            right, bottom = min(x + w, canvas_size[0]), min(y + h, canvas_size[1])
            x, y = max(0, x), max(0, y)
            w, h = right - x, bottom - y
        if w <= 0 or h <= 0 or w * h > 100_000_000:
            return None
        mapping = affine_homography(transform, (x, y), (w, h))
        sampled = mapping and resample_homography(
            image, mask, kernel, mapping, premultiplied=premultiplied, mask_mode=mask_mode
        )
        if not sampled:
            return None
        return sampled[0], sampled[1], (x, y, w, h)
