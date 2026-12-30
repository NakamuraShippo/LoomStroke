"""WGSL sampling of selected pixels with the rules of ``cv2.remap`` and ``warpPerspective``.

Shaders that include this declare ``src_tex`` (premultiplied BGRA, read as RGBA) and
``mask_tex`` (selection coverage). Bilinear positions are rounded to 1/32 pixel as
OpenCV's ``INTER_TAB_SIZE`` does; taps outside the source read zero.
"""

PREVIEW_SAMPLING_WGSL = """
struct Sample {
    color: vec4<f32>,
    coverage: f32,
};

fn source_inside(p: vec2<i32>, size: vec2<i32>) -> bool {
    return all(p >= vec2<i32>(0)) && all(p < size);
}

fn color_tap(p: vec2<i32>, size: vec2<i32>) -> vec4<f32> {
    if (!source_inside(p, size)) {
        return vec4<f32>(0.0);
    }
    return textureLoad(src_tex, p, 0);
}

fn coverage_tap(p: vec2<i32>, size: vec2<i32>) -> f32 {
    if (!source_inside(p, size)) {
        return 0.0;
    }
    return textureLoad(mask_tex, p, 0).r;
}

// s is a source pixel index position: pixel i has its centre at i.
fn remap_sample(s: vec2<f32>, size_f: vec2<f32>, binary: bool) -> Sample {
    let size = vec2<i32>(size_f);
    let snapped = round(s * 32.0) / 32.0;
    let origin = floor(snapped);
    let f = snapped - origin;
    let p = vec2<i32>(origin);
    let dx = vec2<i32>(1, 0);
    let dy = vec2<i32>(0, 1);
    var result: Sample;
    result.color = mix(
        mix(color_tap(p, size), color_tap(p + dx, size), f.x),
        mix(color_tap(p + dy, size), color_tap(p + dx + dy, size), f.x),
        f.y,
    );
    if (binary) {
        // cv2 rounds the nearest position, then the binary commit keeps coverage
        // above 127. Positions within float32 error of a half pixel can round to
        // the neighbour of the CPU's choice; the commit samples on the CPU.
        let nearest = coverage_tap(vec2<i32>(round(s)), size);
        result.coverage = select(0.0, 1.0, nearest * 255.0 > 127.5);
    } else {
        result.coverage = mix(
            mix(coverage_tap(p, size), coverage_tap(p + dx, size), f.x),
            mix(coverage_tap(p + dy, size), coverage_tap(p + dx + dy, size), f.x),
            f.y,
        );
    }
    return result;
}
"""
