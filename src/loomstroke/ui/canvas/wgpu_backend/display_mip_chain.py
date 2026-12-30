"""Display-only mip chains for zoomed-out view-resolution compositing.

A layer texture keeps its exact canvas pixels for 1:1 and zoomed-in display,
export and readback. When the view shows the page smaller than 1:1, the blend
shader instead reads a prefiltered chain of smaller copies, so fine lines and
screentones do not alias into moire.

The chain holds the levels below the layer texture: level ``k`` of the chain
is source level ``k + 1``. Each level is ``floor(previous / 2)`` texels on each
side (at least 1), the WebGPU mip size rule, and is the exact area average of
the previous one over the non-integer ratio, so every level covers the same
normalized extent as the layer texture. Levels are stored
premultiplied: layer textures are straight alpha, and averaging straight
colors would pull transparent black into antialiased edges.

The chain is built lazily on the first zoomed-out draw of a layer and then
kept current from the texture manager's upload rectangles, so painting while
zoomed out rebuilds only the touched texels of each level.

A chain is ``rgba8unorm``, or ``rgba16float`` for an ``rgba16float`` source (a
16-bit layer of a 16-bit document, Step 5-8c), so zooming out keeps its precision.
"""

from __future__ import annotations

import logging
import math
import struct
from dataclasses import dataclass, field
from typing import Any

from .sparse_tile_atlas import (
    TEXEL_BYTES,
    SparseLayerTexture,
    SparseStandIns,
    is_sparse,
    sparse_texel_wgsl,
)

logger = logging.getLogger(__name__)

Rect = tuple[int, int, int, int]

MIP_CHAIN_FORMAT = "rgba8unorm"
FLOAT_MIP_CHAIN_FORMAT = "rgba16float"
_PARAMS_BYTES = 32

MIP_DOWNSAMPLE_WGSL = """
struct DownsampleParams {
    src_size: vec2<f32>,
    dst_size: vec2<f32>,
    premultiply: f32,
    sparse: f32,
    _pad1: vec2<f32>,
};

@group(0) @binding(0) var src_tex: texture_2d<f32>;
@group(0) @binding(1) var<uniform> params: DownsampleParams;
/*SPARSE_TEXEL*/

@vertex
fn vs_main(@builtin(vertex_index) vertex_index: u32) -> @builtin(position) vec4<f32> {
    let corner = vec2<f32>(f32((vertex_index << 1u) & 2u), f32(vertex_index & 2u));
    return vec4<f32>(corner.x * 2.0 - 1.0, 1.0 - corner.y * 2.0, 0.0, 1.0);
}

fn source_texel(p: vec2<i32>) -> vec4<f32> {
    let last = vec2<i32>(params.src_size) - 1;
    let at = clamp(p, vec2<i32>(0), last);
    var color = textureLoad(src_tex, at, 0);
    if (params.sparse > 0.5) {
        color = sparse_texel(at);
    }
    if (params.premultiply > 0.5) {
        return vec4<f32>(color.rgb * color.a, color.a);
    }
    return color;
}

@fragment
fn fs_main(@builtin(position) position: vec4<f32>) -> @location(0) vec4<f32> {
    // Exact box (area) average over this texel's footprint in the previous
    // level. Sizes round down, so the ratio is below 3 (exactly 3 only for a
    // side of 3 -> 1) and the footprint spans at most 4 texels.
    let ratio = params.src_size / params.dst_size;
    let texel = floor(position.xy);
    let lo = texel * ratio;
    let hi = (texel + 1.0) * ratio;
    let first = vec2<i32>(floor(lo));
    var total = vec4<f32>(0.0);
    for (var j = 0; j < 4; j = j + 1) {
        let y = first.y + j;
        let wy = min(f32(y + 1), hi.y) - max(f32(y), lo.y);
        if (wy <= 0.0) {
            continue;
        }
        for (var i = 0; i < 4; i = i + 1) {
            let x = first.x + i;
            let wx = min(f32(x + 1), hi.x) - max(f32(x), lo.x);
            if (wx <= 0.0) {
                continue;
            }
            total = total + source_texel(vec2<i32>(x, y)) * (wx * wy);
        }
    }
    return total / (ratio.x * ratio.y);
}
""".replace("/*SPARSE_TEXEL*/", sparse_texel_wgsl(2, 3))


def derived_key(layer_id: str) -> str:
    """Cache key for a layer's filter or style output."""

    return f"derived:{layer_id}"


