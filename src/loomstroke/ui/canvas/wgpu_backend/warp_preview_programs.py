"""Uniform blocks and draws of mesh and cage selection previews.

Both share the projective preview's per-layer inputs and bind group: the cut layer,
the selected pixels and their coverage. Only the uniform block and the draws differ.
A fold-free cage also draws its placed mesh from a vertex and an index buffer; a ribbon
or polar warp draws only such a mesh, through the cage pipelines.
"""

from __future__ import annotations

from typing import Any

import numpy as np

from loomstroke.core.selection_warp_gpu import (
    CageGpuMesh,
    CageGpuWarp,
    MeshGpuWarp,
    TriangleGpuWarp,
    WarpGpuFrame,
)

from .cage_preview_shader import CAGE_PREVIEW_WGSL
from .mesh_preview_shader import MESH_PREVIEW_WGSL
from .reduced_preview import premultiplying_target
from .types import WgpuShaderError

# Mesh: header, frame, 3 + 3 vectors of cell edges, 61 vectors of control points.
_MESH_VECTORS = 2 + 3 + 3 + 61
# Cage: header, frame, bounds, two affine rows, 32 vertices.
_CAGE_VECTORS = 5 + 32
PARAMS_BYTES = 16 * max(_MESH_VECTORS, _CAGE_VECTORS, 4)
# A mesh vertex: clip position and source position, two float32 pairs.
_VERTEX_BYTES = 16


def mesh_uniforms(
    warp: MeshGpuWarp, offset: tuple[int, int], size: tuple[int, int], binary: bool, source: Any
) -> bytes:
    params = np.zeros((_MESH_VECTORS, 4), dtype=np.float32)
    params[0] = (size[0], size[1], warp.divisions, 1.0 if binary else 0.0)
    params[1] = (offset[0], offset[1], *source)
    params[2:5].flat[: len(warp.grid_x)] = warp.grid_x
    params[5:8].flat[: len(warp.grid_y)] = warp.grid_y
    params[8:].flat[: warp.points.size] = warp.points.ravel()
    return params.tobytes()


def cage_uniforms(warp: CageGpuWarp, offset: tuple[int, int], binary: bool, source: Any) -> bytes:
    params = np.zeros((_CAGE_VECTORS, 4), dtype=np.float32)
    count = len(warp.destination)
    params[0] = (count, warp.orientation, 1.0 if binary else 0.0, float(warp.opaque_source))
    # Texel centres plus this give the sampler's coordinates relative to the cage origin.
    params[1] = (offset[0] - warp.origin[0], offset[1] - warp.origin[1], *source)
    x0, y0, x1, y1 = warp.bounds
    params[2] = (x0 - offset[0], y0 - offset[1], x1 - offset[0], y1 - offset[1])
    if warp.affine is not None:
        determinant = warp.affine[0, 0] * warp.affine[1, 1] - warp.affine[0, 1] * warp.affine[1, 0]
        params[3] = (*warp.affine[0], 1.0)
        params[4] = (*warp.affine[1], determinant)
    elif warp.mesh is not None:
        params[3, 3] = -1.0
    params[5 : 5 + count, :2] = warp.destination
    params[5 : 5 + count, 2:] = warp.source
    return params.tobytes()


def triangle_uniforms(
    warp: TriangleGpuWarp, offset: tuple[int, int], binary: bool, source: Any
) -> bytes:
    params = np.zeros((_CAGE_VECTORS, 4), dtype=np.float32)
    params[0] = (0.0, 1.0, 1.0 if binary else 0.0, float(warp.opaque_source))
    params[1] = (offset[0], offset[1], *source)
    x0, y0, x1, y1 = warp.bounds
    params[2] = (x0 - offset[0], y0 - offset[1], x1 - offset[0], y1 - offset[1])
    params[3] = (float(warp.periodic[0]), float(warp.periodic[1]), 0.0, -2.0)
    return params.tobytes()


def mesh_vertices(
    mesh: CageGpuMesh, origin: tuple[float, float], offset: tuple[int, int], size: tuple[int, int]
) -> bytes:
    """Clip and source positions of the placed mesh over the layer's output texture."""
    texel_x = mesh.placed[:, 0] + (origin[0] - offset[0])
    texel_y = mesh.placed[:, 1] + (origin[1] - offset[1])
    vertices = np.empty((len(mesh.placed), 4), dtype=np.float32)
    vertices[:, 0] = texel_x / size[0] * 2.0 - 1.0
    vertices[:, 1] = 1.0 - texel_y / size[1] * 2.0
    vertices[:, 2:] = mesh.rest
    return vertices.tobytes()


