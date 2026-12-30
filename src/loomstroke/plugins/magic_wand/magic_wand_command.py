"""Magic Wand selection command for undo/redo support."""

from __future__ import annotations

from typing import Any

import numpy as np
from PySide6.QtGui import QImage

from ...core.commands import (
    Command,
    DirtyRegion,
    SelectionOp,
    _is_qimage_layer,
    _resolve_target_layer,
)
from ...core.fill.flood_fill import _scanline_fill, _similar_pixels
from ...core.mask_coverage import mask_coverage_alpha8
from ...core.nonzero_checks import any_nonzero, nonzero_lines
from ...core.raster_selection_reference import raster_selection_reference
from .refinement_context import selection_key


class MagicWandCommand(Command):
    """Select contiguous colour region using flood fill algorithm."""

    _selection_only = True

    def __init__(
        self,
        layer_id: str | None,
        seed_x: int,
        seed_y: int,
        tolerance: int,
        operation: SelectionOp | str = SelectionOp.REPLACE,
        *,
        contiguous: bool = True,
        merge_key: str | None = None,
        capture_refinement: bool = False,
    ) -> None:
        super().__init__(merge_key=merge_key)
        self._layer_id = layer_id
        self._seed_x = seed_x
        self._seed_y = seed_y
        self._tolerance = tolerance
        self._contiguous = contiguous
        self._operation = (
            operation if isinstance(operation, SelectionOp) else SelectionOp(operation)
        )
        self._before_mask: QImage | None = None
        self._before_bounds: tuple[int, int, int, int] | None = None
        self.refinement_key: int | None = None
        self._capture_refinement = capture_refinement

    def apply(self, canvas: Any) -> bool:
        width, height = self._canvas_size(canvas)
        if width <= 0 or height <= 0:
            return False

        layer = _resolve_target_layer(canvas, self._layer_id)
        if layer is None:
            return False

        # ``_owner`` keeps the converted image alive while ``source`` views its pixels.
        source, _owner = self._layer_rgba(layer)
        if source is None or not (0 <= self._seed_x < width and 0 <= self._seed_y < height):
            return False
        stored = getattr(layer, "image", None) or getattr(layer, "qimage", None)
        projected = raster_selection_reference(
            canvas,
            layer,
            source,
            width,
            height,
            # ``source`` is then what Qt converted from premultiplied pixels.
            source_from_premultiplied=isinstance(_owner, QImage)
            and isinstance(stored, QImage)
            and stored.format() == QImage.Format.Format_ARGB32_Premultiplied,
        )
        if projected is None:
            return False
        reference, coverage = projected
        if not coverage[self._seed_y, self._seed_x]:
            return False

        # Save current selection for undo
        self._before_mask, self._before_bounds = self._read_selection(canvas)

        # Compare placed pixels and constrain connectivity to visible coverage.
        tolerance = max(0, min(int(self._tolerance), 255))
        matching = self._similar(reference, tolerance) & (coverage > 0)
        if self._contiguous:
            spans = _scanline_fill(matching, self._seed_x, self._seed_y)
            matching = self._span_mask(spans, height, width)
        new_mask = np.where(matching, coverage, np.uint8(0))

        # Compose with existing selection
        old_mask = self._selection_to_numpy(self._before_mask, width, height)
        composed = self._compose(old_mask, new_mask, self._operation)

        if not any_nonzero(composed):
            # No selection
            self._set_selection(canvas, None, None)
        else:
            bounds = self._mask_bounds(composed)
            qmask = self._numpy_to_qimage(composed)
            self._set_selection(canvas, qmask, bounds)

        if self._capture_refinement:
            self.refinement_key = selection_key(canvas)
            self._capture_refinement = False
        self._dirty_region = DirtyRegion(0, 0, width, height)
        self._executed = True
        return True

    def revert(self, canvas: Any) -> bool:
        if not self._executed:
            return False
        width, height = self._canvas_size(canvas)
        self._set_selection(canvas, self._before_mask, self._before_bounds)
        self.refinement_key = None
        self._dirty_region = DirtyRegion(0, 0, width, height)
        self._executed = False
        return True

    # --- helpers ---

    @staticmethod
    def _canvas_size(canvas: Any) -> tuple[int, int]:
        w = getattr(canvas, "_width", 0) or getattr(canvas, "width", 0)
        h = getattr(canvas, "_height", 0) or getattr(canvas, "height", 0)
        if callable(w):
            w = w()
        if callable(h):
            h = h()
        return int(w), int(h)

    @staticmethod
    def _layer_rgba(layer: Any) -> tuple[np.ndarray | None, Any]:
        """Straight RGBA of the layer and the object that owns its memory.

        A QImage layer is converted once and read in place, without a second copy.
        """
        native = getattr(layer, "native_cmyk", None)
        if native is not None:
            return native.snapshot().preview(), None
        if _is_qimage_layer(layer):
            img = getattr(layer, "image", None) or getattr(layer, "qimage", None)
            if img is None or img.isNull():
                return None, None
            rgba = img.convertToFormat(QImage.Format.Format_RGBA8888)
            rows = np.frombuffer(rgba.constBits(), np.uint8).reshape(
                rgba.height(), rgba.bytesPerLine()
            )
            return rows[:, : rgba.width() * 4].reshape(rgba.height(), rgba.width(), 4), rgba
        buf = getattr(layer, "buffer", None)
        if isinstance(buf, np.ndarray):
            return np.clip(buf, 0, 255).astype(np.uint8), None
        return None, None

    def _similar(self, reference: np.ndarray, tolerance: int) -> np.ndarray:
        """Pixels within ``tolerance`` of the seed colour, from the native kernel when usable."""
        seed = reference[self._seed_y, self._seed_x]
        if reference.ndim != 3 or reference.shape[2] != 4:
            return np.asarray(self._global_color_select(reference, tolerance) > 0)
        return np.asarray(_similar_pixels(reference, seed, tolerance), dtype=bool)

    @staticmethod
    def _span_mask(spans: Any, height: int, width: int) -> np.ndarray:
        """The pixels of the ``(y, x0, x1)`` spans as a bool mask.

        Setting each span's slice is faster than any whole-image pass at 8K: 8 ms for
        4,320 spans and 58 ms for 216,000, against 66-210 ms for a cumulative sum.
        """
        mask = np.zeros((height, width), dtype=bool)
        for y, x0, x1 in spans:
            mask[y, x0 : x1 + 1] = True
        return mask

    @staticmethod
    def _read_selection(canvas: Any) -> tuple[QImage | None, tuple[int, int, int, int] | None]:
        getter = getattr(canvas, "get_selection_mask", None)
        mask = getter() if callable(getter) else None
        bg = getattr(canvas, "get_selection_bounds", None)
        bounds = bg() if callable(bg) else None
        if bounds is not None:
            bounds = (bounds.x(), bounds.y(), bounds.width(), bounds.height())
        return mask, bounds

    @staticmethod
    def _set_selection(
        canvas: Any,
        mask: QImage | None,
        bounds: tuple[int, int, int, int] | None,
    ) -> None:
        setter = getattr(canvas, "set_selection_mask", None)
        if callable(setter):
            setter(mask, bounds=bounds)

    @staticmethod
    def _selection_to_numpy(mask: QImage | None, width: int, height: int) -> np.ndarray:
        if mask is None:
            return np.zeros((height, width), dtype=np.uint8)
        gray = mask_coverage_alpha8(mask)
        bits = gray.constBits()
        if hasattr(bits, "setsize"):
            bits.setsize(gray.bytesPerLine() * gray.height())
        arr = np.frombuffer(bits, dtype=np.uint8).reshape(gray.height(), gray.bytesPerLine())
        return arr[:, :width].copy()

    @staticmethod
    def _compose(old: np.ndarray, new: np.ndarray, op: SelectionOp) -> np.ndarray:
        if op == SelectionOp.REPLACE:
            return new
        if op == SelectionOp.ADD:
            return np.maximum(old, new)
        if op == SelectionOp.SUBTRACT:
            return np.clip(old.astype(np.int16) - new.astype(np.int16), 0, 255).astype(np.uint8)
        if op == SelectionOp.INTERSECT:
            return np.minimum(old, new)
        return new

    @staticmethod
    def _mask_bounds(mask: np.ndarray) -> tuple[int, int, int, int] | None:
        rows = np.flatnonzero(nonzero_lines(mask, 1))
        if len(rows) == 0:
            return None
        columns = np.flatnonzero(nonzero_lines(mask, 0))
        x0, x1 = int(columns[0]), int(columns[-1])
        y0, y1 = int(rows[0]), int(rows[-1])
        return (x0, y0, x1 - x0 + 1, y1 - y0 + 1)

    @staticmethod
    def _numpy_to_qimage(arr: np.ndarray) -> QImage:
        h, w = arr.shape[:2]
        img = QImage(w, h, QImage.Format.Format_Alpha8)
        stride = img.bytesPerLine()
        rows = np.frombuffer(img.bits(), dtype=np.uint8, count=stride * h).reshape(h, stride)
        rows[:, :w] = arr[:h, :w]
        return img

    def _global_color_select(self, reference: np.ndarray, tolerance: int) -> np.ndarray:
        """Select all pixels within tolerance of the seed color (non-contiguous)."""
        seed_color = reference[self._seed_y, self._seed_x]
        if reference.ndim == 3 and reference.shape[2] == 4:
            similar = _similar_pixels(reference, seed_color, tolerance)
        else:
            diff = np.abs(reference.astype(np.int16) - seed_color.astype(np.int16))
            similar = diff.max(axis=2) <= tolerance
        return np.where(similar, np.uint8(255), np.uint8(0))
