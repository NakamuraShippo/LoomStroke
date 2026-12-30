"""Triangle meshes for GPU previews of ribbon and polar selection warps.

The CPU samplers of these warps invert a map per destination pixel
(``SpineGeometry.inverse_map``, ``PolarWarp.inverse_map``), which a drag position of
a large selection cannot afford. Their forward maps are cheap: a ribbon cell is a
bilinear quad between two stations of the strip, and a polar wrap places each source
row on a circle. A preview frame therefore carries a mesh whose vertices hold their
source positions, and the GPU draws its triangles. Cells are split until a triangle
departs from the CPU map by about a quarter pixel. Commits still sample on the CPU.
"""

from __future__ import annotations

import math

import numpy as np
from numpy.typing import NDArray

from .selection_polar import PolarWarp
from .selection_projective_gpu import MAX_DESTINATION_PIXELS
from .selection_spine import Spine, SpineGeometry
from .selection_warp_gpu import CageGpuMesh, TriangleGpuWarp

_Floats = NDArray[np.float64]
# Largest distance, in pixels, between a triangle and the bilinear cell it replaces.
_TOLERANCE = 0.1
# Largest distance between a circle and the chords of a polar mesh.
_CHORD_TOLERANCE = 0.05
_MAX_SPLITS = 64
_MAX_ANGULAR = 4096
_MAX_RADIAL = 512
_OUTLINE_COLUMNS = 128


def _grid_triangles(rows: int, columns: int) -> NDArray[np.int32]:
    """Two triangles per cell of a row-major ``(rows + 1) x (columns + 1)`` lattice."""
    corner = (np.arange(rows)[:, None] * (columns + 1) + np.arange(columns)[None, :]).ravel()
    right, below = corner + 1, corner + columns + 1
    return np.concatenate(
        (np.stack((corner, right, below + 1), 1), np.stack((corner, below + 1, below), 1))
    ).astype(np.int32)


def _fits(bounds: tuple[int, int, int, int]) -> bool:
    x0, y0, x1, y1 = bounds
    return x1 > x0 and y1 > y0 and (x1 - x0) * (y1 - y0) <= MAX_DESTINATION_PIXELS


def _spine_source(shape: Spine, along: _Floats, v: _Floats) -> _Floats:
    """Continuous source position of strip parameters, as ``inverse_map`` places them."""
    long_size = shape.height if shape.vertical else shape.width
    cross_size = shape.width if shape.vertical else shape.height
    length = along * long_size
    cross = v * (cross_size + 1) - 0.5
    if shape.vertical:
        return np.stack((cross_size - cross, length), axis=-1)
    return np.stack((length, cross), axis=-1)


def spine_gpu_warp(geometry: SpineGeometry, *, opaque_source: bool) -> TriangleGpuWarp | None:
    """Return the strip's mesh, or ``None`` when the CPU must resolve folds or overlaps."""
    cells = geometry.gpu_cells()
    if cells is None:
        return None
    quads, arc = cells
    keep = arc[1:] != arc[:-1]
    quads, start, end = quads[keep], arc[:-1][keep], arc[1:][keep]
    x, y, w, h = geometry.bounds
    bounds = (x, y, x + w, y + h)
    if not len(quads) or not _fits(bounds):
        return None
    # A bilinear cell differs from its two triangles by a quarter of its twist;
    # splitting across the strip divides the twist of each part.
    twist = np.linalg.norm(quads[:, 0] - quads[:, 1] + quads[:, 2] - quads[:, 3], axis=1)
    splits = int(np.clip(math.ceil(float(twist.max()) / (4 * _TOLERANCE)), 1, _MAX_SPLITS))
    v = np.linspace(0.0, 1.0, splits + 1)
    left = quads[:, None, 0] + v[None, :, None] * (quads[:, 3] - quads[:, 0])[:, None]
    right = quads[:, None, 1] + v[None, :, None] * (quads[:, 2] - quads[:, 1])[:, None]
    placed = np.concatenate((left, right), axis=1).reshape(-1, 2)
    along = np.concatenate(
        (np.repeat(start[:, None], splits + 1, 1), np.repeat(end[:, None], splits + 1, 1)), 1
    )
    rest = _spine_source(geometry.shape, along, np.tile(np.concatenate((v, v)), (len(quads), 1)))
    # Each cell holds its left column, then its right column.
    lower = np.arange(splits)
    left_low, right_low = lower, lower + splits + 1
    local = np.concatenate(
        (
            np.stack((left_low, right_low, right_low + 1), 1),
            np.stack((left_low, right_low + 1, left_low + 1), 1),
        )
    )
    offsets = np.arange(len(quads), dtype=np.int32)[:, None, None] * (2 * (splits + 1))
    triangles = (local[None] + offsets).reshape(-1, 3).astype(np.int32)
    return TriangleGpuWarp(
        mesh=CageGpuMesh(rest.reshape(-1, 2), placed, triangles),
        bounds=bounds,
        periodic=(False, False),
        opaque_source=opaque_source,
    )


