"""Qt image composition for a four-corner raster selection."""

from __future__ import annotations

from itertools import pairwise

import cv2
import numpy as np
from numpy.typing import NDArray
from PySide6.QtCore import QRect
from PySide6.QtGui import QImage, QPainter

from .command_image_utils import _qimage_from_bgra
from .commands_selection_mask import UpdateSelectionMaskCommand
from .selection_clipboard import SelectionPayload
from .selection_projective import _mask_array


def composite_projective_qimage(
    image: QImage,
    payload: SelectionPayload,
    dest_image: NDArray[np.uint8],
    dest_mask: NDArray[np.uint8],
    dest_bounds: tuple[int, int, int, int],
    *,
    offset: tuple[int, int],
    binary: bool,
    duplicate: bool,
    additive: bool = False,
    replace_preview_backing: bool = False,
) -> bool:
    """Apply mask coverage with Qt's image compositor instead of full-frame float arrays."""
    height, width = dest_image.shape[:2]
    x = dest_bounds[0] - offset[0]
    y = dest_bounds[1] - offset[1]
    if (
        not duplicate
        and payload.bounds == dest_bounds
        and dest_bounds[2:] == (width, height)
        and dest_mask.shape == (height, width)
        and image.format() == QImage.Format.Format_ARGB32_Premultiplied
        and image.devicePixelRatio() == 1
        and _covers_entire_rect(payload.mask, width, height, binary=binary)
    ):
        # Clearing every covered pixel to transparent, then drawing with SourceOver
        # or Plus, is just replacement. Keep the destination coverage on the patch.
        patch = masked_projective_image(dest_image, dest_mask)
        return patch is not None and _replace_pixels(image, patch, x, y, replace_preview_backing)

    source_mask_qt = selection_cut_mask(payload, binary=binary)
    masked_image = masked_projective_image(dest_image, dest_mask)
    if source_mask_qt is None or masked_image is None:
        return False

    painter = QPainter(image)
    if not painter.isActive():
        return False
    offset_x, offset_y = offset
    if not duplicate:
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_DestinationOut)
        painter.drawImage(
            payload.bounds[0] - offset_x, payload.bounds[1] - offset_y, source_mask_qt
        )
    painter.setCompositionMode(
        QPainter.CompositionMode.CompositionMode_Plus
        if additive
        else QPainter.CompositionMode.CompositionMode_SourceOver
    )
    painter.drawImage(dest_bounds[0] - offset_x, dest_bounds[1] - offset_y, masked_image)
    painter.end()
    return True


def selection_cut_mask(payload: SelectionPayload, *, binary: bool) -> QImage | None:
    """Return the Alpha8 coverage that a moved selection removes from its layer."""
    if (
        not binary
        and isinstance(payload.mask, QImage)
        and payload.mask.format() == QImage.Format.Format_Alpha8
    ):
        return payload.mask
    source_mask = _mask_array(payload)
    if source_mask is None or not source_mask.size:
        return None
    if binary:
        _, source_mask = cv2.threshold(source_mask, 127, 255, cv2.THRESH_BINARY)
    return UpdateSelectionMaskCommand._numpy_to_qimage(
        source_mask, source_mask.shape[1], source_mask.shape[0]
    )


def _replace_pixels(image: QImage, patch: QImage, x: int, y: int, replace_backing: bool) -> bool:
    if (
        replace_backing
        and (x, y) == (0, 0)
        and image.size() == patch.size()
        and not image.paintingActive()
        and not image.colorCount()
    ):
        # The patch owns its pixels. The preview can adopt them without detaching
        # a full copy of the captured layer just to overwrite every pixel.
        patch.setColorSpace(image.colorSpace())
        patch.setDotsPerMeterX(image.dotsPerMeterX())
        patch.setDotsPerMeterY(image.dotsPerMeterY())
        patch.setOffset(image.offset())
        for key in image.textKeys():
            patch.setText(key, image.text(key))
        image.swap(patch)
        return True
    painter = QPainter(image)
    if not painter.isActive():
        return False
    painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
    painter.drawImage(x, y, patch)
    painter.end()
    return True


def _covers_entire_rect(mask: object, width: int, height: int, *, binary: bool) -> bool:
    if width <= 0 or height <= 0:
        return False
    if isinstance(mask, QImage):
        if (
            mask.format() != QImage.Format.Format_Alpha8
            or mask.devicePixelRatio() != 1
            or (mask.width(), mask.height()) != (width, height)
        ):
            return False
        # Ignore Qt's row padding. constBits leaves the captured selection shared.
        values = np.frombuffer(mask.constBits(), dtype=np.uint8)
        values = values.reshape(height, mask.bytesPerLine())[:, :width]
    elif isinstance(mask, np.ndarray) and mask.dtype == np.uint8 and mask.shape == (height, width):
        values = mask
    else:
        return False
    minimum = 128 if binary else 255
    # Irregular and feathered selections commonly have an empty corner.
    return bool(values[0, 0] >= minimum and values.min() >= minimum)


def masked_projective_image(
    dest_image: NDArray[np.uint8], dest_mask: NDArray[np.uint8]
) -> QImage | None:
    image = _qimage_from_bgra(dest_image, premultiplied=True)
    if image is None:
        return None
    if dest_mask.size and dest_mask.shape == dest_image.shape[:2]:
        if dest_mask[0, 0] == 255 and dest_mask.min() == 255:
            return image
        if (
            dest_mask.size >= 512 * 512
            and min(dest_mask.shape) >= 8
            and dest_mask.dtype == np.uint8
            and dest_mask.flags.c_contiguous
        ):
            return _mask_large_patch(image, dest_mask)
    mask = UpdateSelectionMaskCommand._numpy_to_qimage(
        dest_mask, dest_mask.shape[1], dest_mask.shape[0]
    )
    if mask is None:
        return None
    painter = QPainter(image)
    if not painter.isActive():
        return None
    painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_DestinationIn)
    painter.drawImage(0, 0, mask)
    painter.end()
    return image


def _mask_large_patch(image: QImage, coverage: NDArray[np.uint8]) -> QImage | None:
    height, width = coverage.shape
    # Qt reads the borrowed plane only while painting. The returned image owns its pixels.
    mask = QImage(coverage.data, width, height, coverage.strides[0], QImage.Format.Format_Alpha8)
    painter = QPainter(image)
    if not painter.isActive():
        return None
    painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_DestinationIn)
    if coverage[height // 2, width // 2] != 255:
        # Dense or feathered coverage usually needs painting across the whole patch.
        painter.drawImage(0, 0, mask)
    else:
        # Corner drags often leave the large center and several edge regions fully opaque.
        for top, bottom in pairwise((0, height // 8, height - height // 8, height)):
            for left, right in pairwise((0, width // 8, width - width // 8, width)):
                if coverage[top:bottom, left:right].min() != 255:
                    rect = QRect(left, top, right - left, bottom - top)
                    painter.drawImage(rect, mask, rect)
    painter.end()
    return image


def clear_qimage_with_mask(image: QImage, mask: QImage, x: int, y: int) -> bool:
    """Clear a temporary selection cut without converting the entire patch to floats."""
    painter = QPainter(image)
    if not painter.isActive():
        return False
    painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_DestinationOut)
    painter.drawImage(x, y, mask)
    painter.end()
    return True
