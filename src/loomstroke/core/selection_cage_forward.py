"""Forward map of a cage on a coarse grid, for the outline of a GPU-drawn drag frame.

The cage sampler maps each destination pixel to the source with the mean value
coordinates of the destination cage. Its inverse has no closed form. A grid of
source points is mapped with mean value coordinates of the source cage, then refined
with Newton steps on the sampler's own map, so the outline follows the drawn pixels.
A fold-free cage's placed mesh is affine in each triangle and maps the grid directly.
"""

from __future__ import annotations

import numpy as np
from numpy.typing import NDArray

from .selection_warp_gpu import CageGpuMesh, CageGpuWarp

_Floats = NDArray[np.float64]
# The source cage lies on the selection rectangle, with collinear subdivisions.
_ON_EDGE = 1e-9
_NEWTON_STEPS = 4
# Source-space residuals, in pixels: stop refining, or restart from the source cage.
_CONVERGED = 1e-3
_RESTART = 0.5


def _mean_values(
    polygon: _Floats, values: _Floats, points: _Floats, *, jacobian: bool = False
) -> tuple[_Floats, _Floats | None]:
    """Vectorize ``selection_cage_maps._mean_value_sample`` over points inside ``polygon``."""
    a = polygon[None, :, :] - points[:, None, :]
    b = np.roll(a, -1, axis=1)
    edge = np.roll(polygon, -1, axis=0) - polygon
    ax, ay, bx, by = a[..., 0], a[..., 1], b[..., 0], b[..., 1]
    ex, ey = edge[None, :, 0], edge[None, :, 1]
    ra = np.hypot(ax, ay)
    rb = np.roll(ra, -1, axis=1)
    with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
        ia, ib = 1.0 / ra, 1.0 / rb
        cross = ax * ey - ay * ex
        dot = ax * bx + ay * by
        product = ra * rb
        acute = dot >= 0
        denominator = np.where(acute, product + dot, cross * (cross / (product - dot)))
        tangent = cross / denominator
        wa, wb = tangent * ia, tangent * ib
        # Edge i contributes wa to vertex i and wb to vertex i + 1.
        weights = wa + np.roll(wb, 1, axis=1)
        weight_sum = weights.sum(axis=1)
        mapped = (weights @ values) / weight_sum[:, None]
        if not jacobian:
            return mapped, None
        product_x = -(ax * ia * rb + bx * ib * ra)
        product_y = -(ay * ia * rb + by * ib * ra)
        dx = np.where(
            acute,
            (-ey - tangent * (product_x - ax - bx)) / denominator,
            (product_x + ax + bx + tangent * ey) / cross,
        )
        dy = np.where(
            acute,
            (ex - tangent * (product_y - ay - by)) / denominator,
            (product_y + ay + by - tangent * ex) / cross,
        )
        dxa = dx * ia + wa * ax * ia * ia
        dxb = dx * ib + wb * bx * ib * ib
        dya = dy * ia + wa * ay * ia * ia
        dyb = dy * ib + wb * by * ib * ib
        weights_x = dxa + np.roll(dxb, 1, axis=1)
        weights_y = dya + np.roll(dyb, 1, axis=1)
        wx_sum = weights_x.sum(axis=1)
        wy_sum = weights_y.sum(axis=1)
        # rows: d/dx and d/dy; columns: the two mapped coordinates.
        dx_values = weights_x @ values
        dy_values = weights_y @ values
        jacobian_rows = np.stack(
            (
                (dx_values - mapped * wx_sum[:, None]) / weight_sum[:, None],
                (dy_values - mapped * wy_sum[:, None]) / weight_sum[:, None],
            ),
            axis=1,
        )
    return mapped, jacobian_rows


