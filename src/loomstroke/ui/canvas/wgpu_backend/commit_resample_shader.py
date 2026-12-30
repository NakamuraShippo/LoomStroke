"""WGSL for resampling a committed transform on the GPU.

The steps are those of ``core/transform_resample_reference.py`` in float32: the footprint of
each destination pixel, the tap weights from the shared kernel table, the selection-weighted
sums and the rounding. Positions of an analytic map are float32 here (float64 on the CPU)
and a driver may fuse a multiply and an add, so a channel can differ from the CPU by one.
"""

# Two times the widest spread (radius 3 at the largest scale 16), plus the pixel itself.
MAX_TAPS = 100

COMMIT_RESAMPLE_WGSL = f"""
struct Params {{
    row0: vec4<f32>,   // h0 h1 h2 h3
    row1: vec4<f32>,   // h4 h5 h6 h7
    row2: vec4<f32>,   // h8 radius res max_scale
    row3: vec4<f32>,   // min_coverage
    size: vec4<u32>,   // tile width, tile height, source width, source height
    grid: vec4<u32>,   // tile origin in the map, map width, map height
    flags: vec4<u32>,  // grid mode, binary, periodic x, periodic y
    table: vec4<u32>,  // table length
}};

@group(0) @binding(0) var src_tex: texture_2d<u32>;
@group(0) @binding(1) var mask_tex: texture_2d<u32>;
@group(0) @binding(2) var<storage, read> kernel_table: array<f32>;
@group(0) @binding(3) var map_tex: texture_2d<f32>;
@group(0) @binding(4) var inside_tex: texture_2d<u32>;
@group(0) @binding(5) var<storage, read_write> out_color: array<u32>;
@group(0) @binding(6) var<storage, read_write> out_mask: array<atomic<u32>>;
@group(0) @binding(7) var<uniform> params: Params;

struct Point {{
    u: f32,
    v: f32,
    sx: f32,
    sy: f32,
    valid: bool,
}};

struct Axis {{
    first: i32,
    count: i32,
    total: f32,
}};

fn finite(x: f32) -> bool {{
    return (bitcast<u32>(x) & 0x7f800000u) != 0x7f800000u;
}}

fn clamp_scale(scale: f32) -> f32 {{
    let lower = select(1.0, scale, scale >= 1.0);
    return select(lower, params.row2.w, lower > params.row2.w);
}}

fn homography_point(i: f32, j: f32) -> Point {{
    let h0 = params.row0.x;
    let h1 = params.row0.y;
    let h2 = params.row0.z;
    let h3 = params.row0.w;
    let h4 = params.row1.x;
    let h5 = params.row1.y;
    let h6 = params.row1.z;
    let h7 = params.row1.w;
    let h8 = params.row2.x;
    let den = h6 * i + h7 * j + h8;
    var point: Point;
    point.u = (h0 * i + h1 * j + h2) / den;
    point.v = (h3 * i + h4 * j + h5) / den;
    let du_di = (h0 - point.u * h6) / den;
    let du_dj = (h1 - point.u * h7) / den;
    let dv_di = (h3 - point.v * h6) / den;
    let dv_dj = (h4 - point.v * h7) / den;
    point.sx = clamp_scale(sqrt(du_di * du_di + du_dj * du_dj));
    point.sy = clamp_scale(sqrt(dv_di * dv_di + dv_dj * dv_dj));
    point.valid = den != 0.0;
    return point;
}}

fn mapped(at: vec2<i32>) -> bool {{
    let size = vec2<i32>(i32(params.grid.z), i32(params.grid.w));
    if (any(at < vec2<i32>(0)) || any(at >= size)) {{
        return false;
    }}
    return textureLoad(inside_tex, at, 0).r != 0u;
}}

// Forward difference where the next pixel is mapped, else backward, else the default.
fn difference(at: vec2<i32>, step: vec2<i32>, fallback: vec2<f32>) -> vec2<f32> {{
    let here = textureLoad(map_tex, at, 0).xy;
    if (mapped(at + step)) {{
        return textureLoad(map_tex, at + step, 0).xy - here;
    }}
    if (mapped(at - step)) {{
        return here - textureLoad(map_tex, at - step, 0).xy;
    }}
    return fallback;
}}

fn grid_point(i: i32, j: i32) -> Point {{
    let at = vec2<i32>(i32(params.grid.x) + i, i32(params.grid.y) + j);
    var point: Point;
    point.valid = false;
    if (!mapped(at)) {{
        return point;
    }}
    let position = textureLoad(map_tex, at, 0).xy;
    if (!finite(position.x) || !finite(position.y)) {{
        return point;
    }}
    let along_x = difference(at, vec2<i32>(1, 0), vec2<f32>(1.0, 0.0));
    let along_y = difference(at, vec2<i32>(0, 1), vec2<f32>(0.0, 1.0));
    point.u = position.x;
    point.v = position.y;
    point.sx = clamp_scale(sqrt(along_x.x * along_x.x + along_y.x * along_y.x));
    point.sy = clamp_scale(sqrt(along_x.y * along_x.y + along_y.y * along_y.y));
    point.valid = true;
    return point;
}}

fn axis(position: f32, scale: f32, weights: ptr<function, array<f32, {MAX_TAPS}>>) -> Axis {{
    let spread = params.row2.y * scale;
    let first = ceil(position - spread);
    let last = floor(position + spread);
    var result: Axis;
    result.first = i32(first);
    result.count = min(i32(last - first) + 1, {MAX_TAPS});
    // Table entries per source pixel of distance.
    let reach = params.row2.z / scale;
    var total = 0.0;
    for (var k = 0; k < result.count; k++) {{
        let distance = abs(first + f32(k) - position);
        let index = u32(distance * reach + 0.5);
        var weight = 0.0;
        if (index < params.table.x) {{
            weight = kernel_table[index];
        }}
        (*weights)[k] = weight;
        total = total + weight;
    }}
    result.total = total;
    return result;
}}

fn wrap(tap: i32, size: i32, periodic: bool) -> i32 {{
    if (periodic) {{
        // Remainders of positive operands only: backends differ for negative ones.
        if (tap < 0) {{
            return (size - (-tap) % size) % size;
        }}
        return tap % size;
    }}
    if (tap < 0 || tap >= size) {{
        return -1;
    }}
    return tap;
}}

fn sample(point: Point) -> vec2<u32> {{
    var wx: array<f32, {MAX_TAPS}>;
    var wy: array<f32, {MAX_TAPS}>;
    let ax = axis(point.u, point.sx, &wx);
    let ay = axis(point.v, point.sy, &wy);
    let width = i32(params.size.z);
    let height = i32(params.size.w);
    let binary = params.flags.y != 0u;
    var color = vec4<f32>(0.0);
    var selected = 0.0;
    for (var row = 0; row < ay.count; row++) {{
        let y = wrap(ay.first + row, height, params.flags.w != 0u);
        if (y < 0) {{
            continue;
        }}
        var row_color = vec4<f32>(0.0);
        var row_selected = 0.0;
        for (var column = 0; column < ax.count; column++) {{
            let x = wrap(ax.first + column, width, params.flags.z != 0u);
            if (x < 0) {{
                continue;
            }}
            let raw = textureLoad(mask_tex, vec2<i32>(x, y), 0).r;
            var share = f32(raw) / 255.0;
            if (binary) {{
                share = select(0.0, 1.0, raw > 127u);
            }}
            let pixel = vec4<f32>(textureLoad(src_tex, vec2<i32>(x, y), 0));
            row_color = row_color + wx[column] * (pixel * share);
            row_selected = row_selected + wx[column] * share;
        }}
        color = color + wy[row] * row_color;
        selected = selected + wy[row] * row_selected;
    }}
    let norm = ax.total * ay.total;
    let coverage = selected / norm;
    var keep = false;
    var level = 255.0;
    if (binary) {{
        keep = norm > 0.0 && coverage >= 0.5;
    }} else {{
        level = floor(coverage * 255.0 + 0.5);
        level = select(0.0, level, level >= 0.0);
        level = select(255.0, level, level <= 255.0);
        keep = norm > 0.0 && coverage > params.row3.x && level > 0.0;
    }}
    if (!keep) {{
        return vec2<u32>(0u, 0u);
    }}
    let resolved = floor(color / selected + vec4<f32>(0.5));
    var alpha = select(0.0, resolved.w, resolved.w >= 0.0);
    alpha = select(255.0, alpha, alpha <= 255.0);
    var rgb = select(vec3<f32>(0.0), resolved.xyz, resolved.xyz >= vec3<f32>(0.0));
    rgb = select(vec3<f32>(alpha), rgb, rgb <= vec3<f32>(alpha));
    let bytes = vec4<u32>(vec4<f32>(rgb, alpha));
    let packed = bytes.x | (bytes.y << 8u) | (bytes.z << 16u) | (bytes.w << 24u);
    return vec2<u32>(packed, u32(level));
}}

@compute @workgroup_size(8, 8)
fn cs_main(@builtin(global_invocation_id) id: vec3<u32>) {{
    if (id.x >= params.size.x || id.y >= params.size.y) {{
        return;
    }}
    var point: Point;
    if (params.flags.x == 0u) {{
        point = homography_point(f32(id.x), f32(id.y));
    }} else {{
        point = grid_point(i32(id.x), i32(id.y));
    }}
    let index = id.y * params.size.x + id.x;
    let limit = 1073741824.0;
    if (!point.valid || !finite(point.u) || !finite(point.v)
        || abs(point.u) >= limit || abs(point.v) >= limit) {{
        out_color[index] = 0u;
        return;
    }}
    let result = sample(point);
    out_color[index] = result.x;
    if (result.y != 0u) {{
        atomicOr(&out_mask[index >> 2u], result.y << ((index & 3u) * 8u));
    }}
}}
"""
