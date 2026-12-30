"""Per-position parameters of GPU-drawn mesh and cage selection previews.

A drag frame only carries the control points of the warp. The shader evaluates the
same per-pixel mapping as the CPU samplers: the inverse bilinear map of each mesh
cell (``selection_mesh_maps._cell_maps``), or the mean value coordinates of the
destination cage (``selection_cage_maps._cage_maps``). A fold-free cage carries its
placed mesh instead, solved on the CPU as for a commit; the GPU draws its triangles.
Commits still sample on the CPU, so a frame never changes what Enter writes.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import numpy as np
from numpy.typing import NDArray

from .selection_cage import Cage, prepare_cage
from .selection_cage_injective import PreparedInjectiveCage
from .selection_mesh import Mesh, mesh_divisions, valid_mesh
from .selection_projective_gpu import MAX_DESTINATION_PIXELS, ProjectiveGpuSource

Bounds = tuple[int, int, int, int]


@dataclass(frozen=True, slots=True, eq=False)
class MeshGpuWarp:
    """A control grid of two or more divisions in canvas coordinates."""

    points: NDArray[np.float32]
    """``(divisions + 1) ** 2`` points, row-major, as float32 like the CPU sampler."""
    divisions: int
    grid_x: NDArray[np.float32]
    """Source cell edges along x, ``width * column / divisions`` in float32."""
    grid_y: NDArray[np.float32]
    bounds: Bounds
    """Canvas-space ``(x0, y0, x1, y1)`` of the destination pixels."""


def mesh_gpu_warp(width: int, height: int, mesh: Mesh) -> MeshGpuWarp | None:
    """Match ``warp_mesh_payload`` for previews that expand the layer to the page.

    A single cell keeps the four-corner projective sampler; its frames use the
    projective path, so this returns ``None`` for it, as for an invalid mesh.
    """
    divisions = mesh_divisions(mesh)
    if width < 1 or height < 1 or divisions < 2 or not valid_mesh(mesh):
        return None
    points = np.asarray(mesh, dtype=np.float32)
    if not np.isfinite(points).all():
        return None
    x0 = math.floor(float(points[:, 0].min()))
    y0 = math.floor(float(points[:, 1].min()))
    x1 = math.ceil(float(points[:, 0].max()))
    y1 = math.ceil(float(points[:, 1].max()))
    if x1 <= x0 or y1 <= y0 or (x1 - x0) * (y1 - y0) > MAX_DESTINATION_PIXELS:
        return None
    steps = range(divisions + 1)
    return MeshGpuWarp(
        points=points,
        divisions=divisions,
        grid_x=np.asarray([width * column / divisions for column in steps], dtype=np.float32),
        grid_y=np.asarray([height * row / divisions for row in steps], dtype=np.float32),
        bounds=(x0, y0, x1, y1),
    )


@dataclass(frozen=True, slots=True, eq=False)
class CageGpuMesh:
    """The placed mesh of a fold-free cage. Each triangle maps affinely to the source."""

    rest: NDArray[np.float64]
    """Source positions relative to the source rectangle."""
    placed: NDArray[np.float64]
    """Destination positions relative to the cage origin."""
    triangles: NDArray[np.int32]


@dataclass(frozen=True, slots=True, eq=False)
class CageGpuWarp:
    """The destination cage of a prepared cage, relative to its first vertex."""

    source: NDArray[np.float64]
    """Source vertices relative to the source rectangle."""
    destination: NDArray[np.float64]
    """Destination vertices relative to ``origin``."""
    origin: tuple[float, float]
    orientation: float
    affine: NDArray[np.float64] | None
    """Exact ``2 x 3`` destination-to-source map when the cage is affine."""
    source_size: tuple[int, int]
    bounds: Bounds
    """Canvas-space ``(x0, y0, x1, y1)`` the sampler maps, including edge support."""
    opaque_source: bool
    """Every source pixel is fully selected: the CPU then samples with ``cv2.remap``."""
    mesh: CageGpuMesh | None = None
    """The fold-free map's mesh, which replaces the mean value map inside the cage."""


def cage_gpu_warp(shape: Cage, *, opaque_source: bool) -> CageGpuWarp | None:
    """Return ``None`` for an invalid cage, the case in which the CPU samples nothing."""
    if not shape.valid:
        return None
    prepared = prepare_cage(shape)
    if not prepared.valid:
        return None
    mesh = None
    if isinstance(prepared, PreparedInjectiveCage):
        placed = prepared.gpu_mesh()
        mesh = None if placed is None else CageGpuMesh(*placed)
    x, y, width, height = prepared.bounds
    if width * height > MAX_DESTINATION_PIXELS:
        return None
    source, destination, origin, orientation, affine = prepared.gpu_parameters()
    return CageGpuWarp(
        source=source,
        destination=destination,
        origin=origin,
        orientation=orientation,
        affine=affine,
        source_size=(int(shape.source_bounds[2]), int(shape.source_bounds[3])),
        bounds=(x, y, x + width, y + height),
        opaque_source=opaque_source,
        mesh=mesh,
    )


@dataclass(frozen=True, slots=True, eq=False)
class TriangleGpuWarp:
    """A warp drawn only from triangles whose vertices carry their source positions.

    Ribbon and polar previews use it: their forward maps place the mesh, so no texel
    evaluates the CPU sampler's inverse map.
    """

    mesh: CageGpuMesh
    """Source positions relative to the source rectangle, destinations on the canvas."""
    bounds: Bounds
    """Canvas-space ``(x0, y0, x1, y1)`` the CPU sampler maps."""
    periodic: tuple[bool, bool]
    """Source axes whose taps wrap around, as ``periodic_axis`` makes the CPU read them."""
    opaque_source: bool
    origin: tuple[float, float] = (0.0, 0.0)


@dataclass(frozen=True, slots=True, eq=False)
class WarpGpuFrame:
    """One drag position of a mesh, cage, ribbon or polar warp, drawn on the GPU."""

    source: ProjectiveGpuSource
    base_key: int
    warp: MeshGpuWarp | CageGpuWarp | TriangleGpuWarp
    bounds: Bounds
    """Canvas-space ``(x0, y0, x1, y1)`` the warped pixels can touch."""
    materialize: Callable[[], Any | None]
    """Return the CPU-composed frame for consumers that cannot draw on the GPU."""