def minify_chain_for_draw(
    compositor: Any,
    encoder: Any,
    layer: Any,
    texture: Any,
    source: Any,
    *,
    prescale: int,
    backdrop: Any,
) -> _Chain | None:
    """Display mip chain for one raster draw, or ``None`` to sample 1:1.

    Only a view that shows the page smaller than 1:1 reads a chain. Export,
    offscreen readback and canvas-resolution compositing never set a view,
    and 1:1 or zoomed-in display keeps reading the exact texels. Prescaled
    vector and text rasters already match the view, and a style backdrop is
    in target space.
    """

    view = getattr(compositor, "_view", None)
    if view is None or backdrop is not None or prescale > 1:
        return None
    # A rotated 1:1 view must keep exact texels despite rounding.
    if min_view_scale(view) >= 1.0 - 1e-6:
        return None
    mips: WgpuDisplayMipCache = compositor.texture_manager.display_mips
    layer_id = str(getattr(layer, "id", ""))
    if source is texture and is_sparse(texture) and texture.texture.resident == 0:
        # An empty sparse layer reads transparent at every level.
        return None
    if source is texture:
        return mips.chain_for(encoder, layer_id, source, version=int(texture.texture_version))
    # Filter and style outputs have no upload record: rebuild per draw.
    return mips.chain_for(encoder, derived_key(layer_id), source, version=-1, rebuild=True)


def min_view_scale(view: Any) -> float:
    """Smallest stretch of the view's linear part (its minor singular value)."""

    a, b, c, d = (float(value) for value in view.affine[:4])
    half_trace = 0.5 * (a * a + b * b + c * c + d * d)
    det = a * d - b * c
    root = math.sqrt(max(half_trace * half_trace - det * det, 0.0))
    return math.sqrt(max(half_trace - root, 0.0))


