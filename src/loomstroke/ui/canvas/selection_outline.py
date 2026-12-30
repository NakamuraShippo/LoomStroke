"""Trace a raster selection as ordered, horizontal and vertical dash segments."""

import math
from collections.abc import Iterator
from typing import Any

import numpy as np
from numpy.typing import NDArray
from PySide6.QtCore import QRect, QRectF
from PySide6.QtGui import QImage, QPainter, QPainterPath, QTransform


def _paired_runs(
    lines: NDArray[np.intp], positions: NDArray[np.intp]
) -> Iterator[tuple[int, int, int]]:
    return zip(lines[::2].tolist(), positions[::2].tolist(), positions[1::2].tolist(), strict=True)


def _edge_runs(endpoints: NDArray[np.bool_]) -> Iterator[tuple[int, int, int]]:
    """Yield (row, start, end) runs; limit temporary storage for noisy masks."""
    height, width = endpoints.shape
    for first_row in range(0, height, 128):
        pairs = np.flatnonzero(endpoints[first_row : first_row + 128]).reshape(-1, 2)
        rows, starts = np.divmod(pairs[:, 0], width)
        ends = pairs[:, 1] % width
        yield from zip((rows + first_row).tolist(), starts.tolist(), ends.tolist(), strict=True)


def selection_outline_path(selected: NDArray[np.bool_], x: int, y: int) -> QPainterPath | None:
    height, width = selected.shape
    path = QPainterPath()
    if np.all(selected):
        # Separate subpaths preserve each edge's dash phase.
        for start, end in (
            ((x, y), (x + width, y)),
            ((x, y + height), (x + width, y + height)),
            ((x, y), (x, y + height)),
            ((x + width, y), (x + width, y + height)),
        ):
            path.moveTo(*start)
            path.lineTo(*end)
        return path
    if not np.any(selected):
        return None

    # Each selected pixel toggles its four corners. At shared vertices the
    # toggles cancel along straight edges, leaving the two ends of every run.
    endpoints = np.zeros((height + 1, width + 1), dtype=bool)
    endpoints[:-1, :-1] = selected
    endpoints[1:, :-1] ^= selected
    endpoints[:-1, 1:] ^= selected
    endpoints[1:, 1:] ^= selected

    # Four-corner drags usually move only a few hundred corners of the
    # pixel outline. Sort those corners instead of scanning a 4K page by column.
    # Keep the bounded, striped traversal for intricate selections.
    if endpoints.size >= 1024**2 and np.count_nonzero(endpoints) <= 65_536:
        rows, cols = np.divmod(np.flatnonzero(endpoints), width + 1)
        column_order = cols.argsort(kind="stable")
        horizontal = _paired_runs(rows, cols)
        vertical = _paired_runs(cols[column_order], rows[column_order])
    else:
        horizontal = _edge_runs(endpoints)
        vertical = _edge_runs(endpoints.T)
    for row, start, end in horizontal:
        path.moveTo(x + start, y + row)
        path.lineTo(x + end, y + row)
    for col, start, end in vertical:
        path.moveTo(x + col, y + start)
        path.lineTo(x + col, y + end)
    return path


# Device pixels kept outside the visible area, so cut edges stay off screen.
_VIEW_MARGIN_PX = 4
# The visible area is rounded out to tiles of about this many device pixels, so a
# short pan reuses the cached outline instead of tracing it again.
_VIEW_TILE_PX = 256
_MIN_TILE = 32
# Returned when no part of the selection bounds is on screen.
OUTLINE_HIDDEN = QPainterPath()


def _shrink_rows(values: NDArray[Any], start: int, factor: int, count: int) -> NDArray[Any]:
    # Row r of ``values`` belongs to block (start + r) // factor; blocks it does not
    # reach stay zero. Each pass reads every factor-th row in place, with no padded copy.
    out = np.zeros((count, *values.shape[1:]), dtype=values.dtype)
    for phase in range(factor):
        first = (phase - start) % factor
        rows = values[first::factor]
        if len(rows):
            block = (start + first) // factor
            target = out[block : block + len(rows)]
            np.maximum(target, rows, out=target)
    return out


