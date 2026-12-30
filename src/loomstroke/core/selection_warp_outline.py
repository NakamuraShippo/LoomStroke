"""Map a selection outline through a mesh or cage while its pixels are drawn on the GPU.

The outline of a raster selection consists of horizontal and vertical pixel edges.
A bilinear grid cell maps each such line linearly, so splitting the edges where they
cross grid lines and mapping the split points gives the exact image of the outline
under a mesh. A cage is represented by a finer grid of its forward map.
"""

from __future__ import annotations

import numpy as np
from numpy.typing import NDArray

# Each mapped point becomes one QPainterPath call on the UI thread during a drag.
MAX_OUTLINE_POINTS = 4096

Segments = NDArray[np.float64]
"""``(count, 4)`` axis-aligned ``x0, y0, x1, y1`` with ``x0 <= x1`` and ``y0 <= y1``."""


def rectangle_segments(width: int, height: int) -> Segments:
    """The four edges of the source rectangle, in the order of ``selection_outline_path``."""
    return np.asarray(
        (
            (0, 0, width, 0),
            (0, height, width, height),
            (0, 0, 0, height),
            (width, 0, width, height),
        ),
        dtype=np.float64,
    )


def outline_segments(
    selected: NDArray[np.bool_], limit: int = MAX_OUTLINE_POINTS
) -> Segments | None:
    """Return the pixel-edge runs of a selection, or ``None`` if empty or too intricate."""
    height, width = selected.shape
    if not selected.any():
        return None
    if selected.all():
        return rectangle_segments(width, height)
    # The corner toggles of selection_outline_path leave the two ends of each run.
    endpoints = np.zeros((height + 1, width + 1), dtype=bool)
    endpoints[:-1, :-1] = selected
    endpoints[1:, :-1] ^= selected
    endpoints[:-1, 1:] ^= selected
    endpoints[1:, 1:] ^= selected
    # Every corner ends one horizontal and one vertical run.
    if np.count_nonzero(endpoints) > limit:
        return None
    rows, cols = np.divmod(np.flatnonzero(endpoints), width + 1)
    horizontal = np.column_stack((cols[::2], rows[::2], cols[1::2], rows[::2]))
    order = np.lexsort((rows, cols))
    vertical_cols, vertical_rows = cols[order], rows[order]
    vertical = np.column_stack(
        (vertical_cols[::2], vertical_rows[::2], vertical_cols[::2], vertical_rows[1::2])
    )
    return np.asarray(np.concatenate((horizontal, vertical)), dtype=np.float64)


def split_on_grid(
    segments: Segments, size: tuple[int, int], divisions: tuple[int, int]
) -> tuple[NDArray[np.float64], NDArray[np.intp]]:
    """Insert the points where each segment crosses a grid line.

    Returns all points and the number of points of each segment, in order.
    """
    width, height = size
    columns, rows = divisions
    horizontal = segments[:, 1] == segments[:, 3]
    start = np.where(horizontal, segments[:, 0], segments[:, 1])
    end = np.where(horizontal, segments[:, 2], segments[:, 3])
    scale = np.where(horizontal, columns / width, rows / height)
    first = np.floor(start * scale) + 1
    interior = np.maximum(np.ceil(end * scale) - first, 0).astype(np.intp)
    counts = interior + 2
    owner = np.repeat(np.arange(len(segments)), counts)
    local = np.arange(int(counts.sum())) - np.repeat(np.cumsum(counts) - counts, counts)
    along = (first[owner] + local - 1) / scale[owner]
    along = np.where(local == 0, start[owner], along)
    along = np.where(local == counts[owner] - 1, end[owner], along)
    fixed = np.where(horizontal, segments[:, 1], segments[:, 0])[owner]
    across = horizontal[owner]
    points = np.column_stack((np.where(across, along, fixed), np.where(across, fixed, along)))
    return points, counts


def map_through_grid(
    points: NDArray[np.float64], grid: NDArray[np.float64], size: tuple[int, int]
) -> NDArray[np.float64]:
    """Interpolate source points bilinearly between the mapped grid points around them."""
    rows, columns = grid.shape[0] - 1, grid.shape[1] - 1
    u = np.clip(points[:, 0] * (columns / size[0]), 0, columns)
    v = np.clip(points[:, 1] * (rows / size[1]), 0, rows)
    i = np.minimum(np.floor(u).astype(np.intp), columns - 1)
    j = np.minimum(np.floor(v).astype(np.intp), rows - 1)
    fu, fv = (u - i)[:, None], (v - j)[:, None]
    top = (1 - fu) * grid[j, i] + fu * grid[j, i + 1]
    bottom = (1 - fu) * grid[j + 1, i] + fu * grid[j + 1, i + 1]
    return np.asarray((1 - fv) * top + fv * bottom, dtype=np.float64)


def mapped_outline(
    segments: Segments, grid: NDArray[np.float64], size: tuple[int, int]
) -> tuple[NDArray[np.float64], NDArray[np.intp]] | None:
    """Split and map ``segments``; ``None`` when the result is too long to draw per frame."""
    points, counts = split_on_grid(segments, size, (grid.shape[1] - 1, grid.shape[0] - 1))
    if len(points) > MAX_OUTLINE_POINTS:
        return None
    return map_through_grid(points, grid, size), counts