def mip_level_sizes(width: int, height: int) -> tuple[tuple[int, int], ...]:
    """Sizes of the chain levels below a ``width`` x ``height`` texture."""

    sizes: list[tuple[int, int]] = []
    w, h = max(1, int(width)), max(1, int(height))
    while w > 1 or h > 1:
        w, h = max(1, w // 2), max(1, h // 2)
        sizes.append((w, h))
    return tuple(sizes)


def _scaled_rect(rect: Rect, src: tuple[int, int], dst: tuple[int, int]) -> Rect:
    """Texels of ``dst`` whose footprint touches ``rect`` of ``src``."""

    x0, y0, x1, y1 = rect
    rx, ry = src[0] / dst[0], src[1] / dst[1]
    return (
        max(0, int(x0 // rx)),
        max(0, int(y0 // ry)),
        min(dst[0], -int(-x1 // rx)),
        min(dst[1], -int(-y1 // ry)),
    )


def _union(a: Rect | None, b: Rect) -> Rect:
    if a is None:
        return b
    return (min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3]))


@dataclass(eq=False)
class _Chain:
    source: Any
    source_size: tuple[int, int]
    texture: Any
    view: Any
    sizes: tuple[tuple[int, int], ...]
    level_views: list[Any]
    uniforms: list[Any]
    bind_groups: list[Any] = field(default_factory=list)
    dirty: Rect | None = None
    version: int = -1
    format: str = MIP_CHAIN_FORMAT

    def destroy(self) -> None:
        for buffer in self.uniforms:
            if hasattr(buffer, "destroy"):
                buffer.destroy()
        if hasattr(self.texture, "destroy"):
            self.texture.destroy()

    @property
    def levels(self) -> int:
        """Source levels the shader can read, the layer texture included."""

        return len(self.sizes) + 1

    @property
    def bytes(self) -> int:
        texel = TEXEL_BYTES[self.format]
        return sum(width * height * texel for width, height in self.sizes)


def chain_format_for(source: Any) -> str:
    """``rgba16float`` for a float layer texture or render target, else ``rgba8unorm``."""

    found = getattr(source, "texture_format", None) or getattr(source, "format", None)
    return FLOAT_MIP_CHAIN_FORMAT if found == FLOAT_MIP_CHAIN_FORMAT else MIP_CHAIN_FORMAT


class WgpuDisplayMipCache:
    """Per-layer display mip chains, kept current from upload rectangles."""

    def __init__(self, bundle: Any) -> None:
        self._wgpu = bundle.wgpu
        self._device = bundle.device
        self._queue = bundle.queue
        self._chains: dict[str, _Chain] = {}
        self._pipelines: dict[str, Any] = {}
        self._layout: Any | None = None
        self._stand_ins = SparseStandIns(bundle)
        self.built_texels = 0
        self.builds = 0

    def __contains__(self, key: object) -> bool:
        return key in self._chains

    def mark_dirty(self, key: str, texture: Any, rect: Rect | None) -> None:
        """Record that ``rect`` (``None``: everything) of ``texture`` changed."""

        chain = self._chains.get(key)
        if chain is None or chain.source is not texture:
            return
        width, height = chain.source_size
        whole = (0, 0, width, height)
        chain.dirty = whole if rect is None else _union(chain.dirty, rect)

    def chain_for(
        self, encoder: Any, key: str, source: Any, *, version: int, rebuild: bool = False
    ) -> _Chain | None:
        """Return the current chain for ``source``, recording any rebuild.

        ``version`` is the source's content version. A version change that
        arrived without an upload rectangle rebuilds the whole chain, so a
        writer that bypasses the texture manager can never leave stale levels.
        ``rebuild`` forces a full rebuild, for sources with no upload record.
        """

        size = (int(source.width), int(source.height))
        if size[0] <= 1 and size[1] <= 1:
            return None
        chain_format = chain_format_for(source)
        chain = self._chains.get(key)
        if chain is not None and chain.format != chain_format:
            self.forget(key)
            chain = None
        if chain is not None and rebuild and chain.source_size == size:
            # Rebuilt in full anyway: a new output texture of the same size
            # (render targets are not kept across frames) reuses the levels.
            chain.source = source.texture
        elif chain is not None and (
            chain.source is not source.texture or chain.source_size != size
        ):
            self.forget(key)
            chain = None
        if chain is None:
            try:
                chain = self._create(source.texture, size, chain_format)
            except Exception:  # pragma: no cover - backend/platform dependent
                logger.warning("display mip chain unavailable for %s", key, exc_info=True)
                return None
            self._chains[key] = chain
        if rebuild or (chain.version != version and chain.dirty is None):
            chain.dirty = (0, 0, size[0], size[1])
        chain.version = version
        if chain.dirty is not None:
            self._build(encoder, chain, source, chain.dirty)
            chain.dirty = None
        return chain

    def chain(self, key: str) -> _Chain | None:
        return self._chains.get(key)

    def rebuild_below(self, encoder: Any, chain: _Chain, index: int, rect: Rect) -> None:
        """Rebuild the levels below chain level ``index`` from ``rect`` of it.

        A selection preview draws straight into a chain level (``reduced_preview``);
        the levels above it and the layer texture are then left as they were.
        """

        if not chain.bind_groups:
            return
        pipeline = self._render_pipeline(chain.format)
        previous = chain.sizes[index]
        region = rect
        for level in range(index + 1, len(chain.sizes)):
            current = chain.sizes[level]
            region = _scaled_rect(region, previous, current)
            previous = current
            if not self._draw_level(encoder, chain, pipeline, level, region):
                break

    def forget(self, key: str) -> None:
        for name in (key, derived_key(key)):
            chain = self._chains.pop(name, None)
            if chain is not None:
                chain.destroy()

    def release(self) -> None:
        for key in tuple(self._chains):
            self.forget(key)

    def estimated_bytes(self) -> int:
        return sum(chain.bytes for chain in self._chains.values())

    def _create(
        self, source: Any, size: tuple[int, int], chain_format: str = MIP_CHAIN_FORMAT
    ) -> _Chain:
        sizes = mip_level_sizes(*size)
        usage = self._wgpu.TextureUsage.TEXTURE_BINDING | self._wgpu.TextureUsage.RENDER_ATTACHMENT
        texture = self._device.create_texture(
            size=(sizes[0][0], sizes[0][1], 1),
            usage=usage,
            format=chain_format,
            mip_level_count=len(sizes),
        )
        level_views = [
            texture.create_view(base_mip_level=level, mip_level_count=1)
            for level in range(len(sizes))
        ]
        uniforms = []
        previous = size
        sparse = 1.0 if isinstance(source, SparseLayerTexture) else 0.0
        for level, current in enumerate(sizes):
            first = 1.0 if level == 0 else 0.0
            data = struct.pack("8f", *previous, *current, first, first * sparse, 0.0, 0.0)
            uniforms.append(
                self._device.create_buffer_with_data(
                    data=data, usage=self._wgpu.BufferUsage.UNIFORM
                )
            )
            previous = current
        return _Chain(
            source=source,
            source_size=size,
            texture=texture,
            view=texture.create_view(),
            sizes=sizes,
            level_views=level_views,
            uniforms=uniforms,
            format=chain_format,
        )

    def _bind_groups(self, chain: _Chain, source: Any) -> list[Any]:
        layout = self._pipeline_layout()
        sparse = is_sparse(source)
        first = self._stand_ins.color() if sparse else source.view
        inputs = [first, *chain.level_views[:-1]]
        atlas, table = self._stand_ins.sparse_views(source)
        stand_in_atlas, stand_in_table = self._stand_ins.atlas(), self._stand_ins.table()
        return [
            self._device.create_bind_group(
                layout=layout,
                entries=[
                    {"binding": 0, "resource": view},
                    {
                        "binding": 1,
                        "resource": {"buffer": uniform, "offset": 0, "size": _PARAMS_BYTES},
                    },
                    {"binding": 2, "resource": atlas if level == 0 else stand_in_atlas},
                    {"binding": 3, "resource": table if level == 0 else stand_in_table},
                ],
            )
            for level, (view, uniform) in enumerate(zip(inputs, chain.uniforms, strict=True))
        ]

    def _build(self, encoder: Any, chain: _Chain, source: Any, rect: Rect) -> None:
        # The layer texture's view object (or a sparse layer's atlas) can change
        # while its texture stays, so level 0's binding is rebuilt every update.
        chain.bind_groups = self._bind_groups(chain, source)
        pipeline = self._render_pipeline(chain.format)
        previous = chain.source_size
        region = rect
        for level, current in enumerate(chain.sizes):
            region = _scaled_rect(region, previous, current)
            previous = current
            if not self._draw_level(encoder, chain, pipeline, level, region):
                break
        self.builds += 1

    def _draw_level(
        self, encoder: Any, chain: _Chain, pipeline: Any, level: int, region: Rect
    ) -> bool:
        x0, y0, x1, y1 = region
        if x1 <= x0 or y1 <= y0:
            return False
        render_pass = encoder.begin_render_pass(
            color_attachments=[
                {
                    "view": chain.level_views[level],
                    "resolve_target": None,
                    "clear_value": (0.0, 0.0, 0.0, 0.0),
                    "load_op": self._wgpu.LoadOp.load,
                    "store_op": self._wgpu.StoreOp.store,
                }
            ]
        )
        render_pass.set_pipeline(pipeline)
        render_pass.set_bind_group(0, chain.bind_groups[level], [], 0, 999999)
        render_pass.set_scissor_rect(x0, y0, x1 - x0, y1 - y0)
        render_pass.draw(3, 1, 0, 0)
        render_pass.end()
        self.built_texels += (x1 - x0) * (y1 - y0)
        return True

    def _pipeline_layout(self) -> Any:
        if self._layout is None:
            self._layout = self._device.create_bind_group_layout(
                entries=[
                    {
                        "binding": 0,
                        "visibility": self._wgpu.ShaderStage.FRAGMENT,
                        "texture": {
                            "sample_type": self._wgpu.TextureSampleType.float,
                            "view_dimension": "2d",
                        },
                    },
                    {
                        "binding": 1,
                        "visibility": self._wgpu.ShaderStage.FRAGMENT,
                        "buffer": {"type": self._wgpu.BufferBindingType.uniform},
                    },
                    {
                        "binding": 2,
                        "visibility": self._wgpu.ShaderStage.FRAGMENT,
                        "texture": {
                            "sample_type": self._wgpu.TextureSampleType.float,
                            "view_dimension": "2d-array",
                        },
                    },
                    {
                        "binding": 3,
                        "visibility": self._wgpu.ShaderStage.FRAGMENT,
                        "texture": {
                            "sample_type": self._wgpu.TextureSampleType.uint,
                            "view_dimension": "2d",
                        },
                    },
                ]
            )
        return self._layout

    def _render_pipeline(self, chain_format: str = MIP_CHAIN_FORMAT) -> Any:
        if chain_format not in self._pipelines:
            module = self._device.create_shader_module(code=MIP_DOWNSAMPLE_WGSL)
            self._pipelines[chain_format] = self._device.create_render_pipeline(
                layout=self._device.create_pipeline_layout(
                    bind_group_layouts=[self._pipeline_layout()]
                ),
                vertex={"module": module, "entry_point": "vs_main", "buffers": []},
                fragment={
                    "module": module,
                    "entry_point": "fs_main",
                    "targets": [{"format": chain_format, "write_mask": self._wgpu.ColorWrite.ALL}],
                },
                primitive={
                    "topology": self._wgpu.PrimitiveTopology.triangle_list,
                    "strip_index_format": None,
                    "front_face": self._wgpu.FrontFace.ccw,
                    "cull_mode": self._wgpu.CullMode.none,
                },
            )
        return self._pipelines[chain_format]
