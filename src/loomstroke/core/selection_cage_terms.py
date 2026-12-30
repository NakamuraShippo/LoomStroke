"""Per-triangle terms of a cage mesh that the fold-free solvers share."""

from __future__ import annotations

import numpy as np
from numpy.typing import NDArray

_Floats = NDArray[np.float64]
_Indices = NDArray[np.int32]


def band_order(rest: _Floats, free: _Indices) -> _Indices:
    """Order free vertices along the rectangle's longer side, for a narrow band matrix."""
    span = rest[free].max(axis=0) - rest[free].min(axis=0) if free.size else np.zeros(2)
    major = 0 if span[0] >= span[1] else 1
    keys = (rest[free, 1 - major], rest[free, major])
    order: _Indices = free[np.lexsort(keys)].astype(np.int32)
    return order


class MeshTerms:
    """What every iteration reuses: areas, shape gradients and the free unknowns."""

    def __init__(self, reference: _Floats, triangles: _Indices, free: _Indices) -> None:
        self.triangles = triangles
        a, b, c = (reference[triangles[:, k]] for k in range(3))
        e1, e2 = b - a, c - a
        det = e1[:, 0] * e2[:, 1] - e2[:, 0] * e1[:, 1]
        inverse = 1.0 / det
        # Rows of the inverse edge matrix: the gradients of the second and third vertex.
        self.inverse = np.stack(
            (
                e2[:, 1] * inverse,
                -e2[:, 0] * inverse,
                -e1[:, 1] * inverse,
                e1[:, 0] * inverse,
            ),
            axis=1,
        )
        self.area = 0.5 * det
        self.total_area = float(self.area.sum())
        gb, gc = self.inverse[:, 0:2], self.inverse[:, 2:4]
        self.gradients = np.stack((-(gb + gc), gb, gc), axis=1)  # m x 3 x 2
        self.position = np.full(len(reference), -1, np.int64)
        self.position[free] = np.arange(len(free))
        self.free = free
        self.unknowns = 2 * len(free)
        rows = self.position[triangles]
        spread = 0
        for v in range(3):
            for u in range(3):
                both = (rows[:, v] >= 0) & (rows[:, u] >= 0)
                if both.any():
                    spread = max(spread, int(np.abs(rows[both, v] - rows[both, u]).max()))
        self.block = max(2 * spread + 2, 2)
        self.blocks = max(1, -(-self.unknowns // self.block))


def jacobians(mesh: MeshTerms, x: _Floats) -> _Floats:
    t = mesh.triangles
    a = x[t[:, 0]]
    e1 = x[t[:, 1]] - a
    e2 = x[t[:, 2]] - a
    i = mesh.inverse
    return np.stack(
        (
            e1[:, 0] * i[:, 0] + e2[:, 0] * i[:, 2],
            e1[:, 0] * i[:, 1] + e2[:, 0] * i[:, 3],
            e1[:, 1] * i[:, 0] + e2[:, 1] * i[:, 2],
            e1[:, 1] * i[:, 1] + e2[:, 1] * i[:, 3],
        ),
        axis=1,
    )


def determinants(mesh: MeshTerms, x: _Floats) -> _Floats:
    """Each triangle's area ratio to the reference; positive while it keeps its orientation."""
    j = jacobians(mesh, x)
    return j[:, 0] * j[:, 3] - j[:, 1] * j[:, 2]