def _on_boundary(warp: CageGpuWarp, points: _Floats) -> tuple[NDArray[np.bool_], _Floats]:
    """Points on a source edge map linearly onto the matching destination edge."""
    source, destination = warp.source, warp.destination
    start = source[None, :, :]
    edge = np.roll(source, -1, axis=0) - source
    offset = points[:, None, :] - start
    length = (edge * edge).sum(axis=1)[None, :]
    along = (offset * edge[None]).sum(axis=2) / length
    cross = offset[..., 0] * edge[None, :, 1] - offset[..., 1] * edge[None, :, 0]
    on_edge = (np.abs(cross) <= _ON_EDGE * length) & (along >= 0) & (along <= 1)
    found = on_edge.any(axis=1)
    index = on_edge.argmax(axis=1)
    t = along[np.arange(len(points)), index][:, None]
    target = np.roll(destination, -1, axis=0)
    mapped = destination[index] + t * (target[index] - destination[index])
    return found, mapped


def _refine(warp: CageGpuWarp, targets: _Floats, guess: _Floats) -> tuple[_Floats, _Floats]:
    """Newton steps on the destination cage's map; keep each point's smallest residual."""
    best, best_residual = guess.copy(), np.full(len(guess), np.inf)
    current = guess.copy()
    for step in range(_NEWTON_STEPS + 1):
        mapped, jacobian = _mean_values(
            warp.destination, warp.source, current, jacobian=step < _NEWTON_STEPS
        )
        residual_vector = mapped - targets
        residual = np.hypot(residual_vector[:, 0], residual_vector[:, 1])
        better = np.isfinite(residual) & (residual < best_residual)
        best[better], best_residual[better] = current[better], residual[better]
        if jacobian is None or best_residual.max() <= _CONVERGED:
            break
        # jacobian[:, r, c] = d mapped_c / d position_r
        a, b = jacobian[:, 0, 0], jacobian[:, 1, 0]
        c, d = jacobian[:, 0, 1], jacobian[:, 1, 1]
        with np.errstate(divide="ignore", invalid="ignore"):
            determinant = a * d - b * c
            rx, ry = residual_vector[:, 0], residual_vector[:, 1]
            step_x = (d * rx - b * ry) / determinant
            step_y = (a * ry - c * rx) / determinant
        moved = current - np.column_stack((step_x, step_y))
        usable = np.isfinite(moved).all(axis=1)
        current[usable] = moved[usable]
    return best, best_residual


def cage_forward_grid(
    warp: CageGpuWarp, divisions: int = 32, previous: NDArray[np.float64] | None = None
) -> NDArray[np.float64]:
    """Return ``(divisions + 1, divisions + 1, 2)`` canvas positions of a source grid.

    ``previous``, the grid of the preceding drag position, starts the Newton steps
    close to the solution; points it does not bring close restart from the source
    cage's own mean value coordinates.
    """
    width, height = warp.source_size
    xs = np.linspace(0.0, width, divisions + 1)
    ys = np.linspace(0.0, height, divisions + 1)
    grid_x, grid_y = np.meshgrid(xs, ys)
    targets = np.column_stack((grid_x.ravel(), grid_y.ravel()))
    origin = np.asarray(warp.origin, dtype=np.float64)
    if warp.affine is not None:
        linear, shift = warp.affine[:, :2], warp.affine[:, 2]
        relative = np.linalg.solve(linear, (targets - shift).T).T
    else:
        relative = np.empty_like(targets)
        edge, mapped = _on_boundary(warp, targets)
        relative[edge] = mapped[edge]
        inner = np.flatnonzero(~edge)
        if previous is not None and previous.shape == (divisions + 1, divisions + 1, 2):
            guess = previous.reshape(-1, 2)[inner] - origin
            refined, residual = _refine(warp, targets[inner], guess)
            relative[inner] = refined
            inner = inner[~(residual <= _RESTART)]
        if len(inner):
            guess, _ = _mean_values(warp.source, warp.destination, targets[inner])
            relative[inner] = _refine(warp, targets[inner], guess)[0]
    return (relative + origin).reshape(divisions + 1, divisions + 1, 2)


