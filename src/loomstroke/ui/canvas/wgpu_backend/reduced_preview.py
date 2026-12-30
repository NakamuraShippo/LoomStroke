"""Draw a zoomed-out selection preview straight into its display mip level.

When the view shows the page at half size or smaller, the blend shader never reads
a layer's level 0, only its display mip chain (``display_mip_chain``). Drawing the
preview at full size every drag frame and then rebuilding the chain from it costs
an 8K page about 64 million texels twice per frame.

Instead the selected pixels, their coverage and the base are reduced once per
session to the size of the chain level the view reads first, and each frame is
drawn there by the unchanged preview shaders: ``reduced_frame`` rescales the frame's
geometry to that level's texels. The levels below are rebuilt from it. Level 0
and the levels above it fall behind; the renderer remembers that region and draws
it at full size as soon as anything may read it again.

Only the display changes: commits still sample on the CPU. The reduced picture
is a box average of the inputs warped by the same map, so it is close to, but
not exactly, the chain built from a full-size draw. A selection edge over a
varying base can differ slightly until the full-size draw replaces it.
"""

from __future__ import annotations

import math
import struct
from dataclasses import dataclass, replace
from typing import Any

import numpy as np

from loomstroke.core.selection_projective_gpu import ProjectiveGpuFrame, texel_inverse
from loomstroke.core.selection_warp_gpu import (
    CageGpuMesh,
    CageGpuWarp,
    MeshGpuWarp,
    TriangleGpuWarp,
)

from .display_minify_wgsl import DISPLAY_MINIFY_MAX_TAPS
from .display_mip_chain import mip_level_sizes
from .types import WgpuShaderError

Rect = tuple[int, int, int, int]
Size = tuple[int, int]

REDUCED_FORMAT = "rgba8unorm"
_PARAMS_BYTES = 32
# The blend shader's level of detail is computed in float32: stay clear of a whole level.
_LOD_MARGIN = 1e-3
# Texels past the view kept current: cubic B-spline taps on chain levels up to 4 reach this far.
_VISIBLE_MARGIN = 64

_REDUCE_WGSL = """
struct Params {
    src_size: vec2<f32>,
    dst_size: vec2<f32>,
    premultiply: f32,
    _pad0: f32,
    _pad1: vec2<f32>,
};

@group(0) @binding(0) var src_tex: texture_2d<f32>;
@group(0) @binding(1) var<uniform> params: Params;

@vertex
fn vs_main(@builtin(vertex_index) index: u32) -> @builtin(position) vec4<f32> {
    let uv = vec2<f32>(f32((index << 1u) & 2u), f32(index & 2u));
    return vec4<f32>(uv.x * 2.0 - 1.0, 1.0 - uv.y * 2.0, 0.0, 1.0);
}

// Exact area average over the texel's footprint, premultiplied like the chain.
@fragment
fn fs_main(@builtin(position) position: vec4<f32>) -> @location(0) vec4<f32> {
    let ratio = params.src_size / params.dst_size;
    let texel = floor(position.xy);
    let lo = texel * ratio;
    let hi = (texel + 1.0) * ratio;
    let first = vec2<i32>(floor(lo));
    let last = vec2<i32>(ceil(hi)) - 1;
    let limit = vec2<i32>(params.src_size) - 1;
    var total = vec4<f32>(0.0);
    for (var y = first.y; y <= last.y; y = y + 1) {
        let wy = min(f32(y + 1), hi.y) - max(f32(y), lo.y);
        for (var x = first.x; x <= last.x; x = x + 1) {
            let wx = min(f32(x + 1), hi.x) - max(f32(x), lo.x);
            var c = textureLoad(src_tex, clamp(vec2<i32>(x, y), vec2<i32>(0), limit), 0);
            if (params.premultiply > 0.5) {
                c = vec4<f32>(c.rgb * c.a, c.a);
            }
            total = total + c * (wx * wy);
        }
    }
    return total / (ratio.x * ratio.y);
}
"""


def display_level(view: Any, levels: int) -> int:
    """Lowest source level the blend shader reads for this view, or 0.

    Mirrors ``sample_minified`` for a raster drawn one texel per canvas pixel:
    the footprint's axes are the inverse singular values of the view's linear
    part, and every tap reads at the level of detail of the major axis divided
    by the tap count, or one level finer.
    """

    if view is None or levels < 1:
        return 0
    a, b, c, d = (float(value) for value in view.affine[:4])
    half_trace = 0.5 * (a * a + b * b + c * c + d * d)
    det = a * d - b * c
    root = math.sqrt(max(half_trace * half_trace - det * det, 0.0))
    smallest = math.sqrt(max(half_trace - root, 0.0))
    largest = math.sqrt(half_trace + root)
    if smallest <= 0.0:
        return 0
    major, minor = 1.0 / smallest, 1.0 / largest
    taps = min(max(math.ceil(major / max(minor, 1e-4) - 0.01), 1), int(DISPLAY_MINIFY_MAX_TAPS))
    lod = math.log2(max(major / taps, 1.0))
    return max(0, min(levels, math.floor(lod - _LOD_MARGIN)))


