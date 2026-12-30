"""WGSL for drawing a four-corner selection preview from an inverse homography.

Each layer texel maps back to the selected pixels with the same index convention as
``cv2.warpPerspective``: bilinear colour and soft coverage, or nearest coverage with
the binary threshold, composited over the cut layer in premultiplied alpha.
"""

PROJECTIVE_PREVIEW_WGSL = """
struct Params {
    inv_x: vec4<f32>,
    inv_y: vec4<f32>,
    inv_w: vec4<f32>,
    // Source width, source height, binary mask flag, straight-alpha base flag.
    source: vec4<f32>,
    // Texel origin of the source mask cut from the base, cut flag, unused.
    hole: vec4<f32>,
};

@group(0) @binding(0) var<uniform> params: Params;
// Premultiplied BGRA uploads read back as premultiplied RGBA; a resident layer
// texture is straight alpha (params.source.w) and is premultiplied on read.
@group(0) @binding(1) var base_tex: texture_2d<f32>;
@group(0) @binding(2) var src_tex: texture_2d<f32>;
@group(0) @binding(3) var mask_tex: texture_2d<f32>;

@vertex
fn vs_main(@builtin(vertex_index) index: u32) -> @builtin(position) vec4<f32> {
    let uv = vec2<f32>(f32((index << 1u) & 2u), f32(index & 2u));
    return vec4<f32>(uv.x * 2.0 - 1.0, 1.0 - uv.y * 2.0, 0.0, 1.0);
}

fn inside(p: vec2<i32>, size: vec2<i32>) -> bool {
    return all(p >= vec2<i32>(0)) && all(p < size);
}

// cv2.BORDER_CONSTANT: taps outside the source contribute zero.
fn src_tap(p: vec2<i32>, size: vec2<i32>) -> vec4<f32> {
    if (!inside(p, size)) {
        return vec4<f32>(0.0);
    }
    return textureLoad(src_tex, p, 0);
}

fn mask_tap(p: vec2<i32>, size: vec2<i32>) -> f32 {
    if (!inside(p, size)) {
        return 0.0;
    }
    return textureLoad(mask_tex, p, 0).r;
}

@fragment
fn fs_main(@builtin(position) position: vec4<f32>) -> @location(0) vec4<f32> {
    let texel = floor(position.xy);
    var base = textureLoad(base_tex, vec2<i32>(texel), 0);
    if (params.source.w > 0.5) {
        base = vec4<f32>(base.rgb * base.a, base.a);
    }
    if (params.hole.z > 0.5) {
        // The uncut layer loses the selection's coverage, as the CPU cut clears it.
        let held = vec2<i32>(texel - params.hole.xy);
        base = base * (1.0 - mask_tap(held, vec2<i32>(params.source.xy)));
    }
    let t = vec3<f32>(texel, 1.0);
    let w = dot(params.inv_w.xyz, t);
    var warped = vec4<f32>(0.0);
    let size_f = params.source.xy;
    if (abs(w) > 1e-12) {
        let s = vec2<f32>(dot(params.inv_x.xyz, t), dot(params.inv_y.xyz, t)) / w;
        if (all(s > vec2<f32>(-1.0)) && all(s < size_f)) {
            let size = vec2<i32>(size_f);
            // cv2 rounds bilinear source positions to 1/32 pixel (INTER_TAB_SIZE).
            let snapped = round(s * 32.0) / 32.0;
            let origin = floor(snapped);
            let f = snapped - origin;
            let p = vec2<i32>(origin);
            let dx = vec2<i32>(1, 0);
            let dy = vec2<i32>(0, 1);
            let color = mix(
                mix(src_tap(p, size), src_tap(p + dx, size), f.x),
                mix(src_tap(p + dy, size), src_tap(p + dx + dy, size), f.x),
                f.y,
            );
            var coverage = 0.0;
            if (params.source.z > 0.5) {
                // Nearest uint8 sample as cv2 rounds it, then the binary commit's
                // threshold keeps coverage above 127.
                // Positions within float32 error of a half pixel can round to the
                // neighbour of cv2's float64 choice; the commit samples on the CPU.
                let nearest = mask_tap(vec2<i32>(round(s)), size);
                coverage = select(0.0, 1.0, nearest * 255.0 > 127.5);
            } else {
                coverage = mix(
                    mix(mask_tap(p, size), mask_tap(p + dx, size), f.x),
                    mix(mask_tap(p + dy, size), mask_tap(p + dx + dy, size), f.x),
                    f.y,
                );
            }
            warped = color * coverage;
        }
    }
    let result = warped + base * (1.0 - warped.a);
    if (result.a <= 0.0) {
        return vec4<f32>(0.0);
    }
    return vec4<f32>(clamp(result.rgb / result.a, vec3<f32>(0.0), vec3<f32>(1.0)), result.a);
}
"""