def spine_outline_grid(geometry: SpineGeometry) -> _Floats | None:
    """Forward grid of the source rectangle through the strip, for the selection outline."""
    cells = geometry.gpu_cells()
    if cells is None:
        return None
    quads, arc = cells
    shape = geometry.shape
    along = np.linspace(0.0, 1.0, _OUTLINE_COLUMNS + 1)
    index = np.clip(np.searchsorted(arc, along, side="right") - 1, 0, len(quads) - 1)
    span = arc[index + 1] - arc[index]
    u = np.divide(along - arc[index], span, out=np.zeros_like(along), where=span > 0)[:, None]
    cross_size = shape.width if shape.vertical else shape.height
    # The source's cross edges at 0 and cross_size, as strip parameters.
    v = (np.array((0.0, cross_size)) + 0.5)[None, :] / (cross_size + 1)
    q = quads[index][:, None]
    points = (
        q[..., 0, :] * ((1 - u) * (1 - v))[..., None]
        + q[..., 1, :] * (u * (1 - v))[..., None]
        + q[..., 2, :] * (u * v)[..., None]
        + q[..., 3, :] * ((1 - u) * v)[..., None]
    )
    if shape.vertical:
        # Source x runs against v; source y runs along the strip.
        return points[:, ::-1]
    return points.transpose(1, 0, 2)


def _polar_place(polar: PolarWarp, u: _Floats, v: _Floats) -> _Floats:
    cx, cy = polar.center
    angle = np.radians(polar.start_degrees % 360 + u * polar.sweep_degrees)
    radius = polar.outer_radius - v * (polar.outer_radius - polar.inner_radius)
    return np.stack((cx + radius * np.cos(angle), cy + radius * np.sin(angle)), axis=-1)


def _polar_steps(polar: PolarWarp, radius: float, degrees: float, depth: float) -> tuple[int, int]:
    """Angular and radial divisions that keep chords and triangles near the circle map."""
    step = math.sqrt(8 * _CHORD_TOLERANCE / max(radius, 1.0))
    angular = int(np.clip(math.ceil(math.radians(degrees) / step), 8, _MAX_ANGULAR))
    # A wedge's two triangles differ from it by a quarter of its outer and inner arcs'
    # difference, which grows with its depth.
    radial = int(np.clip(math.ceil(depth * step / (4 * _TOLERANCE)), 1, _MAX_RADIAL))
    return angular, radial


def polar_gpu_warp(polar: PolarWarp, *, opaque_source: bool) -> TriangleGpuWarp | None:
    """Return the annulus (wrap) or strip (unwrap) mesh of a valid polar warp."""
    if not polar.valid:
        return None
    x, y, w, h = polar.bounds
    bounds = (x, y, x + w, y + h)
    if not _fits(bounds):
        return None
    sw, sh = polar.source_bounds[2:]
    thickness = polar.outer_radius - polar.inner_radius
    if polar.unwrap:
        angular, radial = _polar_steps(polar, polar.outer_radius, polar.sweep_degrees, thickness)
        left, top, width, height = polar.strip_bounds
        rows, columns = (angular, radial) if polar.vertical else (radial, angular)
        a, b = np.meshgrid(np.linspace(0, 1, columns + 1), np.linspace(0, 1, rows + 1))
        u, v = (b, 1 - a) if polar.vertical else (a, b)
        placed = np.stack((left + a * width, top + b * height), axis=-1)
        sx, sy = polar.source_bounds[:2]
        rest = _polar_place(polar, u, v) - (sx, sy)
        periodic = (False, False)
    else:
        inner, outer, first, last = polar._sampling_extent()
        start = polar.start_degrees % 360
        angular, radial = _polar_steps(polar, outer, last - first, outer - inner)
        u, v = np.meshgrid(
            np.linspace(
                (first - start) / polar.sweep_degrees,
                (last - start) / polar.sweep_degrees,
                angular + 1,
            ),
            np.linspace(
                (polar.outer_radius - outer) / thickness,
                (polar.outer_radius - inner) / thickness,
                radial + 1,
            ),
        )
        rows, columns = radial, angular
        placed = _polar_place(polar, u, v)
        rest = (
            np.stack(((1 - v) * sw, u * sh), axis=-1)
            if polar.vertical
            else np.stack((u * sw, v * sh), axis=-1)
        )
        axis = polar.periodic_axis
        periodic = (axis == "x", axis == "y")
    return TriangleGpuWarp(
        mesh=CageGpuMesh(
            rest.reshape(-1, 2), placed.reshape(-1, 2), _grid_triangles(rows, columns)
        ),
        bounds=bounds,
        periodic=periodic,
        opaque_source=opaque_source and not any(periodic),
    )


def polar_outline_grid(polar: PolarWarp) -> _Floats | None:
    """Forward grid of the source rectangle around the annulus of a polar wrap."""
    if polar.unwrap or not polar.valid:
        return None
    t = np.linspace(0.0, 1.0, _OUTLINE_COLUMNS + 1)
    ends = np.array((0.0, 1.0))
    if polar.vertical:
        # Source x is 1 - v and source y is u: rows follow the angle.
        return _polar_place(polar, t[:, None], 1 - ends[None, :])
    return _polar_place(polar, t[None, :], ends[:, None])
