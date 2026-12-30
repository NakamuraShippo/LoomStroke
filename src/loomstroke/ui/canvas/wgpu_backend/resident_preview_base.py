"""Hand a layer's resident texture to a selection preview as its base.

A move, scale or rotate preview draws over the layer as it was before the selection
was cut. The texture manager already holds exactly that texture, so a session need
not upload the layer again: a dense texture is taken as it is, and a sparse one is
unpacked once on the GPU. Either way the base holds straight alpha.

A session also hands its start-up transfers back early (``UploadReleaser``), so the
first drag frame does not pay for them.
"""

from __future__ import annotations

import logging
from typing import Any

from PySide6.QtCore import QCoreApplication, QTimer

from .sparse_tile_atlas import is_sparse, sparse_texel_wgsl
from .types import WgpuShaderError, WgpuTextureHandle

logger = logging.getLogger(__name__)

_UNPACK_WGSL = sparse_texel_wgsl(0, 1) + """
@vertex
fn vs_main(@builtin(vertex_index) index: u32) -> @builtin(position) vec4<f32> {
    let uv = vec2<f32>(f32((index << 1u) & 2u), f32(index & 2u));
    return vec4<f32>(uv.x * 2.0 - 1.0, 1.0 - uv.y * 2.0, 0.0, 1.0);
}

@fragment
fn fs_main(@builtin(position) position: vec4<f32>) -> @location(0) vec4<f32> {
    return sparse_texel(vec2<i32>(floor(position.xy)));
}
"""


class UploadReleaser:
    """Retire a session's start-up transfers before the first drag frame.

    The first submit after a session's large ``write_texture`` calls took about 27 ms
    on D3D12 at 8K even with the GPU idle (measured; the time goes to freeing those
    transfers, presumably their staging memory). Waiting for the work and submitting
    nothing once from the event loop, after the frame is shown, moves that cost out
    of the first drag frame.
    """

    def __init__(self, queue: Any) -> None:
        self._queue = queue
        self._pending = False

    def schedule(self) -> None:
        if self._pending or QCoreApplication.instance() is None:
            return
        self._pending = True
        QTimer.singleShot(0, self._release)

    def _release(self) -> None:
        self._pending = False
        try:
            self._queue.on_submitted_work_done_sync()
            self._queue.submit([])
        except Exception:  # noqa: BLE001 - the next frame's submit releases them instead
            logger.debug("Could not release the preview transfers early", exc_info=True)


def resident_matches(
    handle: WgpuTextureHandle | None,
    version: int | None,
    size: tuple[int, int],
    offset: tuple[int, int],
) -> bool:
    """Whether ``handle`` holds the layer pixels of ``version`` at the preview's place."""
    return (
        handle is not None
        and version is not None
        and handle.texture_version == version
        and (handle.width, handle.height) == size
        and (handle.offset_x, handle.offset_y) == offset
    )


class ResidentBaseUnpacker:
    """Turn a layer's resident texture into a dense preview base it then owns."""

    def __init__(self, bundle: Any) -> None:
        self._wgpu = bundle.wgpu
        self._device = bundle.device
        self._queue = bundle.queue
        self._layout: Any | None = None
        self._pipeline: Any | None = None

    def take(self, handle: WgpuTextureHandle) -> Any:
        """The dense straight-alpha texture of ``handle``; the handle is spent."""
        if not is_sparse(handle):
            return handle.texture
        sparse = handle.texture
        usage = self._wgpu.TextureUsage
        output = self._device.create_texture(
            size=(handle.width, handle.height, 1),
            usage=usage.TEXTURE_BINDING | usage.RENDER_ATTACHMENT | usage.COPY_DST,
            format=self._wgpu.TextureFormat.rgba8unorm,
        )
        # An empty layer has no atlas yet; a new texture already reads as zero.
        if sparse.atlas.view is not None and sparse.resident:
            sparse.flush_table()
            self._draw(output, sparse.atlas.view, sparse.table_view)
        sparse.destroy()
        return output

    def _draw(self, output: Any, atlas_view: Any, table_view: Any) -> None:
        bind_group = self._device.create_bind_group(
            layout=self._bind_group_layout,
            entries=[
                {"binding": 0, "resource": atlas_view},
                {"binding": 1, "resource": table_view},
            ],
        )
        encoder = self._device.create_command_encoder()
        render_pass = encoder.begin_render_pass(
            color_attachments=[
                {
                    "view": output.create_view(),
                    "resolve_target": None,
                    "clear_value": (0.0, 0.0, 0.0, 0.0),
                    "load_op": self._wgpu.LoadOp.clear,
                    "store_op": self._wgpu.StoreOp.store,
                }
            ]
        )
        render_pass.set_pipeline(self._render_pipeline)
        render_pass.set_bind_group(0, bind_group, [], 0, 999999)
        render_pass.draw(3, 1, 0, 0)
        render_pass.end()
        self._queue.submit([encoder.finish()])

    @property
    def _bind_group_layout(self) -> Any:
        if self._layout is None:
            stage = self._wgpu.ShaderStage.FRAGMENT
            self._layout = self._device.create_bind_group_layout(
                entries=[
                    {
                        "binding": 0,
                        "visibility": stage,
                        "texture": {
                            "sample_type": self._wgpu.TextureSampleType.float,
                            "view_dimension": "2d-array",
                        },
                    },
                    {
                        "binding": 1,
                        "visibility": stage,
                        "texture": {
                            "sample_type": self._wgpu.TextureSampleType.uint,
                            "view_dimension": "2d",
                        },
                    },
                ]
            )
        return self._layout

    @property
    def _render_pipeline(self) -> Any:
        if self._pipeline is not None:
            return self._pipeline
        try:
            module = self._device.create_shader_module(code=_UNPACK_WGSL)
            layout = self._device.create_pipeline_layout(
                bind_group_layouts=[self._bind_group_layout]
            )
            self._pipeline = self._device.create_render_pipeline(
                layout=layout,
                vertex={"module": module, "entry_point": "vs_main", "buffers": []},
                fragment={
                    "module": module,
                    "entry_point": "fs_main",
                    "targets": [
                        {
                            "format": self._wgpu.TextureFormat.rgba8unorm,
                            "write_mask": self._wgpu.ColorWrite.ALL,
                        }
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
            raise WgpuShaderError(f"failed to create resident base pipeline: {exc}") from exc
        return self._pipeline


__all__ = ("ResidentBaseUnpacker", "resident_matches")