class WarpPreviewPrograms:
    """Create the mesh and cage pipelines lazily on one device."""

    def __init__(self, wgpu: Any, device: Any, layout: Any) -> None:
        self._wgpu = wgpu
        self._device = device
        self._layout = layout
        self._modules: dict[str, Any] = {}
        self._pipelines: dict[tuple[str, str, str, bool], Any] = {}
        self._vertices: Any = None
        self._indices: Any = None
        self._index_count = 0

    def uniforms(
        self, frame: WarpGpuFrame, offset: tuple[int, int], size: tuple[int, int]
    ) -> bytes:
        source = frame.source.size
        if isinstance(frame.warp, MeshGpuWarp):
            return mesh_uniforms(frame.warp, offset, size, frame.source.binary, source)
        if isinstance(frame.warp, TriangleGpuWarp):
            return triangle_uniforms(frame.warp, offset, frame.source.binary, source)
        return cage_uniforms(frame.warp, offset, frame.source.binary, source)

    def stage(self, frame: WarpGpuFrame, offset: tuple[int, int], size: tuple[int, int]) -> None:
        """Write the placed mesh of a fold-free cage or a triangle-only warp."""
        warp = frame.warp
        self._index_count = 0
        if not isinstance(warp, (CageGpuWarp, TriangleGpuWarp)) or warp.mesh is None:
            return
        usage = self._wgpu.BufferUsage
        vertices = mesh_vertices(warp.mesh, warp.origin, offset, size)
        indices = np.ascontiguousarray(warp.mesh.triangles, dtype=np.uint32).tobytes()
        self._vertices = self._buffer(self._vertices, len(vertices), usage.VERTEX)
        self._indices = self._buffer(self._indices, len(indices), usage.INDEX)
        queue = self._device.queue
        queue.write_buffer(self._vertices, 0, vertices)
        queue.write_buffer(self._indices, 0, indices)
        self._index_count = warp.mesh.triangles.size

    def release(self) -> None:
        for buffer in (self._vertices, self._indices):
            if buffer is not None and hasattr(buffer, "destroy"):
                buffer.destroy()
        self._vertices = self._indices = None
        self._index_count = 0

    def prepare(self, frame: WarpGpuFrame, *, premultiplied: bool = False) -> None:
        """Create the pipelines that ``record`` uses for ``frame`` ahead of the draw."""
        if isinstance(frame.warp, MeshGpuWarp):
            names = (("mesh", "vs_full", "fs_base"), ("mesh", "vs_cell", "fs_cell"))
        else:
            names = (("cage", "vs_full", "fs_cage"), ("cage", "vs_mesh", "fs_mesh"))
        for kind, vertex, fragment in names:
            self._pipeline(kind, vertex, fragment, premultiplied)

    def record(self, render_pass: Any, frame: WarpGpuFrame, *, premultiplied: bool = False) -> None:
        """Record the draws; ``premultiplied`` stores into a display mip level."""
        warp = frame.warp
        flag = premultiplied
        if isinstance(warp, MeshGpuWarp):
            render_pass.set_pipeline(self._pipeline("mesh", "vs_full", "fs_base", flag))
            render_pass.draw(3, 1, 0, 0)
            # Instances rasterize in order, so a later cell replaces an earlier one.
            render_pass.set_pipeline(self._pipeline("mesh", "vs_cell", "fs_cell", flag))
            render_pass.draw(6, warp.divisions * warp.divisions, 0, 0)
            return
        render_pass.set_pipeline(self._pipeline("cage", "vs_full", "fs_cage", flag))
        render_pass.draw(3, 1, 0, 0)
        if self._index_count:
            render_pass.set_pipeline(self._pipeline("cage", "vs_mesh", "fs_mesh", flag))
            render_pass.set_vertex_buffer(0, self._vertices)
            render_pass.set_index_buffer(self._indices, self._wgpu.IndexFormat.uint32)
            render_pass.draw_indexed(self._index_count, 1, 0, 0, 0)

    def _buffer(self, buffer: Any, size: int, usage: Any) -> Any:
        """Reuse ``buffer`` when it holds ``size`` bytes, otherwise replace it."""
        if buffer is not None and buffer.size >= size:
            return buffer
        if buffer is not None and hasattr(buffer, "destroy"):
            buffer.destroy()
        # Grow by half again, so that a mesh slowly gaining triangles reallocates rarely.
        return self._device.create_buffer(
            size=max(size + size // 2, 256), usage=usage | self._wgpu.BufferUsage.COPY_DST
        )

    def _module(self, kind: str) -> Any:
        module = self._modules.get(kind)
        if module is None:
            code = MESH_PREVIEW_WGSL if kind == "mesh" else CAGE_PREVIEW_WGSL
            module = self._device.create_shader_module(code=code)
            self._modules[kind] = module
        return module

    def _pipeline(self, kind: str, vertex: str, fragment: str, premultiplied: bool = False) -> Any:
        key = (kind, vertex, fragment, premultiplied)
        pipeline = self._pipelines.get(key)
        if pipeline is not None:
            return pipeline
        try:
            module = self._module(kind)
            layout = self._device.create_pipeline_layout(bind_group_layouts=[self._layout])
            pipeline = self._device.create_render_pipeline(
                layout=layout,
                vertex={
                    "module": module,
                    "entry_point": vertex,
                    "buffers": self._vertex_layout(vertex),
                },
                fragment={
                    "module": module,
                    "entry_point": fragment,
                    "targets": [
                        (
                            premultiplying_target(self._wgpu)
                            if premultiplied
                            else {
                                "format": self._wgpu.TextureFormat.rgba8unorm,
                                "write_mask": self._wgpu.ColorWrite.ALL,
                            }
                        )
                    ],
                },
                primitive={
                    "topology": self._wgpu.PrimitiveTopology.triangle_list,
                    "strip_index_format": None,
                    "front_face": self._wgpu.FrontFace.ccw,
                    "cull_mode": self._wgpu.CullMode.none,
                },
            )
        except Exception as exc:  # pragma: no cover - backend/platform dependent
            raise WgpuShaderError(f"failed to create {kind} preview pipeline: {exc}") from exc
        self._pipelines[key] = pipeline
        return pipeline

    def _vertex_layout(self, vertex: str) -> list[dict[str, Any]]:
        if vertex != "vs_mesh":
            return []
        pair = self._wgpu.VertexFormat.float32x2
        return [
            {
                "array_stride": _VERTEX_BYTES,
                "step_mode": self._wgpu.VertexStepMode.vertex,
                "attributes": [
                    {"format": pair, "offset": 0, "shader_location": 0},
                    {"format": pair, "offset": 8, "shader_location": 1},
                ],
            }
        ]
