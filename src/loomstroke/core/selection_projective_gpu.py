"""Inverse homographies and GPU-resident frames for four-corner selection previews.

The committed transform samples with ``cv2.warpPerspective``. A preview frame carries
the same matrix, inverted, so a shader can map each layer texel back to the source.
"""

from __future__ import annotations

import itertools
import math
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

import cv2
import numpy as np
from numpy.typing import NDArray

from .selection_projective import Quad, valid_quad

# QImage.cacheKey() stays below 2**64. Display keys above it never alias an image.
_DISPLAY_KEYS = itertools.count(1 << 64)
# The CPU warp rejects larger destinations; previews mirror that limit.
MAX_DESTINATION_PIXELS = 100_000_000
# Below this the projective denominator is treated as the line at infinity.
_MIN_CONDITION = 1e-12


def next_display_key() -> int:
    """Return a unique key for one displayed preview frame."""
    return next(_DISPLAY_KEYS)


@dataclass(frozen=True, slots=True)
class ProjectiveGeometry:
    """Index-space mapping from source pixels to canvas pixels for one quad."""

    forward: NDArray[np.float64]
    inverse: NDArray[np.float64]
    bounds: tuple[int, int, int, int]


def projective_geometry(width: int, height: int, quad: Quad) -> ProjectiveGeometry | None:
    """Match ``warp_selection_payload``: pixel ``i`` has its center at ``i + 0.5``.

    Returns ``None`` for crossed, collapsed, non-finite, or oversized quads, the same
    cases in which the CPU sampler returns no pixels.
    """
    if width < 1 or height < 1 or not valid_quad(quad):
        return None
    source = np.asarray(((0, 0), (width, 0), (width, height), (0, height)), dtype=np.float32)
    dest = np.asarray(quad, dtype=np.float32)
    x0 = math.floor(float(np.min(dest[:, 0])))
    y0 = math.floor(float(np.min(dest[:, 1])))
    x1 = math.ceil(float(np.max(dest[:, 0])))
    y1 = math.ceil(float(np.max(dest[:, 1])))
    if x1 <= x0 or y1 <= y0 or (x1 - x0) * (y1 - y0) > MAX_DESTINATION_PIXELS:
        return None
    forward = cv2.getPerspectiveTransform(source - 0.5, dest - 0.5).astype(np.float64)
    inverse = invert_homography(forward)
    if inverse is None:
        return None
    return ProjectiveGeometry(forward, inverse, (x0, y0, x1, y1))


def invert_homography(matrix: NDArray[np.float64]) -> NDArray[np.float64] | None:
    """Invert a 3x3 homography, rejecting singular or non-finite matrices."""
    if matrix.shape != (3, 3) or not np.isfinite(matrix).all():
        return None
    scale = float(np.max(np.abs(matrix)))
    if scale <= 0.0:
        return None
    determinant = float(np.linalg.det(matrix / scale))
    if not math.isfinite(determinant) or abs(determinant) < _MIN_CONDITION:
        return None
    inverse = np.linalg.inv(matrix)
    return inverse if np.isfinite(inverse).all() else None


def texel_inverse(inverse: NDArray[np.float64], offset: tuple[int, int]) -> NDArray[np.float64]:
    """Fold the layer offset into the inverse so a shader works in small texel numbers."""
    shift = np.array(((1.0, 0.0, offset[0]), (0.0, 1.0, offset[1]), (0.0, 0.0, 1.0)))
    return inverse @ shift


def edge_homography(width: int, height: int, quad: Quad) -> NDArray[np.float64]:
    """Map pixel-edge coordinates of the source rectangle to the quad's corners."""
    source = np.asarray(((0, 0), (width, 0), (width, height), (0, height)), dtype=np.float32)
    return cv2.getPerspectiveTransform(source, np.asarray(quad, dtype=np.float32))


@dataclass(frozen=True, slots=True, eq=False)
class ProjectiveGpuSource:
    """Selected pixels for one transform session, uploaded to the GPU once."""

    key: int
    pixels: NDArray[np.uint8]
    """Premultiplied BGRA, C-contiguous, (height, width, 4)."""
    mask: NDArray[np.uint8]
    """Selection coverage, C-contiguous, (height, width)."""
    binary: bool

    @property
    def size(self) -> tuple[int, int]:
        return int(self.mask.shape[1]), int(self.mask.shape[0])


@dataclass(frozen=True, slots=True, eq=False)
class ProjectiveGpuFrame:
    """One drag position: the layer image is the base, the warp is drawn on the GPU."""

    source: ProjectiveGpuSource
    base_key: int
    inverse: NDArray[np.float64]
    """Canvas pixel index to source pixel index."""
    bounds: tuple[int, int, int, int]
    """Canvas-space ``(x0, y0, x1, y1)`` the warped pixels can touch."""
    materialize: Callable[[], Any | None]
    """Return the CPU-composed frame for consumers that cannot draw on the GPU."""
    resident_version: int | None = None
    """Draw over the layer's resident texture of this version, the layer before its cut."""
    uncut_base: Callable[[], Any] | None = None
    """The uncut layer image to upload when that texture is not resident."""
    hole: tuple[int, int] | None = None
    """Canvas origin of the source mask cut from an uncut base (``None``: duplicate)."""


def materialize_projective_layers(layers: tuple | list) -> tuple:
    """Replace GPU preview layers with CPU-composed pixels for a CPU flatten."""

    def visit(layer: Any) -> Any:
        frame = getattr(layer, "projective_preview", None)
        if frame is not None:
            composed = frame.materialize()
            if composed is None:
                return replace(layer, projective_preview=None)
            return replace(
                layer,
                image=composed.image,
                offset_x=composed.offset_x,
                offset_y=composed.offset_y,
                projective_preview=None,
            )
        children = getattr(layer, "children", None)
        if children:
            return replace(layer, children=[visit(child) for child in children])
        return layer

    return tuple(visit(layer) for layer in layers)
