"""Draw a four-corner, mesh, or cage selection preview into its layer texture.

The base layer image and the selected pixels are uploaded once per transform session.
Each drag position only rewrites a small uniform block (an inverse homography, mesh
control points, or cage vertices) and redraws the texels that the previous and the
current warp can touch. Layer textures stay straight-alpha RGBA8, so
every later compositing stage reads the result exactly like an uploaded layer.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np
from PySide6.QtGui import QImage

from loomstroke.core.selection_projective_gpu import ProjectiveGpuFrame, texel_inverse
from loomstroke.core.selection_warp_gpu import WarpGpuFrame

from .display_mip_chain import MIP_CHAIN_FORMAT, mip_level_sizes
from .projective_preview_shader import PROJECTIVE_PREVIEW_WGSL
from .reduced_preview import (
    InputReducer,
    ReducedInputs,
    frame_signature,
    full_rect,
    premultiplying_target,
    reduced_frame,
    scale_rect,
)
from .resident_preview_base import ResidentBaseUnpacker, UploadReleaser, resident_matches
from .types import WgpuShaderError, WgpuTextureError, WgpuTextureHandle, WgpuTextureUploadReport
from .warp_preview_programs import PARAMS_BYTES as _PARAMS_BYTES
from .warp_preview_programs import WarpPreviewPrograms

PreviewFrame = ProjectiveGpuFrame | WarpGpuFrame


@dataclass(slots=True)
class _LayerState:
    output: Any
    output_view: Any
    size: tuple[int, int]
    uniforms: Any
    base_key: int | None = None
    base: Any | None = None
    source_key: int | None = None
    source: Any | None = None
    mask: Any | None = None
    # A resident layer texture is straight alpha; uploads are premultiplied.
    base_straight: bool = False
    bind_group: Any | None = None
    drawn: tuple[int, int, int, int] | None = None
    version: int | None = None
    # The display compositor read this layer only through its mip chain last frame.
    reducible: bool = False
    # It read the layer only where the view shows it.
    clippable: bool = False
    # Level-0 texels left behind by draws into a display mip level, and that level.
    stale: tuple[int, int, int, int] | None = None
    stale_level: int = 0
    reduced: ReducedInputs | None = None
    signature: Any = None

    def destroy_inputs(self) -> None:
        for texture in (self.base, self.source, self.mask):
            if texture is not None and hasattr(texture, "destroy"):
                texture.destroy()
        self.base = self.source = self.mask = self.bind_group = None
        self.base_key = self.source_key = None
        self.drop_reduced()

    def drop_reduced(self) -> None:
        if self.reduced is not None:
            self.reduced.destroy()
            self.reduced = None


class WgpuProjectivePreviewRenderer:
    """Keep per-layer projective preview inputs resident on one texture manager's device."""

    def __init__(self, bundle: Any, mips: Any = None) -> None:
        self._wgpu = bundle.wgpu
        self._device = bundle.device
        self._queue = bundle.queue
        self._states: dict[str, _LayerState] = {}
        self._layout: Any | None = None
        self._pipelines: dict[bool, Any] = {}
        # The display mip chains of the same texture manager (None: never reduce).
        self._mips = mips
        self._reducer = InputReducer(bundle)
        self._programs: WarpPreviewPrograms | None = None
        self._resident = ResidentBaseUnpacker(bundle)
        self._releaser = UploadReleaser(bundle.queue)
        self.draws = 0
        self.drawn_texels = 0
        # Texel rectangle of the latest sync's draw (None: nothing redrawn).
        self.last_drawn: tuple[int, int, int, int] | None = None

    def __contains__(self, layer_id: object) -> bool:
        return layer_id in self._states

    def sync(
        self,
        textures: dict[str, WgpuTextureHandle],
        layer: Any,
        frame: PreviewFrame,
        *,
        display_level: int = 0,
        visible: tuple[int, int, int, int] | None = None,
    ) -> tuple[WgpuTextureHandle, WgpuTextureUploadReport, tuple[str, ...]]:
        """Draw ``frame`` into the layer's texture.

        ``display_level`` is the finest display mip level the view reads (0: level 0
        may be read). From level 1, a layer the compositor read only through its
        chain last frame is drawn into that chain level instead (``reduced_preview``).
        Otherwise a layer it read only where the view shows it is drawn only within
        ``visible`` (layer texels; ``None``: everywhere).
        """
        layer_id = str(getattr(layer, "id", ""))
        image = getattr(layer, "image", None)
        if not isinstance(image, QImage) or image.isNull():
            raise WgpuTextureError(f"layer {layer_id!r} has no projective preview base")
        size = (int(image.width()), int(image.height()))
        offset = (int(getattr(layer, "offset_x", 0)), int(getattr(layer, "offset_y", 0)))
        version = int(getattr(layer, "texture_version", 0))
        state = self._states.get(layer_id)
        existing = textures.get(layer_id)
        full = False
        resident = None
        if (
            state is None
            or state.size != size
            or existing is None
            or existing.texture is not state.output
        ):
            if state is not None:
                self._drop(textures, layer_id)
            elif existing is not None:
                textures.pop(layer_id, None)
                wanted = getattr(frame, "resident_version", None)
                if resident_matches(existing, wanted, size, offset):
                    resident = existing
                elif hasattr(existing.texture, "destroy"):
                    existing.texture.destroy()
            state = self._create_state(size)
            self._states[layer_id] = state
            full = True
        if state.base_key != frame.base_key:
            self._take_base(state, frame, image, size, resident)
            state.base_key = frame.base_key
            state.bind_group = None
            full = True
        if state.source_key != frame.source.key:
            self._upload_source(state, frame)
            state.bind_group = None
            full = True
        if state.bind_group is None:
            state.bind_group = self._bind_group(state)
            self._releaser.schedule()
        state.version = version
        self._redraw(state, layer_id, frame, offset, size, full, (display_level, visible))
        handle = WgpuTextureHandle(
            texture=state.output,
            view=state.output_view,
            width=size[0],
            height=size[1],
            layer_id=layer_id,
            texture_version=version,
            offset_x=offset[0],
            offset_y=offset[1],
        )
        textures[layer_id] = handle
        return (
            handle,
            WgpuTextureUploadReport(layer_id=layer_id, texture_version=version, uploaded=False),
            (),
        )

    def end(self, textures: dict[str, WgpuTextureHandle], layer_id: str) -> None:
        """The layer shows document pixels again: force a fresh, complete upload."""
        if layer_id in self._states:
            self._drop(textures, layer_id)

    def _redraw(
        self,
        state: _LayerState,
        layer_id: str,
        frame: PreviewFrame,
        offset: tuple[int, int],
        size: tuple[int, int],
        full: bool,
        display: tuple[int, tuple[int, int, int, int] | None],
    ) -> None:
        display_level, visible = display
        signature = frame_signature(frame)
        # The same position drawn again (a repaint after the release): draw it at full size.
        repeat = signature == state.signature
        state.signature = signature
        target = None if full or repeat else self._display_chain(state, layer_id, display_level)
        region = _texel_rect(frame.bounds, offset, size)
        drawn = region
        if target is not None:
            self._draw_reduced(state, frame, offset, size, target)
            state.drawn = drawn
            return
        if full:
            region = (0, 0, size[0], size[1])
        elif state.drawn is not None:
            region = _union(region, state.drawn)
        if state.stale is not None:
            region = _union(region, state.stale)
            state.stale = None
        if visible is not None and state.clippable and not (full or repeat):
            # Texels the view cannot read wait for the full draw after the release.
            clipped = _intersect(region, visible)
            if clipped != region:
                state.stale, state.stale_level = region, 0
            region = clipped
        self._draw(state, frame, offset, region)
        state.drawn = drawn
        if full and display_level >= 1 and self._mips is not None:
            # Reduce the session's inputs now, at mode start, not on the first drag frame.
            sizes = mip_level_sizes(*size)
            if sizes:
                level = min(display_level, len(sizes))
                self._reduced_inputs(state, frame, size, level, sizes[level - 1])
                # And create the pipelines that draw there: compiling one took ~12 ms.
                if isinstance(frame, WarpGpuFrame):
                    self._warp_programs.prepare(frame, premultiplied=True)
                else:
                    self._render_pipeline(True)

    def note_display(self, layer_id: str, *, reducible: bool, clippable: bool) -> None:
        """How the display compositor read the layer: through its chain alone, or
        only where the view shows it."""
        state = self._states.get(layer_id)
        if state is not None:
            state.reducible = reducible
            state.clippable = clippable

    def _display_chain(self, state: _LayerState, layer_id: str, level: int) -> Any | None:
        """The current chain to draw into at ``level``, or ``None`` to draw level 0."""
        if level < 1 or not state.reducible or self._mips is None:
            return None
        chain = self._mips.chain(layer_id)
        if (
            chain is None
            or chain.source is not state.output
            or chain.dirty is not None
            # Its preview programs draw rgba8unorm levels.
            or chain.format != MIP_CHAIN_FORMAT
        ):
            return None
        level = min(level, len(chain.sizes))
        if level < 1 or (state.stale is not None and state.stale_level != level):
            return None
        return chain, level

    def _draw_reduced(
        self,
        state: _LayerState,
        frame: PreviewFrame,
        offset: tuple[int, int],
        size: tuple[int, int],
        target: tuple[Any, int],
    ) -> None:
        chain, level = target
        level_size = chain.sizes[level - 1]
        inputs, source_size = self._reduced_inputs(state, frame, size, level, level_size)
        touched = _texel_rect(frame.bounds, offset, size)
        if state.drawn is not None:
            touched = _union(touched, state.drawn)
        region = scale_rect(touched, size, level_size)
        self._draw(
            state,
            reduced_frame(frame, offset, size, level_size, source_size),
            (0, 0),
            region,
            size=level_size,
            view=chain.level_views[level - 1],
            bind_group=inputs.bind_group,
            straight=False,
        )
        self.last_drawn = None
        encoder = self._device.create_command_encoder()
        self._mips.rebuild_below(encoder, chain, level - 1, region)
        self._queue.submit([encoder.finish()])
        # The chain is current for this version: the compositor must not rebuild it
        # from level 0, which this draw left behind.
        chain.version = state.version
        # Every level-0 texel under the written level texels: the chain is rebuilt from it.
        written = full_rect(region, size, level_size)
        state.stale = written if state.stale is None else _union(state.stale, written)
        state.stale_level = level

    def _reduced_inputs(
        self,
        state: _LayerState,
        frame: PreviewFrame,
        size: tuple[int, int],
        level: int,
        level_size: tuple[int, int],
    ) -> tuple[ReducedInputs, tuple[int, int]]:
        source = frame.source.size
        sizes = mip_level_sizes(*source)
        source_size = sizes[min(level, len(sizes)) - 1] if sizes else source
        inputs = state.reduced
        if (
            inputs is not None
            and inputs.level == level
            and inputs.base_key == state.base_key
            and inputs.source_key == state.source_key
        ):
            return inputs, source_size
        state.drop_reduced()
        encoder = self._device.create_command_encoder()
        reduce = self._reducer.reduce
        inputs = ReducedInputs(
            level=level,
            base_key=state.base_key,
            source_key=state.source_key,
            base=reduce(encoder, state.base, size, level_size, premultiply=state.base_straight),
            source=reduce(encoder, state.source, source, source_size, premultiply=False),
            mask=reduce(encoder, state.mask, source, source_size, premultiply=False),
        )
        self._queue.submit([encoder.finish()])
        inputs.bind_group = self._bind_group(state, inputs)
        state.reduced = inputs
        return inputs, source_size

    def release(self) -> None:
        for state in self._states.values():
            state.destroy_inputs()
            if hasattr(state.uniforms, "destroy"):
                state.uniforms.destroy()
        self._states.clear()
        if self._programs is not None:
            self._programs.release()

    def _drop(self, textures: dict[str, WgpuTextureHandle], layer_id: str) -> None:
        state = self._states.pop(layer_id)
        state.destroy_inputs()
        if hasattr(state.uniforms, "destroy"):
            state.uniforms.destroy()
        handle = textures.get(layer_id)
        if handle is not None and handle.texture is state.output:
            textures.pop(layer_id)
        if hasattr(state.output, "destroy"):
            state.output.destroy()

    def _create_state(self, size: tuple[int, int]) -> _LayerState:
        usage = self._wgpu.TextureUsage
        output = self._device.create_texture(
            size=(size[0], size[1], 1),
            usage=usage.TEXTURE_BINDING | usage.COPY_DST | usage.COPY_SRC | usage.RENDER_ATTACHMENT,
            format=self._wgpu.TextureFormat.rgba8unorm,
        )
        uniforms = self._device.create_buffer(
            size=_PARAMS_BYTES,
            usage=self._wgpu.BufferUsage.UNIFORM | self._wgpu.BufferUsage.COPY_DST,
        )
        return _LayerState(output, output.create_view(), size, uniforms)

    def _texture(self, size: tuple[int, int], texture_format: Any) -> Any:
        usage = self._wgpu.TextureUsage
        return self._device.create_texture(
            size=(size[0], size[1], 1),
            usage=usage.TEXTURE_BINDING | usage.COPY_DST,
            format=texture_format,
        )

    def _upload_image(self, texture: Any, image: QImage, size: tuple[int, int]) -> Any:
        if image.format() != QImage.Format.Format_ARGB32_Premultiplied:
            image = image.convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
        if texture is not None and hasattr(texture, "destroy"):
            texture.destroy()
        texture = self._texture(size, self._wgpu.TextureFormat.bgra8unorm)
        width, height = size
        rows = np.frombuffer(image.constBits(), np.uint8).reshape(height, image.bytesPerLine())
        self._write(texture, np.ascontiguousarray(rows[:, : width * 4]), width * 4, size)
        return texture

    def _take_base(
        self,
        state: _LayerState,
        frame: PreviewFrame,
        image: QImage,
        size: tuple[int, int],
        resident: WgpuTextureHandle | None,
    ) -> None:
        if resident is not None:
            if state.base is not None and hasattr(state.base, "destroy"):
                state.base.destroy()
            state.base, state.base_straight = self._resident.take(resident), True
            return
        uncut = getattr(frame, "uncut_base", None)
        state.base = self._upload_image(state.base, uncut() if uncut else image, size)
        state.base_straight = False

    def _upload_source(self, state: _LayerState, frame: PreviewFrame) -> None:
        for texture in (state.source, state.mask):
            if texture is not None and hasattr(texture, "destroy"):
                texture.destroy()
        source = frame.source
        size = source.size
        state.source = self._texture(size, self._wgpu.TextureFormat.bgra8unorm)
        self._write(state.source, source.pixels, size[0] * 4, size)
        state.mask = self._texture(size, self._wgpu.TextureFormat.r8unorm)
        self._write(state.mask, source.mask, size[0], size)
        state.source_key = source.key

    def _write(self, texture: Any, data: np.ndarray, row_bytes: int, size: tuple[int, int]) -> None:
        self._queue.write_texture(
            {"texture": texture, "origin": (0, 0, 0)},
            data,
            {"bytes_per_row": row_bytes, "rows_per_image": size[1]},
            (size[0], size[1], 1),
        )

    def _draw(
        self,
        state: _LayerState,
        frame: PreviewFrame,
        offset: tuple[int, int],
        region: tuple[int, int, int, int],
        *,
        size: tuple[int, int] | None = None,
        view: Any = None,
        bind_group: Any = None,
        straight: bool | None = None,
    ) -> None:
        """Draw into level 0, or with ``view`` into a display mip level, premultiplied."""
        size = state.size if size is None else size
        premultiplied = view is not None
        straight = state.base_straight if straight is None else straight
        x0, y0, x1, y1 = region
        self.last_drawn = None
        if x1 <= x0 or y1 <= y0:
            return
        self.last_drawn = region
        if isinstance(frame, WarpGpuFrame):
            data = self._warp_programs.uniforms(frame, offset, size)
            self._warp_programs.stage(frame, offset, size)
        else:
            inverse = texel_inverse(frame.inverse, offset)
            width, height = frame.source.size
            params = np.zeros((5, 4), dtype=np.float32)
            params[:3, :3] = inverse
            params[3] = (
                width,
                height,
                1.0 if frame.source.binary else 0.0,
                1.0 if straight else 0.0,
            )
            if frame.hole is not None:
                params[4] = (frame.hole[0] - offset[0], frame.hole[1] - offset[1], 1.0, 0.0)
            data = params.tobytes()
        self._queue.write_buffer(state.uniforms, 0, data)
        encoder = self._device.create_command_encoder()
        render_pass = encoder.begin_render_pass(
            color_attachments=[
                {
                    "view": state.output_view if view is None else view,
                    "resolve_target": None,
                    "clear_value": (0.0, 0.0, 0.0, 0.0),
                    "load_op": self._wgpu.LoadOp.load,
                    "store_op": self._wgpu.StoreOp.store,
                }
            ]
        )
        group = state.bind_group if bind_group is None else bind_group
        render_pass.set_bind_group(0, group, [], 0, 999999)
        render_pass.set_scissor_rect(x0, y0, x1 - x0, y1 - y0)
        if isinstance(frame, WarpGpuFrame):
            self._warp_programs.record(render_pass, frame, premultiplied=premultiplied)
        else:
            render_pass.set_pipeline(self._render_pipeline(premultiplied))
            render_pass.draw(3, 1, 0, 0)
        render_pass.end()
        self._queue.submit([encoder.finish()])
        self.draws += 1
        self.drawn_texels += (x1 - x0) * (y1 - y0)

    def _bind_group(self, state: _LayerState, inputs: ReducedInputs | None = None) -> Any:
        base, source, mask = (
            (state.base, state.source, state.mask)
            if inputs is None
            else (inputs.base, inputs.source, inputs.mask)
        )
        return self._device.create_bind_group(
            layout=self._bind_group_layout,
            entries=[
                {
                    "binding": 0,
                    "resource": {"buffer": state.uniforms, "offset": 0, "size": _PARAMS_BYTES},
                },
                {"binding": 1, "resource": base.create_view()},
                {"binding": 2, "resource": source.create_view()},
                {"binding": 3, "resource": mask.create_view()},
            ],
        )

    @property
    def _warp_programs(self) -> WarpPreviewPrograms:
        if self._programs is None:
            self._programs = WarpPreviewPrograms(self._wgpu, self._device, self._bind_group_layout)
        return self._programs

    @property
    def _bind_group_layout(self) -> Any:
        if self._layout is None:
            stage = self._wgpu.ShaderStage.FRAGMENT
            texture = {
                "sample_type": self._wgpu.TextureSampleType.float,
                "view_dimension": "2d",
            }
            self._layout = self._device.create_bind_group_layout(
                entries=[
                    {
                        "binding": 0,
                        # Mesh cells place their rectangles from the control points.
                        "visibility": stage | self._wgpu.ShaderStage.VERTEX,
                        "buffer": {"type": self._wgpu.BufferBindingType.uniform},
                    },
                    *(
                        {"binding": binding, "visibility": stage, "texture": texture}
                        for binding in (1, 2, 3)
                    ),
                ]
            )
        return self._layout

    def _render_pipeline(self, premultiplied: bool = False) -> Any:
        pipeline = self._pipelines.get(premultiplied)
        if pipeline is not None:
            return pipeline
        try:
            module = self._device.create_shader_module(code=PROJECTIVE_PREVIEW_WGSL)
            layout = self._device.create_pipeline_layout(
                bind_group_layouts=[self._bind_group_layout]
            )
            pipeline = self._device.create_render_pipeline(
                layout=layout,
                vertex={"module": module, "entry_point": "vs_main", "buffers": []},
                fragment={
                    "module": module,
                    "entry_point": "fs_main",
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
            raise WgpuShaderError(f"failed to create projective preview pipeline: {exc}") from exc
        self._pipelines[premultiplied] = pipeline
        return pipeline


def _texel_rect(
    bounds: tuple[int, int, int, int], offset: tuple[int, int], size: tuple[int, int]
) -> tuple[int, int, int, int]:
    # One extra texel: bilinear taps reach one pixel past the quad's bounding box.
    x0, y0, x1, y1 = bounds
    return (
        max(0, x0 - 1 - offset[0]),
        max(0, y0 - 1 - offset[1]),
        min(size[0], x1 + 1 - offset[0]),
        min(size[1], y1 + 1 - offset[1]),
    )


def _intersect(
    first: tuple[int, int, int, int], second: tuple[int, int, int, int]
) -> tuple[int, int, int, int]:
    x0, y0 = max(first[0], second[0]), max(first[1], second[1])
    x1, y1 = min(first[2], second[2]), min(first[3], second[3])
    return (x0, y0, max(x0, x1), max(y0, y1))


def _union(
    first: tuple[int, int, int, int], second: tuple[int, int, int, int]
) -> tuple[int, int, int, int]:
    if first[2] <= first[0] or first[3] <= first[1]:
        return second
    if second[2] <= second[0] or second[3] <= second[1]:
        return first
    return (
        min(first[0], second[0]),
        min(first[1], second[1]),
        max(first[2], second[2]),
        max(first[3], second[3]),
    )