def block_max(
    values: NDArray[Any],
    factor: int,
    offset: tuple[int, int] = (0, 0),
    shape: tuple[int, int] | None = None,
) -> NDArray[Any]:
    """Shrink by ``factor`` keeping the largest value of each block.

    ``values`` starts ``offset`` (rows, columns) pixels into a grid of ``shape``
    blocks; blocks it does not cover are zero. Without them the shape must be a
    multiple of ``factor``.
    """
    if factor <= 1:
        return values
    height, width = values.shape
    rows_offset, columns_offset = offset
    if shape is None:
        shape = (
            -(-(rows_offset + height) // factor),
            -(-(columns_offset + width) // factor),
        )
    if offset == (0, 0) and (height, width) == (shape[0] * factor, shape[1] * factor):
        # Aligned: the maximum of every factor-th row, then column, reads the array once.
        rows = np.maximum.reduce([values[phase::factor] for phase in range(factor)])
        return np.asarray(np.maximum.reduce([rows[:, phase::factor] for phase in range(factor)]))
    rows = _shrink_rows(values, rows_offset, factor, shape[0])
    return _shrink_rows(rows.T, columns_offset, factor, shape[1]).T


def block_any(selected: NDArray[np.bool_], factor: int) -> NDArray[np.bool_]:
    """Shrink by ``factor`` keeping a block if any pixel in it is selected.

    The shape must be a multiple of ``factor``. A one-pixel selection line stays
    visible because its blocks remain selected.
    """
    return block_max(selected, factor)


def _snap_out(rect: QRect, step: int) -> QRect:
    left = (rect.left() // step) * step
    top = (rect.top() // step) * step
    right = -((-(rect.right() + 1)) // step) * step
    bottom = -((-(rect.bottom() + 1)) // step) * step
    return QRect(left, top, right - left, bottom - top)


def _alpha8_rows(mask: QImage) -> tuple[QImage, NDArray[np.uint8]] | None:
    # constBits keeps cacheKey(); writable bits() would make every repaint retrace.
    image = mask
    if image.format() != QImage.Format.Format_Alpha8:
        image = image.convertToFormat(QImage.Format.Format_Alpha8)
    stride, height = image.bytesPerLine(), image.height()
    bits = image.constBits()
    if bits is None:
        return None
    try:
        rows = np.frombuffer(bits, dtype=np.uint8, count=stride * height).reshape(height, stride)
    except (TypeError, ValueError):
        return None
    return image, rows


class ViewportSelectionOutline:
    """Trace only the on-screen part of a selection, at most at screen resolution.

    ``outline`` returns a path in canvas coordinates, ``OUTLINE_HIDDEN`` when the
    selection is off screen, or ``None`` when the caller should trace the whole
    mask instead (an unusable transform, or no selected pixel near the view).
    """

    def __init__(self) -> None:
        self._key: tuple[Any, ...] | None = None
        self._path: QPainterPath | None = None

    def clear(self) -> None:
        self._key = None
        self._path = None

    def outline(self, painter: QPainter, mask: QImage, bounds: QRect) -> QPainterPath | None:
        view = self._view(painter)
        if view is None:
            return None
        visible, scale, dpr = view
        region = bounds.intersected(mask.rect())
        if region.isEmpty():
            return None
        device_scale = scale * dpr
        margin = math.ceil(_VIEW_MARGIN_PX / device_scale) + 1
        visible = visible.adjusted(-margin, -margin, margin, margin).intersected(region)
        if visible.isEmpty():
            return OUTLINE_HIDDEN
        factor = 1 if scale >= 1.0 else max(1, math.floor(1.0 / device_scale))
        tile = factor * max(
            math.ceil(_MIN_TILE / factor), math.ceil(_VIEW_TILE_PX / (factor * device_scale))
        )
        area = _snap_out(_snap_out(visible, tile).intersected(region), factor)
        key = (mask.cacheKey(), region.getRect(), area.getRect(), factor)
        if self._key == key:
            return self._path
        path = self._trace(mask, region, area, factor)
        if path is None and not area.contains(region):
            # No selected pixel near the view, so no edge can be on screen.
            path = OUTLINE_HIDDEN
        self._key, self._path = key, path
        return path

    @staticmethod
    def _view(painter: QPainter) -> tuple[QRect, float, float] | None:
        transform = painter.combinedTransform()
        if transform.type() == QTransform.TransformationType.TxProject:
            return None
        inverse, invertible = transform.inverted()
        if not invertible:
            return None
        scale = math.sqrt(
            abs(transform.m11() * transform.m22() - transform.m12() * transform.m21())
        )
        device = painter.device()
        if device is None or not math.isfinite(scale) or scale <= 0.0:
            return None
        dpr = float(device.devicePixelRatioF()) or 1.0
        mapped = inverse.mapRect(QRectF(0.0, 0.0, device.width(), device.height()))
        values = (mapped.left(), mapped.top(), mapped.right(), mapped.bottom())
        if not all(math.isfinite(value) for value in values) or max(map(abs, values)) > 1e9:
            return None
        left, top = math.floor(mapped.left()), math.floor(mapped.top())
        right, bottom = math.ceil(mapped.right()), math.ceil(mapped.bottom())
        return QRect(left, top, right - left, bottom - top), scale, dpr

    @staticmethod
    def _trace(mask: QImage, region: QRect, area: QRect, factor: int) -> QPainterPath | None:
        source = _alpha8_rows(mask)
        if source is None:
            return None
        _, rows = source
        inside = area.intersected(region)
        source_rows = rows[inside.top() : inside.bottom() + 1, inside.left() : inside.right() + 1]
        if factor == 1:
            selected = np.zeros((area.height(), area.width()), dtype=bool)
            selected[
                inside.top() - area.top() : inside.bottom() + 1 - area.top(),
                inside.left() - area.left() : inside.right() + 1 - area.left(),
            ] = (
                source_rows > 127
            )
            return selection_outline_path(selected, area.x(), area.y())
        # A block is selected when any pixel is, which is when its largest value is.
        blocks = block_max(
            source_rows,
            factor,
            (inside.top() - area.top(), inside.left() - area.left()),
            (area.height() // factor, area.width() // factor),
        )
        path = selection_outline_path(blocks > 127, 0, 0)
        if path is None:
            return None
        return QTransform(factor, 0.0, 0.0, factor, area.x(), area.y()).map(path)