def preview_display_level(compositor: Any, layer: Any) -> int:
    """``display_level`` for a selection preview layer about to be synced, else 0."""

    if getattr(layer, "projective_preview", None) is None:
        return 0
    image = getattr(layer, "image", None)
    if image is None:
        return 0
    levels = len(mip_level_sizes(int(image.width()), int(image.height())))
    return display_level(getattr(compositor, "_view", None), levels)


def preview_visible_rect(compositor: Any, layer: Any) -> Rect | None:
    """Texels of a selection preview layer the view can read, or ``None`` for all.

    The view's target corners map back to the canvas; their bounding box, less the
    layer offset and widened by ``_VISIBLE_MARGIN`` for the minifying filters'
    reach, is clipped to the layer.
    """

    if getattr(layer, "projective_preview", None) is None:
        return None
    view = getattr(compositor, "_view", None)
    image = getattr(layer, "image", None)
    if view is None or image is None:
        return None
    inverse = view.inverse()
    if inverse is None:
        return None
    a, b, c, d, tx, ty = inverse
    corners = ((0, 0), (view.width, 0), (0, view.height), (view.width, view.height))
    xs = [a * x + b * y + tx for x, y in corners]
    ys = [c * x + d * y + ty for x, y in corners]
    ox = int(getattr(layer, "offset_x", 0) or 0)
    oy = int(getattr(layer, "offset_y", 0) or 0)
    x0 = max(0, math.floor(min(xs)) - ox - _VISIBLE_MARGIN)
    y0 = max(0, math.floor(min(ys)) - oy - _VISIBLE_MARGIN)
    x1 = min(int(image.width()), math.ceil(max(xs)) - ox + _VISIBLE_MARGIN)
    y1 = min(int(image.height()), math.ceil(max(ys)) - oy + _VISIBLE_MARGIN)
    return (x0, y0, max(x0, x1), max(y0, y1))


def note_preview_draw(
    compositor: Any, layer: Any, unfiltered: bool, chain: Any, region: Any
) -> None:
    """Record how the display read a preview layer.

    A layer drawn without filters or styles, one texel per canvas pixel, is read
    only where the view shows it (``clippable``), and through its chain alone when
    the view is zoomed out (``reducible``). The next frame may then draw only the
    visible part, or into the chain. The renderer checks the view each frame.
    """

    if getattr(layer, "projective_preview", None) is None:
        return
    renderer = getattr(compositor.texture_manager, "_projective", None)
    if renderer is None:
        return
    plain = unfiltered and region is not None and getattr(region, "inverse_affine", None) is None
    renderer.note_display(
        str(getattr(layer, "id", "")), reducible=plain and chain is not None, clippable=plain
    )


def scale_rect(rect: Rect, size: Size, level_size: Size) -> Rect:
    """Texels of a level that a level-0 rectangle touches, plus one for bilinear reach."""

    rx, ry = size[0] / level_size[0], size[1] / level_size[1]
    x0, y0, x1, y1 = rect
    return (
        max(0, math.floor(x0 / rx) - 1),
        max(0, math.floor(y0 / ry) - 1),
        min(level_size[0], math.ceil(x1 / rx) + 1),
        min(level_size[1], math.ceil(y1 / ry) + 1),
    )


def full_rect(rect: Rect, size: Size, level_size: Size) -> Rect:
    """Level-0 texels under a rectangle of level texels."""

    rx, ry = size[0] / level_size[0], size[1] / level_size[1]
    x0, y0, x1, y1 = rect
    return (
        max(0, math.floor(x0 * rx)),
        max(0, math.floor(y0 * ry)),
        min(size[0], math.ceil(x1 * rx)),
        min(size[1], math.ceil(y1 * ry)),
    )


@dataclass(frozen=True, slots=True)
class _LevelSource:
    """What the uniform builders read from a source: its level size, soft coverage."""

    key: int
    size: Size
    binary: bool = False


