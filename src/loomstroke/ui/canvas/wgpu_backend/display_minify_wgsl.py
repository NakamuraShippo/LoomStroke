"""WGSL for reading a layer through its display mip chain (zoomed-out view).

Spliced into the blend compositor shader, which declares ``params``,
``src_dims``/``src_texel`` (the straight-alpha layer, source level 0, dense or
sparse), ``mip_tex`` (the premultiplied chain, source levels 1 and up; see
``display_mip_chain``) and ``mip_sampler`` (bilinear, explicit level, clamp to
edge).

Each sample is a cubic B-spline. On the chain it takes four bilinear fetches
(Sigg & Hadwiger, GPU Gems 2 ch. 20). Level 0 is straight alpha, so hardware
bilinear would mix colors with transparent black; it is read with sixteen
loads that are premultiplied first. Neighbouring levels are blended linearly
in the level of detail.

The footprint of a screen pixel is an ellipse in texel space, given by the
Jacobian of the target-to-texel map. The map is affine, so the Jacobian comes
from the uniforms instead of ``dpdx``/``dpdy``: screen derivatives are finite
differences over 2x2 quads and round differently when the view moves by an
odd number of pixels, which would change pixels that did not move. It is covered
with up to eight taps along its major axis, each at the level of detail of
the axis length divided by the tap count, so a page squeezed by a layer
transform stays sharp across the squeeze and smooth along it (the multi-tap
approximation of EWA filtering).
"""

from __future__ import annotations

DISPLAY_MINIFY_MAX_TAPS = 8

