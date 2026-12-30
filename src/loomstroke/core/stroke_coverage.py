"""First-touch pixels and accumulated paint for one live or replayed stroke.

Coordinates belong to the document (or the placed layer for a local edit).
Backing-image growth and the history capture's flushes do not move these tiles.
Only the command rectangle travels to and from the engine.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import replace
from typing import Any, TypeVar

import numpy as np
from numpy.typing import NDArray
from PySide6.QtCore import QRect
from PySide6.QtGui import QImage

from loomstroke.engine.stroke import composite_stroke

from .canvas_stroke_target_service import selection_alpha_in_rect
from .command_image_utils import _ensure_qimage_premultiplied, _qimage_to_numpy_view

_T = TypeVar("_T")
_SIDE = 128
_Slice = tuple[slice, slice]


def stroke_state(canvas: Any, key: tuple, factory: Callable[[], _T]) -> _T:
    """A standalone command is a complete stroke. Never revive a superseded base."""
    if not getattr(canvas, "_in_transaction", False):
        return factory()
    current = getattr(canvas, "_stroke_coverage", None)
    if current is None or current[0] != key:
        current = (key, factory())
        canvas._stroke_coverage = current
    return current[1]


def stroke_opacity(brush: Any) -> float:
    """Keep the explicit colour alpha override of the tipless pen."""
    color = getattr(brush, "color", None)
    value = color[3] / 255.0 if color and len(color) >= 4 else getattr(brush, "opacity", 1.0)
    return max(0.0, min(1.0, float(value)))


def flow_brush(brush: Any) -> Any:
    """Give the existing line primitive the per-segment strength only."""
    flow = max(0.0, min(1.0, float(getattr(brush, "flow", 1.0))))
    return replace(brush, color=brush.color[:3], opacity=flow)


def _pieces(bounds: QRect) -> Iterator[tuple[tuple[int, int], _Slice, _Slice]]:
    x, y, width, height = bounds.getRect()
    for top in range(y // _SIDE * _SIDE, y + height, _SIDE):
        a, b = max(top, y), min(top + _SIDE, y + height)
        for left in range(x // _SIDE * _SIDE, x + width, _SIDE):
            c, d = max(left, x), min(left + _SIDE, x + width)
            patch = (slice(a - y, b - y), slice(c - x, d - x))
            tile = (slice(a - top, b - top), slice(c - left, d - left))
            yield (left, top), patch, tile


class StrokeCoverage:
    """Sparse stroke buffer. A tile can contain partially captured rectangles."""

    def __init__(self, *, retain: bool = True) -> None:
        self._retain = retain
        self._paint: dict[tuple[int, int], NDArray[np.uint8]] = {}
        self._bases: dict[tuple[int, int], tuple[NDArray[Any], ...]] = {}

    def originals(self, bounds: QRect, *arrays: NDArray[Any]) -> tuple[NDArray[Any], ...]:
        """Return detached original pixels, capturing only newly visited parts."""
        result = tuple(array.copy() for array in arrays)
        if not self._retain or not arrays:
            return result
        for key, patch, tile in _pieces(bounds):
            if key not in self._bases:
                self._bases[key] = (
                    np.zeros((_SIDE, _SIDE), dtype=bool),
                    *(np.empty((_SIDE, _SIDE, *a.shape[2:]), dtype=a.dtype) for a in arrays),
                )
            seen, *buffers = self._bases[key]
            captured = seen[tile]
            for base, dest in zip(buffers, result, strict=True):
                where = captured if dest.ndim == 2 else captured[..., None]
                np.copyto(dest[patch], base[tile], where=where)
                base[tile] = dest[patch]
            captured.fill(True)
        return result

    def read(self, bounds: QRect, *arrays: NDArray[Any]) -> tuple[NDArray[Any], ...]:
        paint = np.zeros((bounds.height(), bounds.width(), 4), dtype=np.uint8)
        if self._paint:
            for key, patch, tile in _pieces(bounds):
                if key in self._paint:
                    paint[patch] = self._paint[key][tile]
        return paint, *self.originals(bounds, *arrays)

    def write(self, bounds: QRect, coverage: NDArray[np.uint8]) -> None:
        if not self._retain:
            return
        for key, patch, tile in _pieces(bounds):
            if key not in self._paint:
                self._paint[key] = np.zeros((_SIDE, _SIDE, 4), dtype=np.uint8)
            self._paint[key][tile] = coverage[patch]

    def finish(
        self,
        bounds: QRect,
        coverage: NDArray[np.uint8],
        original: NDArray[np.uint8],
        opacity: float,
        *,
        erase: bool = False,
        mask: QImage | NDArray[np.float32] | None = None,
    ) -> NDArray[np.uint8]:
        if isinstance(mask, QImage):
            mask, _ = selection_alpha_in_rect(mask, mask.rect())
        composite_stroke(original, coverage, opacity, erase=erase, mask=mask)
        self.write(bounds, coverage)
        return original


def rgb_coverage(canvas: Any, layer: Any, operation: str, opacity: float) -> StrokeCoverage:
    if not getattr(canvas, "_in_transaction", False):
        return StrokeCoverage(retain=False)
    key = (operation, layer.id, canvas._mask_edit_flag, opacity)
    return stroke_state(canvas, key, StrokeCoverage)


def rgb_patch(layer: Any, local: QRect) -> NDArray[np.uint8]:
    """Writable view of just the current command's backing pixels."""
    view = _qimage_to_numpy_view(_ensure_qimage_premultiplied(layer))
    if view is None:
        raise ValueError("Stroke target has no writable BGRA pixels")
    return view[local.top() : local.bottom() + 1, local.left() : local.right() + 1]