def reduced_frame(
    frame: Any, offset: tuple[int, int], size: Size, level_size: Size, source_level: Size
) -> Any:
    """``frame`` in the texels of a reduced layer level, with a zero layer offset.

    ``size`` is the layer's size and ``level_size`` the level's; ``source_level`` is
    the reduced size of the selected pixels. Destination positions are pixel-edge
    coordinates relative to the layer, so they divide by the layer's ratio; source
    positions divide by the source's ratio.
    """

    src = frame.source.size
    dx, dy = size[0] / level_size[0], size[1] / level_size[1]
    sx, sy = src[0] / source_level[0], src[1] / source_level[1]
    source = _LevelSource(frame.source.key, source_level)

    def bounds(rect: Rect) -> Rect:
        x0, y0, x1, y1 = rect
        return (
            math.floor((x0 - offset[0]) / dx),
            math.floor((y0 - offset[1]) / dy),
            math.ceil((x1 - offset[0]) / dx),
            math.ceil((y1 - offset[1]) / dy),
        )

    def placed(points: np.ndarray) -> np.ndarray:
        result = np.array(points, dtype=np.float64, copy=True)
        result[:, 0] = (result[:, 0] - offset[0]) / dx
        result[:, 1] = (result[:, 1] - offset[1]) / dy
        return result

    def rest(points: np.ndarray) -> np.ndarray:
        result = np.array(points, dtype=np.float64, copy=True)
        result[:, 0] /= sx
        result[:, 1] /= sy
        return result

    if isinstance(frame, ProjectiveGpuFrame):
        # Pixel indices: level index k covers level-0 indices around (k + 0.5) * r - 0.5.
        to_full = np.array(((dx, 0.0, 0.5 * (dx - 1.0)), (0.0, dy, 0.5 * (dy - 1.0)), (0, 0, 1)))
        to_level = np.array(
            (
                (1.0 / sx, 0.0, 0.5 * (1.0 / sx - 1.0)),
                (0.0, 1.0 / sy, 0.5 * (1.0 / sy - 1.0)),
                (0, 0, 1),
            )
        )
        inverse = to_level @ texel_inverse(frame.inverse, offset) @ to_full
        hole = frame.hole
        if hole is not None:
            hole = ((hole[0] - offset[0]) / sx, (hole[1] - offset[1]) / sy)
        return replace(
            frame, source=source, inverse=inverse, bounds=bounds(frame.bounds), hole=hole
        )
    warp = frame.warp
    if isinstance(warp, MeshGpuWarp):
        warp = replace(
            warp,
            points=placed(warp.points).astype(np.float32),
            grid_x=(warp.grid_x / np.float32(sx)).astype(np.float32),
            grid_y=(warp.grid_y / np.float32(sy)).astype(np.float32),
            bounds=bounds(warp.bounds),
        )
    elif isinstance(warp, CageGpuWarp):
        affine = warp.affine
        if affine is not None:
            # Destination-relative pixels to source pixels, both now in level texels.
            affine = np.array(affine, dtype=np.float64, copy=True)
            affine[:, 0] *= dx
            affine[:, 1] *= dy
            affine[0] /= sx
            affine[1] /= sy
        mesh = warp.mesh
        if mesh is not None:
            mesh = CageGpuMesh(
                rest=rest(mesh.rest),
                placed=_relative(mesh.placed, dx, dy),
                triangles=mesh.triangles,
            )
        origin = ((warp.origin[0] - offset[0]) / dx, (warp.origin[1] - offset[1]) / dy)
        warp = replace(
            warp,
            source=rest(warp.source),
            destination=_relative(warp.destination, dx, dy),
            origin=origin,
            affine=affine,
            source_size=source_level,
            bounds=bounds(warp.bounds),
            mesh=mesh,
        )
    elif isinstance(warp, TriangleGpuWarp):
        origin = ((warp.origin[0] - offset[0]) / dx, (warp.origin[1] - offset[1]) / dy)
        mesh = CageGpuMesh(
            rest=rest(warp.mesh.rest),
            placed=_relative(warp.mesh.placed, dx, dy),
            triangles=warp.mesh.triangles,
        )
        warp = replace(warp, mesh=mesh, origin=origin, bounds=bounds(warp.bounds))
    return replace(frame, source=source, warp=warp, bounds=bounds(frame.bounds))


def frame_signature(frame: Any) -> tuple:
    """Everything a frame's draw depends on besides its inputs, as comparable values."""

    if isinstance(frame, ProjectiveGpuFrame):
        return (frame.bounds, frame.hole, np.asarray(frame.inverse).tobytes())
    warp = frame.warp
    parts: list[Any] = [frame.bounds, type(warp).__name__, warp.bounds]
    for name in ("points", "source", "destination", "affine", "origin", "orientation"):
        value = getattr(warp, name, None)
        parts.append(np.asarray(value).tobytes() if isinstance(value, np.ndarray) else value)
    mesh = getattr(warp, "mesh", None)
    if mesh is not None:
        parts.append(np.asarray(mesh.placed).tobytes())
        parts.append(np.asarray(mesh.rest).tobytes())
    return tuple(parts)


