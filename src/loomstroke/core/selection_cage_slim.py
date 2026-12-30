"""Fold-free placement of a cage mesh: SLIM on the symmetric Dirichlet energy.

Rabinovich et al., "Scalable Locally Injective Mappings" (2017). The boundary vertices sit on
the destination cage from the start. ``untangle`` first turns every folded triangle back
over; from then on a step never goes past the first point at which a triangle would
collapse, and the energy grows without bound as one approaches it, so every triangle keeps
a positive area while SLIM iterations relax the interior.

This is the reference of ``cage_injective_solve`` in native/loomstroke-core, which takes
the same steps; the two agree to rounding, not bit for bit.
"""

from __future__ import annotations

import math

import numpy as np
from numpy.typing import NDArray

from .selection_cage_terms import MeshTerms, jacobians
from .selection_cage_untangle import untangle

_Floats = NDArray[np.float64]
_Indices = NDArray[np.int32]

REFINE_STEPS = 100
# Relative energy decrease below which the refinement stops.
TOLERANCE = 1e-4
# Fraction of the distance to the first collapse that a step may cover.
SAFETY = 0.9
BACKTRACKS = 20


def energy(mesh: MeshTerms, x: _Floats) -> float:
    """Area-weighted mean of the symmetric Dirichlet energy; infinite once a triangle folds."""
    j = jacobians(mesh, x)
    det = j[:, 0] * j[:, 3] - j[:, 1] * j[:, 2]
    if not np.all(det > 0):
        return math.inf
    norm = j[:, 0] * j[:, 0] + j[:, 1] * j[:, 1] + j[:, 2] * j[:, 2] + j[:, 3] * j[:, 3]
    return float((mesh.area * (norm + norm / (det * det))).sum() / mesh.total_area)


def _local_step(j: _Floats) -> tuple[_Floats, _Floats]:
    """Return each triangle's SLIM weight ``W^2`` and closest rotation, as row-major 2x2."""
    e = (j[:, 0] + j[:, 3]) * 0.5
    f = (j[:, 0] - j[:, 3]) * 0.5
    g = (j[:, 2] + j[:, 1]) * 0.5
    h = (j[:, 2] - j[:, 1]) * 0.5
    q = np.sqrt(e * e + h * h)
    r = np.sqrt(f * f + g * g)
    large = q + r
    # The smaller singular value from the determinant keeps its precision on thin triangles.
    small = (j[:, 0] * j[:, 3] - j[:, 1] * j[:, 2]) / large
    w1, w2 = ((s + 1.0) * (s * s + 1.0) / (s * s * s) for s in (large, small))
    phi = (np.arctan2(h, e) + np.arctan2(g, f)) * 0.5
    c, s = np.cos(phi), np.sin(phi)
    weight = np.stack(
        (c * c * w1 + s * s * w2, c * s * (w1 - w2), c * s * (w1 - w2), s * s * w1 + c * c * w2),
        axis=1,
    )
    rotation = np.stack((e / q, -h / q, h / q, e / q), axis=1)
    return weight, rotation


def _global_step(
    mesh: MeshTerms, x: _Floats, fixed: _Floats, fixed_rows: _Indices
) -> _Floats | None:
    """Minimize the reweighted proxy with the boundary at ``fixed``; None if it is singular."""
    weight, rotation = _local_step(jacobians(mesh, x))
    area, grads = mesh.area, mesh.gradients
    size = mesh.block * mesh.blocks
    matrix_rows: list[NDArray[np.int64]] = []
    matrix_cols: list[NDArray[np.int64]] = []
    matrix_values: list[_Floats] = []
    rhs = np.zeros(size)
    rows = mesh.position[mesh.triangles]
    target = x.copy()
    target[fixed_rows] = fixed
    for v in range(3):
        gv = grads[:, v]
        # A W^2 R g_v for the right-hand side.
        rg = np.stack(
            (
                rotation[:, 0] * gv[:, 0] + rotation[:, 1] * gv[:, 1],
                rotation[:, 2] * gv[:, 0] + rotation[:, 3] * gv[:, 1],
            ),
            axis=1,
        )
        load = np.stack(
            (
                area * (weight[:, 0] * rg[:, 0] + weight[:, 1] * rg[:, 1]),
                area * (weight[:, 2] * rg[:, 0] + weight[:, 3] * rg[:, 1]),
            ),
            axis=1,
        )
        row_v = rows[:, v]
        own = row_v >= 0
        for u in range(3):
            gu = grads[:, u]
            coefficient = area * (gv[:, 0] * gu[:, 0] + gv[:, 1] * gu[:, 1])
            row_u = rows[:, u]
            coupled = own & (row_u >= 0)
            for p in range(2):
                for k in range(2):
                    values = coefficient * weight[:, 2 * p + k]
                    matrix_rows.append(2 * row_v[coupled] + p)
                    matrix_cols.append(2 * row_u[coupled] + k)
                    matrix_values.append(values[coupled])
            known = own & (row_u < 0)
            if known.any():
                position = target[mesh.triangles[known, u]]
                for p in range(2):
                    moved = (
                        weight[known, 2 * p] * position[:, 0]
                        + weight[known, 2 * p + 1] * position[:, 1]
                    )
                    load[known, p] -= coefficient[known] * moved
        for p in range(2):
            np.add.at(rhs, 2 * row_v[own] + p, load[own, p])
    try:
        solution = _solve_blocks(
            mesh,
            np.concatenate(matrix_rows),
            np.concatenate(matrix_cols),
            np.concatenate(matrix_values),
            rhs,
        )
    except np.linalg.LinAlgError:
        return None
    if not np.all(np.isfinite(solution)):
        return None
    target[mesh.free] = solution[: mesh.unknowns].reshape(-1, 2)
    return target


