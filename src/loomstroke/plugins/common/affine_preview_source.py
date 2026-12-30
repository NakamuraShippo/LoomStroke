"""Prepare unchanged selection pixels once for move and affine drag previews."""

from __future__ import annotations

import cv2
import numpy as np
from PySide6.QtGui import QImage

from loomstroke.core.selection_clipboard import SelectionPayload


class AffinePreviewSource:
    """Cache masked pixels without changing the input images' cache keys."""

    def __init__(self) -> None:
        self.clear()

    def clear(self) -> None:
        self._key: tuple[int, int] | None = None
        self._image: QImage | None = None
        self._mask: QImage | None = None
        self._masked: QImage | None = None
        self.uniform_coverage: int | None = None

    def coverage(self, payload: SelectionPayload) -> QImage:
        """The selection coverage alone: placing the selection needs no masked pixels."""
        image, mask = payload.image, payload.mask
        key = (image.cacheKey(), mask.cacheKey())
        if self._key == key and self._mask is not None:
            return self._mask

        coverage = mask.convertToFormat(QImage.Format.Format_Alpha8)
        uniform = None
        if image.size() == coverage.size():
            minimum, maximum, _min_pos, _max_pos = cv2.minMaxLoc(self._mask_pixels(coverage))
            if minimum == maximum:
                uniform = int(minimum)
        self._key = key
        self._image = QImage(image)
        self._mask = coverage
        self._masked = None
        self.uniform_coverage = uniform
        return coverage

    def get(self, payload: SelectionPayload) -> tuple[QImage, QImage]:
        coverage = self.coverage(payload)
        if self._masked is not None:
            return self._masked, coverage

        source = payload.image.convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
        uniform = self.uniform_coverage
        if uniform == 255:
            result = source
        else:
            result = source.copy()
            height, width = result.height(), result.width()
            pixels = np.frombuffer(result.bits(), np.uint8).reshape(height, result.bytesPerLine())
            pixels = pixels[:, : width * 4].reshape(height, width, 4)
            if uniform is not None:
                # Every BGRA component uses the same exact integer truncation.
                lookup = (np.arange(256, dtype=np.uint16) * uniform // 255).astype(np.uint8)
                cv2.LUT(pixels, lookup, pixels)
            else:
                self._apply_variable_coverage(pixels, self._mask_pixels(coverage))
        self._masked = result
        return result, coverage

    @staticmethod
    def _mask_pixels(coverage: QImage) -> np.ndarray:
        return np.frombuffer(coverage.constBits(), np.uint8).reshape(
            coverage.height(), coverage.bytesPerLine()
        )[:, : coverage.width()]

    @staticmethod
    def _apply_variable_coverage(pixels: np.ndarray, mask_pixels: np.ndarray) -> None:
        rows = min(pixels.shape[0], mask_pixels.shape[0])
        cols = min(pixels.shape[1], mask_pixels.shape[1])
        # Integer products preserve truncation and bound temporary storage to 256 rows.
        for start in range(0, rows, 256):
            stop = min(start + 256, rows)
            product = np.multiply(
                pixels[start:stop, :cols], mask_pixels[start:stop, :cols, None], dtype=np.uint16
            )
            product //= 255
            pixels[start:stop, :cols] = product
        pixels[rows:, :] = 0
        pixels[:, cols:] = 0