def _relative(points: np.ndarray, dx: float, dy: float) -> np.ndarray:
    result = np.array(points, dtype=np.float64, copy=True)
    result[:, 0] /= dx
    result[:, 1] /= dy
    return result


@dataclass(eq=False)
class ReducedInputs:
    """A session's inputs reduced to one level, with their bind group."""

    level: int
    base_key: int | None
    source_key: int | None
    base: Any
    source: Any
    mask: Any
    bind_group: Any = None

    def destroy(self) -> None:
        for texture in (self.base, self.source, self.mask):
            if texture is not None and hasattr(texture, "destroy"):
                texture.destroy()
        self.base = self.source = self.mask = self.bind_group = None


class InputReducer:
    """Box-reduce textures to a level size on one device."""

    def __init__(self, bundle: Any) -> None:
        self._wgpu = bundle.wgpu
        self._device = bundle.device
        self._layout: Any | None = None
        self._pipeline: Any | None = None

    def reduce(
        self, encoder: Any, texture: Any, size: Size, level_size: Size, *, premultiply: bool
    ) -> Any:
        usage = self._wgpu.TextureUsage
        target = self._device.create_texture(
            size=(level_size[0], level_size[1], 1),
            usage=usage.TEXTURE_BINDING | usage.RENDER_ATTACHMENT,
            format=REDUCED_FORMAT,
        )
        data = struct.pack("8f", *size, *level_size, 1.0 if premultiply else 0.0, 0.0, 0.0, 0.0)
        uniforms = self._device.create_buffer_with_data(
            data=data, usage=self._wgpu.BufferUsage.UNIFORM
        )
        bind_group = self._device.create_bind_group(
            layout=self._bind_group_layout(),
            entries=[
                {"binding": 0, "resource": texture.create_view()},
                {
                    "binding": 1,
                    "resource": {"buffer": uniforms, "offset": 0, "size": _PARAMS_BYTES},
                },
            ],
        )
        render_pass = encoder.begin_render_pass(
            color_attachments=[
                {
                    "view": target.create_view(),
                    "resolve_target": None,
                    "clear_value": (0.0, 0.0, 0.0, 0.0),
                    "load_op": self._wgpu.LoadOp.clear,
                    "store_op": self._wgpu.StoreOp.store,
                }
            ]
        )
        render_pass.set_pipeline(self._render_pipeline())
        render_pass.set_bind_group(0, bind_group, [], 0, 999999)
        render_pass.draw(3, 1, 0, 0)
        render_pass.end()
        return target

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
                            "view_dimension": "2d",
                        },
                    },
                    {
                        "binding": 1,
                        "visibility": stage,
                        "buffer": {"type": self._wgpu.BufferBindingType.uniform},
                    },
                ]
            )
        return self._layout

    def _render_pipeline(self) -> Any:
        if self._pipeline is not None:
            return self._pipeline
        try:
            module = self._device.create_shader_module(code=_REDUCE_WGSL)
            self._pipeline = self._device.create_render_pipeline(
                layout=self._device.create_pipeline_layout(
                    bind_group_layouts=[self._bind_group_layout()]
                ),
                vertex={"module": module, "entry_point": "vs_main", "buffers": []},
                fragment={
                    "module": module,
                    "entry_point": "fs_main",
                    "targets": [
                        {"format": REDUCED_FORMAT, "write_mask": self._wgpu.ColorWrite.ALL}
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
            raise WgpuShaderError(f"failed to create preview reduce pipeline: {exc}") from exc
        return self._pipeline


def premultiplying_target(wgpu: Any) -> dict[str, Any]:
    """Colour target that stores the preview shaders' straight output premultiplied.

    The shaders end in straight alpha for layer textures; the chain is premultiplied.
    Blending with ``src-alpha, zero`` replaces the texel with ``rgb * a, a`` in float.
    """

    return {
        "format": wgpu.TextureFormat.rgba8unorm,
        "write_mask": wgpu.ColorWrite.ALL,
        "blend": {
            "color": {
                "src_factor": wgpu.BlendFactor.src_alpha,
                "dst_factor": wgpu.BlendFactor.zero,
                "operation": wgpu.BlendOperation.add,
            },
            "alpha": {
                "src_factor": wgpu.BlendFactor.one,
                "dst_factor": wgpu.BlendFactor.zero,
                "operation": wgpu.BlendOperation.add,
            },
        },
    }
