"""WGSL for drawing a cage selection preview from its destination cage.

Each texel inside the sampled bounds evaluates the mapping of
``selection_cage_maps._cage_maps`` in float32: the exact affine map when the cage is
affine, otherwise the destination cage's mean value coordinates inside it and the
nearest edge's extension outside it. It then samples like
``selection_inverse_warp.warp_inverse_payload``: ``cv2.remap`` for a fully selected
source, otherwise bilinear taps weighted by the selection.

A fold-free cage flags ``affine_x.w`` with -1: the full pass then leaves the texels
inside the cage to a second pass, which draws the placed mesh's triangles with their
source positions interpolated, the map that ``selection_cage_raster`` evaluates.
A ribbon or polar warp flags ``affine_x.w`` with -2: only its triangles draw, and
``affine_x.xy`` marks the source axes whose taps wrap around.
"""

from .preview_sampling_wgsl import PREVIEW_SAMPLING_WGSL

CAGE_PREVIEW_WGSL = """
struct Params {
    // Vertex count, orientation, binary mask flag, fully selected source flag.
    header: vec4<f32>,
    // Layer offset minus the cage origin, source width and height.
    frame: vec4<f32>,
    // Texel rectangle the CPU sampler maps: x0, y0, x1, y1.
    bounds: vec4<f32>,
    // Affine rows; affine_x.w flags an affine cage (1), a placed mesh (-1) or a
    // triangle-only warp (-2), affine_y.w is the affine determinant.
    affine_x: vec4<f32>,
    affine_y: vec4<f32>,
    // Destination xy relative to the origin, source xy relative to the selection.
    vertices: array<vec4<f32>, 32>,
};

@group(0) @binding(0) var<uniform> params: Params;
@group(0) @binding(1) var base_tex: texture_2d<f32>;
@group(0) @binding(2) var src_tex: texture_2d<f32>;
@group(0) @binding(3) var mask_tex: texture_2d<f32>;

const EDGE_TOLERANCE_SQUARED: f32 = 1e-18;
const SOURCE_TOLERANCE: f32 = 1e-6;

@vertex
fn vs_full(@builtin(vertex_index) index: u32) -> @builtin(position) vec4<f32> {
    let uv = vec2<f32>(f32((index << 1u) & 2u), f32(index & 2u));
    return vec4<f32>(uv.x * 2.0 - 1.0, 1.0 - uv.y * 2.0, 0.0, 1.0);
}

fn dest(index: u32) -> vec2<f32> {
    return params.vertices[index].xy;
}

fn src(index: u32) -> vec2<f32> {
    return params.vertices[index].zw;
}

struct Polygon {
    enclosed: bool,
    nearest: u32,
    distance: f32,
};

fn polygon_sample(p: vec2<f32>, count: u32) -> Polygon {
    var result = Polygon(false, 0u, 3.0e38);
    for (var i = 0u; i < count; i = i + 1u) {
        let j = (i + 1u) % count;
        let a = dest(i);
        let e = dest(j) - a;
        let q = p - a;
        if (e.y != 0.0 && ((q.y < 0.0) != (q.y < e.y)) && q.x < q.y * (e.x / e.y)) {
            result.enclosed = !result.enclosed;
        }
        let u = clamp((q.x * e.x + q.y * e.y) / (e.x * e.x + e.y * e.y), 0.0, 1.0);
        let d = q - u * e;
        let candidate = d.x * d.x + d.y * d.y;
        if (candidate < result.distance) {
            result.nearest = i;
            result.distance = candidate;
        }
    }
    return result;
}

fn boundary_sample(p: vec2<f32>, edge: u32, on_edge: bool, count: u32) -> vec2<f32> {
    let j = (edge + 1u) % count;
    let a = dest(edge);
    let e = dest(j) - a;
    let origin = src(edge);
    let s = src(j) - origin;
    let q = p - a;
    let length_squared = e.x * e.x + e.y * e.y;
    let parallel = (q.x * e.x + q.y * e.y) / length_squared;
    if (on_edge) {
        return origin + s * clamp(parallel, 0.0, 1.0);
    }
    let normal = params.header.y * (e.x * q.y - e.y * q.x) / length_squared;
    return vec2<f32>(
        origin.x + s.x * parallel - s.y * normal,
        origin.y + s.y * parallel + s.x * normal,
    );
}

fn mean_value_sample(p: vec2<f32>, count: u32) -> vec2<f32> {
    var weight_sum = 0.0;
    var mapped = vec2<f32>(0.0);
    var a = dest(0u) - p;
    var ra = sqrt(a.x * a.x + a.y * a.y);
    var ia = 1.0 / ra;
    for (var i = 0u; i < count; i = i + 1u) {
        let j = (i + 1u) % count;
        let e = dest(j) - dest(i);
        let b = dest(j) - p;
        let rb = sqrt(b.x * b.x + b.y * b.y);
        let ib = 1.0 / rb;
        let cross = a.x * e.y - a.y * e.x;
        let dot_ab = a.x * b.x + a.y * b.y;
        let product = ra * rb;
        var denominator = 0.0;
        if (dot_ab >= 0.0) {
            denominator = product + dot_ab;
        } else {
            // Reconstruct the denominator of an obtuse angle without cancellation.
            denominator = cross * (cross / (product - dot_ab));
        }
        let tangent = cross / denominator;
        let wa = tangent * ia;
        let wb = tangent * ib;
        weight_sum = weight_sum + wa + wb;
        mapped = mapped + wa * src(i) + wb * src(j);
        a = b;
        ra = rb;
        ia = ib;
    }
    return mapped / weight_sum;
}

fn finite(value: vec2<f32>) -> bool {
    return all(value == value) && all(abs(value) < vec2<f32>(3.0e38));
}

fn clamped_color(p: vec2<i32>, size: vec2<i32>) -> vec4<f32> {
    return textureLoad(src_tex, clamp(p, vec2<i32>(0), size - vec2<i32>(1)), 0);
}

// cv2.remap of a fully selected source: replicated colour at soft edges.
fn opaque_sample(s: vec2<f32>, size_f: vec2<f32>, binary: bool) -> vec4<f32> {
    let taps = remap_sample(s, size_f, binary);
    var color = taps.color;
    if (!binary) {
        let size = vec2<i32>(size_f);
        let snapped = round(s * 32.0) / 32.0;
        let origin = floor(snapped);
        let f = snapped - origin;
        let p = vec2<i32>(origin);
        let dx = vec2<i32>(1, 0);
        let dy = vec2<i32>(0, 1);
        color = mix(
            mix(clamped_color(p, size), clamped_color(p + dx, size), f.x),
            mix(clamped_color(p + dy, size), clamped_color(p + dx + dy, size), f.x),
            f.y,
        );
    }
    return color * taps.coverage;
}

fn selected(p: vec2<i32>, size: vec2<i32>, binary: bool) -> f32 {
    let value = coverage_tap(p, size);
    if (binary) {
        return select(0.0, 1.0, value * 255.0 > 127.5);
    }
    return value;
}

// A triangle-only warp wraps the taps of its periodic source axes, as
// selection_inverse_warp._sample does for a polar wrap's seam.
fn periodic_tap(point: vec2<i32>, size: vec2<i32>) -> vec2<i32> {
    if (params.affine_x.w > -1.5) {
        return point;
    }
    let wrapped = ((point % size) + size) % size;
    return select(point, wrapped, params.affine_x.xy > vec2<f32>(0.5));
}

// selection_inverse_warp._sample: taps weighted by the selection, unsnapped.
fn weighted_sample(s: vec2<f32>, size_f: vec2<f32>, binary: bool) -> vec4<f32> {
    let size = vec2<i32>(size_f);
    let origin = floor(s);
    let f = s - origin;
    let p = vec2<i32>(origin);
    var color = vec4<f32>(0.0);
    for (var tap = 0u; tap < 4u; tap = tap + 1u) {
        let offset = vec2<i32>(i32(tap & 1u), i32(tap >> 1u));
        let wx = select(1.0 - f.x, f.x, offset.x == 1);
        let wy = select(1.0 - f.y, f.y, offset.y == 1);
        let point = periodic_tap(p + offset, size);
        color = color + color_tap(point, size) * (wx * wy * selected(point, size, binary));
    }
    if (binary) {
        return color * selected(periodic_tap(vec2<i32>(round(s)), size), size, true);
    }
    return color;
}

fn straight(color: vec4<f32>) -> vec4<f32> {
    if (color.a <= 0.0) {
        return vec4<f32>(0.0);
    }
    return vec4<f32>(clamp(color.rgb / color.a, vec3<f32>(0.0), vec3<f32>(1.0)), color.a);
}

@fragment
fn fs_cage(@builtin(position) position: vec4<f32>) -> @location(0) vec4<f32> {
    let texel = floor(position.xy);
    let base = textureLoad(base_tex, vec2<i32>(texel), 0);
    if (any(texel < params.bounds.xy) || any(texel >= params.bounds.zw)) {
        return straight(base);
    }
    if (params.affine_x.w < -1.5) {
        // A triangle-only warp: its mesh pass draws every texel the warp maps.
        return straight(base);
    }
    let count = u32(params.header.x);
    let p = position.xy + params.frame.xy;
    var m = vec2<f32>(0.0);
    var covered = false;
    if (params.affine_x.w > 0.5) {
        m = vec2<f32>(
            params.affine_x.x * p.x + params.affine_x.y * p.y + params.affine_x.z,
            params.affine_y.x * p.x + params.affine_y.y * p.y + params.affine_y.z,
        );
        let determinant = params.affine_y.w;
        if (determinant <= 0.0 || determinant >= 4.0) {
            let polygon = polygon_sample(p, count);
            covered = polygon.enclosed && polygon.distance > EDGE_TOLERANCE_SQUARED;
        }
    } else {
        let polygon = polygon_sample(p, count);
        let on_edge = polygon.distance <= EDGE_TOLERANCE_SQUARED;
        covered = polygon.enclosed && !on_edge;
        if (covered && params.affine_x.w < -0.5) {
            // The placed mesh of the fold-free map draws these texels next; extend the
            // nearest edge meanwhile, so that a texel its triangles miss is no hole.
            return shade(base, boundary_sample(p, polygon.nearest, false, count), false);
        }
        if (covered) {
            m = mean_value_sample(p, count);
        } else {
            m = boundary_sample(p, polygon.nearest, on_edge, count);
        }
    }
    return shade(base, m, covered);
}

// Sample the selection at source position m over the cut layer's texel.
fn shade(base: vec4<f32>, m: vec2<f32>, covered: bool) -> vec4<f32> {
    let size = params.frame.zw;
    let is_finite = finite(m);
    let outside = covered && (
        !is_finite
        || m.x < -SOURCE_TOLERANCE || m.x > size.x + SOURCE_TOLERANCE
        || m.y < -SOURCE_TOLERANCE || m.y > size.y + SOURCE_TOLERANCE
    );
    let inside = is_finite && !outside
        && -0.5 < m.x && m.x < size.x + 0.5
        && -0.5 < m.y && m.y < size.y + 0.5;
    if (!inside) {
        return straight(base);
    }
    let binary = params.header.z > 0.5;
    var warped = vec4<f32>(0.0);
    if (params.header.w > 0.5) {
        warped = opaque_sample(m - 0.5, size, binary);
    } else {
        warped = weighted_sample(m - 0.5, size, binary);
    }
    return straight(warped + base * (1.0 - warped.a));
}

struct MeshOut {
    @builtin(position) position: vec4<f32>,
    @location(0) source: vec2<f32>,
};

@vertex
fn vs_mesh(@location(0) clip: vec2<f32>, @location(1) source: vec2<f32>) -> MeshOut {
    var out: MeshOut;
    out.position = vec4<f32>(clip, 0.0, 1.0);
    out.source = source;
    return out;
}

@fragment
fn fs_mesh(in: MeshOut) -> @location(0) vec4<f32> {
    let texel = floor(in.position.xy);
    let base = textureLoad(base_tex, vec2<i32>(texel), 0);
    if (any(texel < params.bounds.xy) || any(texel >= params.bounds.zw)) {
        return straight(base);
    }
    // The mesh reads inside the source; float32 interpolation must not fail the
    // outside test at its rim, so only the sampler's support is checked.
    return shade(base, in.source, false);
}
""" + PREVIEW_SAMPLING_WGSL