DISPLAY_MINIFY_WGSL = """
fn minify_bspline(t: f32) -> vec4<f32> {
    let t2 = t * t;
    let t3 = t2 * t;
    let s = 1.0 - t;
    return vec4<f32>(
        s * s * s,
        3.0 * t3 - 6.0 * t2 + 4.0,
        -3.0 * t3 + 3.0 * t2 + 3.0 * t + 1.0,
        t3,
    ) / 6.0;
}

fn minify_level0(texel: vec2<f32>) -> vec4<f32> {
    let last = src_dims() - 1;
    let p = texel - 0.5;
    let base = floor(p);
    let f = p - base;
    let wx = minify_bspline(f.x);
    let wy = minify_bspline(f.y);
    let origin = vec2<i32>(base) - 1;
    var total = vec4<f32>(0.0);
    for (var j = 0; j < 4; j = j + 1) {
        var row = vec4<f32>(0.0);
        for (var i = 0; i < 4; i = i + 1) {
            let at = clamp(origin + vec2<i32>(i, j), vec2<i32>(0), last);
            let c = src_texel(at);
            row = row + vec4<f32>(c.rgb * c.a, c.a) * wx[i];
        }
        total = total + row * wy[j];
    }
    return total;
}

fn minify_chain(uv: vec2<f32>, level: i32) -> vec4<f32> {
    let dims = vec2<f32>(textureDimensions(mip_tex, level));
    let p = uv * dims - 0.5;
    let base = floor(p);
    let f = p - base;
    let wx = minify_bspline(f.x);
    let wy = minify_bspline(f.y);
    let g0 = vec2<f32>(wx.x + wx.y, wy.x + wy.y);
    let g1 = vec2<f32>(wx.z + wx.w, wy.z + wy.w);
    let h0 = (base - 0.5 + vec2<f32>(wx.y, wy.y) / g0) / dims;
    let h1 = (base + 1.5 + vec2<f32>(wx.w, wy.w) / g1) / dims;
    let lod = f32(level);
    let a = textureSampleLevel(mip_tex, mip_sampler, vec2<f32>(h0.x, h0.y), lod);
    let b = textureSampleLevel(mip_tex, mip_sampler, vec2<f32>(h1.x, h0.y), lod);
    let c = textureSampleLevel(mip_tex, mip_sampler, vec2<f32>(h0.x, h1.y), lod);
    let d = textureSampleLevel(mip_tex, mip_sampler, vec2<f32>(h1.x, h1.y), lod);
    return (a * g0.x + b * g1.x) * g0.y + (c * g0.x + d * g1.x) * g1.y;
}

fn minify_level(texel: vec2<f32>, level: i32) -> vec4<f32> {
    if (level <= 0) {
        return minify_level0(texel);
    }
    let dims = vec2<f32>(src_dims());
    return minify_chain(texel / dims, level - 1);
}

fn minify_lod(texel: vec2<f32>, lod: f32, levels: i32) -> vec4<f32> {
    let top = f32(levels - 1);
    let l = clamp(lod, 0.0, top);
    let lower = floor(l);
    let blend = l - lower;
    let near = minify_level(texel, i32(lower));
    if (blend < 0.001 || lower >= top) {
        return near;
    }
    return mix(near, minify_level(texel, i32(lower) + 1), blend);
}

// Columns: texels per target pixel along target x and y. Mirrors the
// placement math in fs_main (view inverse, then layer inverse or UV scale).
fn minify_jacobian(source_dims: vec2<f32>) -> mat2x2<f32> {
    var m = mat2x2<f32>(vec2<f32>(1.0, 0.0), vec2<f32>(0.0, 1.0));
    if (params.view_enabled > 0.5 && params.src_in_target_space < 0.5) {
        m = mat2x2<f32>(
            vec2<f32>(params.view_inv_x.x, params.view_inv_y.x),
            vec2<f32>(params.view_inv_x.y, params.view_inv_y.y),
        );
    }
    var scale = params.uv_size * source_dims / max(params.dest_size, vec2<f32>(0.0001));
    if (params.transform_enabled > 0.5) {
        let layer = mat2x2<f32>(
            vec2<f32>(params.inv_affine_x.x, params.inv_affine_y.x),
            vec2<f32>(params.inv_affine_x.y, params.inv_affine_y.y),
        );
        m = layer * m;
        scale = source_dims / max(params.src_size, vec2<f32>(0.0001));
    }
    return mat2x2<f32>(m[0] * scale, m[1] * scale);
}

// Returns straight alpha, like the plain layer sample it replaces.
fn sample_minified(texel: vec2<f32>, dx: vec2<f32>, dy: vec2<f32>, levels: i32) -> vec4<f32> {
    // Singular values of the screen-to-texel Jacobian [dx dy] are the
    // footprint ellipse's semi-axes; the major axis follows the largest
    // eigenvector of J J^T.
    let a = dot(dx, dx);
    let b = dot(dx, dy);
    let c = dot(dy, dy);
    let half_trace = 0.5 * (a + c);
    let root = sqrt(max(half_trace * half_trace - (a * c - b * b), 0.0));
    let major = sqrt(half_trace + root);
    let minor = sqrt(max(half_trace - root, 1e-8));
    let mxx = dx.x * dx.x + dy.x * dy.x;
    let mxy = dx.x * dx.y + dy.x * dy.y;
    let myy = dx.y * dx.y + dy.y * dy.y;
    let lambda = half_trace + root;
    var axis = vec2<f32>(mxy, lambda - mxx);
    if (abs(lambda - mxx) < abs(lambda - myy)) {
        axis = vec2<f32>(lambda - myy, mxy);
    }
    let axis_length = length(axis);
    var dir = vec2<f32>(1.0, 0.0);
    if (axis_length > 1e-6) {
        dir = axis / axis_length;
    }
    let taps = i32(clamp(ceil(major / max(minor, 1e-4) - 0.01), 1.0, MAX_TAPS));
    let lod = log2(max(major / f32(taps), 1.0));
    var total = vec4<f32>(0.0);
    for (var i = 0; i < taps; i = i + 1) {
        let offset = (f32(i) + 0.5) / f32(taps) - 0.5;
        total = total + minify_lod(texel + dir * (major * offset), lod, levels);
    }
    let premultiplied = total / f32(taps);
    if (premultiplied.a <= 0.0) {
        return vec4<f32>(0.0);
    }
    return vec4<f32>(premultiplied.rgb / premultiplied.a, premultiplied.a);
}
""".replace("MAX_TAPS", f"{DISPLAY_MINIFY_MAX_TAPS:.1f}")
