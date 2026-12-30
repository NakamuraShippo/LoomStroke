"""Triangle mesh of a cage's source rectangle for the injective cage map.

The rectangle is cut into a grid of at most ``MAX_CELLS`` cells along its long side.
Every cage vertex lies on the rectangle, so it becomes a boundary vertex of the mesh,
and every boundary vertex is fixed to its place on the destination cage. A cell is fanned
from one of its corners inside the rectangle: no triangle has three boundary vertices,
which no interior motion could keep from turning over at a reflex corner of the cage.

Only the boundary targets depend on the destination. A drag moves the destination of the
same source on every frame, so the rest of the mesh, and where each boundary vertex lies
on the source cage, are kept per source and shared read-only.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from functools import lru_cache

import numpy as np
from numpy.typing import NDArray

_Floats = NDArray[np.float64]

# Cells along the long side of the rectangle, and the smallest cell in pixels.
MAX_CELLS = 32
MIN_CELL = 4.0
# Cage vertices this close to a grid line, relative to the rectangle, share its vertex.
_SNAP = 1e-9
# Sources whose mesh is kept: a drag uses one; a commit beside it may use another.
_KEPT_SOURCES = 8


@dataclass(frozen=True, slots=True, eq=False)
class CageMesh:
    rest: _Floats
    """``n x 2`` vertex positions in the source rectangle."""
    triangles: NDArray[np.int32]
    """``m x 3`` vertex indices, counterclockwise in ``rest`` (positive cross product)."""
    boundary: NDArray[np.int32]
    """Indices of the vertices on the rectangle."""
    targets: _Floats
    """Destination of each boundary vertex, on the destination cage."""


def _ticks(length: float, cells: int) -> list[float]:
    return [length * index / cells for index in range(cells + 1)]


def _side_extras(
    points: _Floats, ticks: list[float], axis: int, value: float, length: float
) -> dict[int, list[float]]:
    """Cage vertices on one side of the rectangle that fall between grid ticks."""
    tolerance = _SNAP * max(length, 1.0)
    extras: dict[int, list[float]] = {}
    for point in points:
        if abs(point[1 - axis] - value) > tolerance:
            continue
        coordinate = float(point[axis])
        cell = min(max(int(np.searchsorted(ticks, coordinate)) - 1, 0), len(ticks) - 2)
        if min(abs(coordinate - ticks[cell]), abs(coordinate - ticks[cell + 1])) <= tolerance:
            continue
        if coordinate not in extras.setdefault(cell, []):
            extras[cell].append(coordinate)
    for values in extras.values():
        values.sort()
    return extras


def _boundary_edges(
    source: _Floats, points: _Floats, size: float
) -> tuple[NDArray[np.intp], _Floats]:
    """The source cage edge each point lies on, and the fraction along it."""
    tolerance = _SNAP * max(size, 1.0)
    edges = np.empty(len(points), dtype=np.intp)
    fractions = np.empty(len(points), dtype=np.float64)
    count = len(source)
    for index, point in enumerate(points):
        for edge in range(count):
            start, end = source[edge], source[(edge + 1) % count]
            direction = end - start
            length = float(direction @ direction)
            if length == 0.0:
                continue
            offset = point - start
            t = float(offset @ direction) / length
            cross = direction[0] * offset[1] - direction[1] * offset[0]
            span = math.sqrt(length)
            if (
                -tolerance <= t * span
                and (t - 1.0) * span <= tolerance
                and abs(cross) / span <= tolerance
            ):
                edges[index] = edge
                fractions[index] = min(max(t, 0.0), 1.0)
                break
        else:
            raise ValueError("a boundary vertex is not on the source cage")
    return edges, fractions


def _boundary_targets(dest: _Floats, edges: NDArray[np.intp], fractions: _Floats) -> _Floats:
    """Place points at the same fraction of the destination edge as on the source cage."""
    start = dest[edges]
    end = dest[(edges + 1) % len(dest)]
    targets: _Floats = start + fractions[:, None] * (end - start)
    at_end = fractions == 1.0
    targets[at_end] = end[at_end]
    return targets


def build_cage_mesh(source: _Floats, dest: _Floats, width: int, height: int) -> CageMesh:
    """Mesh ``[0, width] x [0, height]`` for the cage ``source`` (on the rectangle) to ``dest``.

    ``rest``, ``triangles`` and ``boundary`` are shared by every call with the same source
    and are read-only.
    """
    points = np.ascontiguousarray(source, dtype=np.float64)
    rest, faces, boundary, edges, fractions = _source_mesh(
        points.tobytes(), len(points), int(width), int(height)
    )
    targets = _boundary_targets(np.asarray(dest, dtype=np.float64), edges, fractions)
    return CageMesh(rest=rest, triangles=faces, boundary=boundary, targets=targets)


@lru_cache(maxsize=_KEPT_SOURCES)
def _source_mesh(
    source_bytes: bytes, count: int, width: int, height: int
) -> tuple[_Floats, NDArray[np.int32], NDArray[np.int32], NDArray[np.intp], _Floats]:
    source = np.frombuffer(source_bytes, dtype=np.float64).reshape(count, 2)
    long_side = max(width, height)
    cells = max(2, min(MAX_CELLS, math.ceil(long_side / MIN_CELL)))
    cell = long_side / cells
    nx, ny = max(2, math.ceil(width / cell)), max(2, math.ceil(height / cell))
    xs, ys = _ticks(float(width), nx), _ticks(float(height), ny)
    vertices: list[tuple[float, float]] = [(x, y) for y in ys for x in xs]

    def grid(i: int, j: int) -> int:
        return j * (nx + 1) + i

    def added(points: list[float], fixed: float, axis: int) -> list[int]:
        start = len(vertices)
        for value in points:
            vertices.append((value, fixed) if axis == 0 else (fixed, value))
        return list(range(start, len(vertices)))

    top = _side_extras(source, xs, 0, 0.0, width)
    bottom = _side_extras(source, xs, 0, float(height), width)
    left = _side_extras(source, ys, 1, 0.0, height)
    right = _side_extras(source, ys, 1, float(width), height)
    top_ids = {cell: added(values, 0.0, 0) for cell, values in top.items()}
    bottom_ids = {cell: added(values, float(height), 0) for cell, values in bottom.items()}
    left_ids = {cell: added(values, 0.0, 1) for cell, values in left.items()}
    right_ids = {cell: added(values, float(width), 1) for cell, values in right.items()}

    def interior(i: int, j: int) -> bool:
        return 0 < i < nx and 0 < j < ny

    triangles: list[tuple[int, int, int]] = []
    for j in range(ny):
        for i in range(nx):
            corners = ((i, j), (i + 1, j), (i + 1, j + 1), (i, j + 1))
            ring: list[int] = [grid(i, j)]
            ring += top_ids.get(i, []) if j == 0 else []
            ring.append(grid(i + 1, j))
            ring += right_ids.get(j, []) if i + 1 == nx else []
            ring.append(grid(i + 1, j + 1))
            ring += bottom_ids.get(i, [])[::-1] if j + 1 == ny else []
            ring.append(grid(i, j + 1))
            ring += left_ids.get(j, [])[::-1] if i == 0 else []
            inner = [grid(*c) for c in corners if interior(*c)]
            if len(inner) == 4:
                # Alternate the diagonals so that mirrored cages give mirrored meshes.
                apex = grid(i, j) if (i + j) % 2 == 0 else grid(i + 1, j)
            else:
                apex = inner[0]
            start = ring.index(apex)
            fan = ring[start + 1 :] + ring[:start]
            triangles += [(apex, fan[k], fan[k + 1]) for k in range(len(fan) - 1)]

    rest = np.asarray(vertices, dtype=np.float64)
    faces = np.asarray(triangles, dtype=np.int32)
    a, b, c = rest[faces[:, 0]], rest[faces[:, 1]], rest[faces[:, 2]]
    cross = (b[:, 0] - a[:, 0]) * (c[:, 1] - a[:, 1]) - (b[:, 1] - a[:, 1]) * (c[:, 0] - a[:, 0])
    flipped = cross < 0
    faces[flipped] = faces[flipped][:, [0, 2, 1]]
    on_side = (
        (rest[:, 0] == 0.0)
        | (rest[:, 0] == float(width))
        | (rest[:, 1] == 0.0)
        | (rest[:, 1] == float(height))
    )
    boundary = np.flatnonzero(on_side).astype(np.int32)
    edges, fractions = _boundary_edges(source, rest[boundary], float(long_side))
    for array in (rest, faces, boundary, edges, fractions):
        array.setflags(write=False)
    return rest, faces, boundary, edges, fractions
