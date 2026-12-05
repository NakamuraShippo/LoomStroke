"""Trace a raster selection as ordered, horizontal and vertical dash segments."""

from collections.abc import Iterator

import numpy as np
from numpy.typing import NDArray
from PySide6.QtGui import QPainterPath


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