def _solve_blocks(
    mesh: MeshTerms,
    rows: NDArray[np.int64],
    cols: NDArray[np.int64],
    values: _Floats,
    rhs: _Floats,
) -> _Floats:
    """Solve the symmetric band system as a block tridiagonal one (block LU, no pivoting)."""
    size, blocks = mesh.block, mesh.blocks
    row_block, col_block = rows // size, cols // size
    diagonal = np.zeros((blocks, size, size))
    lower = np.zeros((blocks, size, size))
    same = row_block == col_block
    np.add.at(diagonal, (row_block[same], rows[same] % size, cols[same] % size), values[same])
    below = row_block == col_block + 1
    np.add.at(lower, (row_block[below], rows[below] % size, cols[below] % size), values[below])
    # Padding unknowns past the last vertex solve to zero.
    padding = np.arange(mesh.unknowns, size * blocks)
    diagonal[padding // size, padding % size, padding % size] = 1.0
    load = rhs.reshape(blocks, size)
    pivots = [diagonal[0]]
    carried = [load[0]]
    for index in range(1, blocks):
        coupling = lower[index]
        solved = np.linalg.solve(
            pivots[-1], np.concatenate((coupling.T, carried[-1][:, None]), axis=1)
        )
        pivots.append(diagonal[index] - coupling @ solved[:, :size])
        carried.append(load[index] - coupling @ solved[:, size])
    solution = np.empty((blocks, size))
    solution[-1] = np.linalg.solve(pivots[-1], carried[-1])
    for index in range(blocks - 2, -1, -1):
        solution[index] = np.linalg.solve(
            pivots[index], carried[index] - lower[index + 1].T @ solution[index + 1]
        )
    return solution.ravel()


def max_step(mesh: MeshTerms, x: _Floats, direction: _Floats) -> float:
    """The first step along ``direction`` at which a triangle's area reaches zero."""
    t = mesh.triangles
    e1 = x[t[:, 1]] - x[t[:, 0]]
    e2 = x[t[:, 2]] - x[t[:, 0]]
    f1 = direction[t[:, 1]] - direction[t[:, 0]]
    f2 = direction[t[:, 2]] - direction[t[:, 0]]
    c0 = e1[:, 0] * e2[:, 1] - e1[:, 1] * e2[:, 0]
    c1 = (e1[:, 0] * f2[:, 1] - e1[:, 1] * f2[:, 0]) + (f1[:, 0] * e2[:, 1] - f1[:, 1] * e2[:, 0])
    c2 = f1[:, 0] * f2[:, 1] - f1[:, 1] * f2[:, 0]
    roots = np.full((len(t), 2), np.inf)
    with np.errstate(divide="ignore", invalid="ignore"):
        linear = c2 == 0
        roots[linear, 0] = np.where(c1[linear] < 0, -c0[linear] / c1[linear], np.inf)
        quadratic = ~linear
        disc = c1 * c1 - 4.0 * c2 * c0
        real = quadratic & (disc >= 0)
        root = np.sqrt(np.where(real, disc, 0.0))
        half = -0.5 * (c1 + np.where(c1 >= 0, root, -root))
        roots[real, 0] = half[real] / c2[real]
        roots[real, 1] = np.where(half[real] != 0, c0[real] / half[real], np.inf)
    roots[~(roots > 0)] = np.inf
    return float(roots.min()) if roots.size else math.inf


def _first_step(limit: float) -> float:
    return 1.0 if limit > 1.0 else SAFETY * limit


def solve_cage_mesh(
    reference: _Floats,
    triangles: _Indices,
    free: _Indices,
    boundary: _Indices,
    start: _Floats,
    targets: _Floats,
) -> tuple[_Floats, bool]:
    """Return vertex positions with every triangle positive, and whether they were found.

    ``reference`` holds counterclockwise triangles, ``boundary`` vertices are placed at
    ``targets``, ``start`` places the rest, and ``free`` lists them in band order.
    """
    mesh = MeshTerms(reference, triangles, free)
    x = start.astype(np.float64, copy=True)
    x[boundary] = targets
    x, untangled = untangle(mesh, x)
    if not untangled:
        return x, False
    current = energy(mesh, x)
    for _ in range(REFINE_STEPS):
        aim = _global_step(mesh, x, targets, boundary)
        if aim is None:
            break
        direction = aim - x
        step = _first_step(max_step(mesh, x, direction))
        for _ in range(BACKTRACKS):
            moved = aim if step == 1.0 else x + step * direction
            value = energy(mesh, moved)
            if value < current:
                break
            step *= 0.5
        else:
            break
        decrease = (current - value) / current
        x, current = moved, value
        if decrease < TOLERANCE:
            break
    return x, True