# Grid steps a triangle's bounding box is widened by, so that rounding keeps every point
# on its rim among the candidates.
_BOX_SLACK = 1e-6


def _barycentric(corners: _Floats, points: _Floats) -> tuple[_Floats, _Floats]:
    """Weights of the second and third corner of each triangle at its point."""
    a, first, second = corners[:, 0], corners[:, 1] - corners[:, 0], corners[:, 2] - corners[:, 0]
    area = first[:, 0] * second[:, 1] - first[:, 1] * second[:, 0]
    offset = points - a
    u = (offset[:, 0] * second[:, 1] - offset[:, 1] * second[:, 0]) / area
    v = (first[:, 0] * offset[:, 1] - first[:, 1] * offset[:, 0]) / area
    return u, v


def mesh_grid_weights(
    mesh: CageGpuMesh, size: tuple[int, int], divisions: int = 32
) -> tuple[NDArray[np.intp], _Floats]:
    """Triangle and barycentric weights of each point of a source grid in the rest mesh.

    They depend only on the rest positions, which the drag positions of one cage share.
    Each triangle is tried only at the grid points in its bounding box. Of those, the
    triangle whose smallest weight is largest holds the point, even when rounding leaves
    it a hair outside every triangle; a point on an edge takes either side, which both
    map to the same place.
    """
    width, height = size
    step = np.array((width / divisions, height / divisions))
    corners = mesh.rest[mesh.triangles]
    low = np.ceil(corners.min(axis=1) / step - _BOX_SLACK).clip(0, divisions).astype(np.intp)
    high = np.floor(corners.max(axis=1) / step + _BOX_SLACK).clip(0, divisions).astype(np.intp)
    extent = np.maximum(high - low + 1, 0)
    counts = extent[:, 0] * extent[:, 1]
    triangle = np.repeat(np.arange(len(counts)), counts)
    index = np.arange(len(triangle)) - np.repeat(np.cumsum(counts) - counts, counts)
    columns = extent[triangle, 0]
    col = low[triangle, 0] + index % np.maximum(columns, 1)
    row = low[triangle, 1] + index // np.maximum(columns, 1)
    point = row * (divisions + 1) + col
    count = (divisions + 1) ** 2
    # The rest mesh tiles the rectangle, so every point has a box; should rounding still
    # leave one out, it tries every triangle.
    missing = np.setdiff1d(np.arange(count), point)
    triangle = np.concatenate((triangle, np.tile(np.arange(len(counts)), len(missing))))
    point = np.concatenate((point, np.repeat(missing, len(counts))))
    grid = np.column_stack((point % (divisions + 1), point // (divisions + 1))) * step
    u, v = _barycentric(corners[triangle], grid)
    score = np.minimum(np.minimum(u, v), 1.0 - u - v)
    # The best candidate of each point is the last of its run, ordered by score.
    order = np.lexsort((score, point))
    ends = np.flatnonzero(np.append(point[order][1:] != point[order][:-1], True))
    chosen = order[ends]
    found = np.empty(count, np.intp)
    weights = np.empty((count, 3))
    found[point[chosen]] = triangle[chosen]
    weights[point[chosen]] = np.column_stack((1.0 - u[chosen] - v[chosen], u[chosen], v[chosen]))
    return found, weights


def mesh_forward_grid(
    mesh: CageGpuMesh,
    origin: tuple[float, float],
    located: tuple[NDArray[np.intp], _Floats],
    divisions: int = 32,
) -> NDArray[np.float64]:
    """Return ``(divisions + 1, divisions + 1, 2)`` canvas positions of the source grid
    of ``mesh_grid_weights`` through the placed mesh, which is affine in each triangle."""
    found, weights = located
    corners = mesh.placed[mesh.triangles[found]]
    mapped: NDArray[np.float64] = (weights[:, :, None] * corners).sum(axis=1) + np.asarray(origin)
    return mapped.reshape(divisions + 1, divisions + 1, 2)
