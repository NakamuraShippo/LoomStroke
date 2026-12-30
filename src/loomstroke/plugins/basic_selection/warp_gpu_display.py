"""GPU-resident display frames for mesh and cage RGB raster selection drags.

Like the four-corner display, the selected pixels and the cut layer are uploaded once
per session. A drag position only carries the mesh's control points or the cage's
vertices; the shader evaluates the CPU sampler's mapping for each texel. A fold-free
cage carries its placed mesh, whose triangles the GPU draws. The outline is mapped
through the same grid so that the marching ants follow the drawn pixels.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import cv2
import numpy as np
from numpy.typing import NDArray
from PySide6.QtGui import QPainterPath

from loomstroke.core.selection_cage import Cage, prepare_cage
from loomstroke.core.selection_cage_forward import (
    cage_forward_grid,
    mesh_forward_grid,
    mesh_grid_weights,
)
from loomstroke.core.selection_clipboard import SelectionPayload
from loomstroke.core.selection_inverse_warp import warp_backing_fits, warp_inverse_payload
from loomstroke.core.selection_mesh import Mesh, mesh_divisions, valid_mesh, warp_mesh_payload
from loomstroke.core.selection_projective_gpu import (
    ProjectiveGpuFrame,
    edge_homography,
    next_display_key,
    projective_geometry,
)
from loomstroke.core.selection_warp_gpu import (
    CageGpuWarp,
    WarpGpuFrame,
    cage_gpu_warp,
    mesh_gpu_warp,
)
from loomstroke.core.selection_warp_outline import (
    mapped_outline,
    outline_segments,
    rectangle_segments,
)

from .selection_gpu_session import SelectionGpuSession
from .selection_layer_preview import SelectionLayerFrame


def _path(points: NDArray[np.float64], counts: NDArray[np.intp]) -> QPainterPath:
    path = QPainterPath()
    coordinates = points.tolist()
    index = 0
    for count in counts.tolist():
        path.moveTo(*coordinates[index])
        for point in coordinates[index + 1 : index + count]:
            path.lineTo(*point)
        index += count
    return path


class _WarpGpuSession(SelectionGpuSession):
    _segments: NDArray[np.float64] | None = None
    _segments_ready = False

    def _outline_segments(self) -> NDArray[np.float64]:
        if not self._segments_ready:
            self._segments = outline_segments(self._pixels.mask > 127)
            self._segments_ready = True
        if self._segments is None:
            # Too intricate to redraw per frame: follow the selection rectangle instead.
            return rectangle_segments(*self._pixels.size)
        return self._segments

    def _outline_through(self, grid: NDArray[np.float64]) -> QPainterPath | None:
        size = self._pixels.size
        mapped = mapped_outline(self._outline_segments(), grid, size)
        if mapped is None:
            mapped = mapped_outline(rectangle_segments(*size), grid, size)
        return None if mapped is None else _path(*mapped)

    def _frame(
        self, gpu_bounds: tuple[int, int, int, int], duplicate: bool, build: Any
    ) -> SelectionLayerFrame:
        base = self._base(duplicate, gpu_bounds)
        return replace(base, key=next_display_key(), projective=build(base.display_key))


class MeshGpuDisplay(_WarpGpuSession):
    """Mesh frames: a single cell keeps the four-corner projective sampler."""

    def frame(self, mesh: Mesh, *, duplicate: bool) -> SelectionLayerFrame | None:
        width, height = self._pixels.size

        def materialize() -> SelectionLayerFrame | None:
            return self._compose_on_cpu(mesh, duplicate)

        if mesh_divisions(mesh) == 1:
            geometry = projective_geometry(width, height, _quad(mesh)) if valid_mesh(mesh) else None
            if geometry is None:
                return None
            return self._frame(
                geometry.bounds,
                duplicate,
                lambda key: ProjectiveGpuFrame(
                    self._pixels, key, geometry.inverse, geometry.bounds, materialize
                ),
            )
        warp = mesh_gpu_warp(width, height, mesh)
        if warp is None:
            return None
        return self._frame(
            warp.bounds,
            duplicate,
            lambda key: WarpGpuFrame(self._pixels, key, warp, warp.bounds, materialize),
        )

    def outline(self, mesh: Mesh) -> QPainterPath | None:
        divisions = mesh_divisions(mesh)
        if divisions == 0:
            return None
        segments = self._outline_segments()
        if divisions == 1:
            # The projective cell maps straight edges to straight edges.
            ends = segments.reshape(-1, 2)
            h = edge_homography(*self._pixels.size, _quad(mesh))
            mapped = np.c_[ends, np.ones(len(ends))] @ h.T
            points = mapped[:, :2] / mapped[:, 2:]
            return _path(points, np.full(len(segments), 2, dtype=np.intp))
        grid = np.asarray(mesh, dtype=np.float64).reshape(divisions + 1, divisions + 1, 2)
        return self._outline_through(grid)

    def _compose_on_cpu(self, mesh: Mesh, duplicate: bool) -> SelectionLayerFrame | None:
        result = warp_mesh_payload(
            self._payload, mesh, premultiplied=True, mask_mode=self._mask_mode
        )
        return self._compose(result, duplicate)


def _quad(mesh: Mesh) -> tuple[tuple[float, float], ...]:
    return (mesh[0], mesh[1], mesh[3], mesh[2])


# Texels around a cage that its first non-affine drag positions may sample.
_DRAG_MARGIN = 4


class CageGpuDisplay(_WarpGpuSession):
    """Cage frames, limited to the backing the CPU sampler accepts."""

    def __init__(
        self,
        source: SelectionLayerFrame,
        payload: SelectionPayload,
        *,
        mask_mode: str,
        page: tuple[int, int],
    ) -> None:
        super().__init__(source, payload, mask_mode=mask_mode, page=page)
        mask = self._pixels.mask
        # warp_inverse_payload uses cv2.remap only for a fully selected source.
        self._opaque = max(mask.shape) < 32767 and cv2.minMaxLoc(mask)[0] == 255
        self._backing = (
            (source.offset_x, source.offset_y, source.image.width(), source.image.height()),
            (0, 0, *page),
            payload.bounds,
        )
        self._last: tuple[Cage, CageGpuWarp | None] | None = None
        # The outline grid of the previous drag position seeds the next one.
        self._grid: NDArray[np.float64] | None = None
        # Where the outline grid lies in the rest mesh of a fold-free cage, per rest mesh.
        self._located: tuple[bytes, tuple[NDArray[np.intp], NDArray[np.float64]]] | None = None

    def _warp(self, shape: Cage) -> CageGpuWarp | None:
        if self._last is None or self._last[0] != shape:
            warp = cage_gpu_warp(shape, opaque_source=self._opaque)
            if warp is not None:
                x0, y0, x1, y1 = warp.bounds
                if not warp_backing_fits(*self._backing, (x0, y0, x1 - x0, y1 - y0)):
                    warp = None
            self._last = (shape, warp)
        return self._last[1]

    def draws(self, shape: object) -> bool:
        """A cage beyond the sampler's limits keeps the last frame rather than the CPU's."""
        return isinstance(shape, Cage)

    def prepare(self, shape: Cage, *, duplicate: bool) -> None:
        """Cut the base before the drag, wide enough for the first moved vertex.

        Moving a vertex makes the map non-affine, whose sampled bounds reach past the
        cage by the largest edge scale over sqrt(2) pixels.
        """
        warp = self._warp(shape)
        if warp is not None:
            x0, y0, x1, y1 = warp.bounds
            margin = _DRAG_MARGIN
            self._base(duplicate, (x0 - margin, y0 - margin, x1 + margin, y1 + margin))

    def frame(self, shape: Cage, *, duplicate: bool) -> SelectionLayerFrame | None:
        warp = self._warp(shape)
        if warp is None:
            return None
        return self._frame(
            warp.bounds,
            duplicate,
            lambda key: WarpGpuFrame(
                self._pixels,
                key,
                warp,
                warp.bounds,
                lambda: self._compose_on_cpu(shape, duplicate),
            ),
        )

    def outline(self, shape: Cage) -> QPainterPath | None:
        warp = self._warp(shape)
        if warp is None:
            return None
        if warp.mesh is not None:
            mesh = warp.mesh
            key = mesh.rest.tobytes() + mesh.triangles.tobytes()
            if self._located is None or self._located[0] != key:
                self._located = (key, mesh_grid_weights(mesh, warp.source_size))
            self._grid = mesh_forward_grid(mesh, warp.origin, self._located[1])
        else:
            self._grid = cage_forward_grid(warp, previous=self._grid)
        return self._outline_through(self._grid)

    def _compose_on_cpu(self, shape: Cage, duplicate: bool) -> SelectionLayerFrame | None:
        result = warp_inverse_payload(
            self._payload, prepare_cage(shape), premultiplied=True, mask_mode=self._mask_mode
        )
        return self._compose(result, duplicate)
