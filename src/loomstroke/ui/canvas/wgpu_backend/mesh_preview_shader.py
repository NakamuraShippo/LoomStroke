"""WGSL for drawing a mesh selection preview cell by cell into its layer texture.

The first draw copies the cut layer into the redrawn rectangle. Each mesh cell is
then drawn as its bounding rectangle, in the CPU sampler's row-major order: a texel
inverts the cell's bilinear map with the float32 equations of
``selection_mesh_maps._cell_maps`` and is kept only where the cell covers it with
selected pixels, so a later cell replaces an earlier one exactly as the CPU writes.
"""

from .preview_sampling_wgsl import PREVIEW_SAMPLING_WGSL

MESH_PREVIEW_WGSL = """
struct Params {
    // Layer texture width and height, divisions, binary mask flag.
    header: vec4<f32>,
    // Layer offset (canvas = texel + offset), source width and height.
    frame: vec4<f32>,
    // Source cell edges, as the CPU computes them.
    grid_x: array<vec4<f32>, 3>,
    grid_y: array<vec4<f32>, 3>,
    // Control points in canvas coordinates, two per vector.
    points: array<vec4<f32>, 61>,
};

@group(0) @binding(0) var<uniform> params: Params;
@group(0) @binding(1) var base_tex: texture_2d<f32>;
@group(0) @binding(2) var src_tex: texture_2d<f32>;
@group(0) @binding(3) var mask_tex: texture_2d<f32>;

fn control(index: u32) -> vec2<f32> {
    let pair = params.points[index / 2u];
    return select(pair.xy, pair.zw, (index & 1u) == 1u);
}

fn edge_x(index: u32) -> f32 {
    return params.grid_x[index / 4u][index % 4u];
}

fn edge_y(index: u32) -> f32 {
    return params.grid_y[index / 4u][index % 4u];
}

struct Cell {
    a: vec2<f32>,
    b: vec2<f32>,
    c: vec2<f32>,
    d: vec2<f32>,
};

fn cell_corners(cell: u32) -> Cell {
    let divisions = u32(params.header.z);
    let side = divisions + 1u;
    let row = cell / divisions;
    let col = cell % divisions;
    let first = row * side + col;
    // Corner order of selection_mesh._cell: top-left, top-right, bottom-right, bottom-left.
    return Cell(
        control(first),
        control(first + 1u),
        control(first + side + 1u),
        control(first + side),
    );
}

@vertex
fn vs_full(@builtin(vertex_index) index: u32) -> @builtin(position) vec4<f32> {
    let uv = vec2<f32>(f32((index << 1u) & 2u), f32(index & 2u));
    return vec4<f32>(uv.x * 2.0 - 1.0, 1.0 - uv.y * 2.0, 0.0, 1.0);
}

fn straight(color: vec4<f32>) -> vec4<f32> {
    if (color.a <= 0.0) {
        return vec4<f32>(0.0);
    }
    return vec4<f32>(clamp(color.rgb / color.a, vec3<f32>(0.0), vec3<f32>(1.0)), color.a);
}

@fragment
fn fs_base(@builtin(position) position: vec4<f32>) -> @location(0) vec4<f32> {
    return straight(textureLoad(base_tex, vec2<i32>(floor(position.xy)), 0));
}

struct CellOut {
    @builtin(position) position: vec4<f32>,
    @location(0) @interpolate(flat) cell: u32,
};

@vertex
fn vs_cell(
    @builtin(vertex_index) index: u32,
    @builtin(instance_index) cell: u32,
) -> CellOut {
    let q = cell_corners(cell);
    // The CPU visits the pixels of floor(min) .. ceil(max) of each cell.
    let low = floor(min(min(q.a, q.b), min(q.c, q.d))) - params.frame.xy;
    let high = ceil(max(max(q.a, q.b), max(q.c, q.d))) - params.frame.xy;
    var corner = array<vec2<f32>, 6>(
        vec2<f32>(0.0, 0.0), vec2<f32>(1.0, 0.0), vec2<f32>(0.0, 1.0),
        vec2<f32>(0.0, 1.0), vec2<f32>(1.0, 0.0), vec2<f32>(1.0, 1.0),
    );
    let texel = mix(low, high, corner[index]);
    let size = params.header.xy;
    var out: CellOut;
    out.position = vec4<f32>(texel.x / size.x * 2.0 - 1.0, 1.0 - texel.y / size.y * 2.0, 0.0, 1.0);
    out.cell = cell;
    return out;
}

@fragment
fn fs_cell(in: CellOut) -> @location(0) vec4<f32> {
    let q = cell_corners(in.cell);
    let divisions = u32(params.header.z);
    let row = in.cell / divisions;
    let col = in.cell % divisions;
    let texel = floor(in.position.xy);
    // Canvas pixel centres, as the CPU's float32 arange(...) + 0.5.
    let x = (texel.x + params.frame.x) + 0.5;
    let y = (texel.y + params.frame.y) + 0.5;
    let a = q.a;
    let b = q.b - a;
    let c = q.d - a;
    let d = ((a - q.b) + q.c) - q.d;
    let determinant = b.x * c.y - b.y * c.x;
    let quadratic = b.y * d.x - b.x * d.y;
    let qx = x - a.x;
    let qy = y - a.y;
    let constant = qx * c.y - qy * c.x;
    let numerator = b.x * qy - b.y * qx;
    var u = -1.0;
    var v = -1.0;
    var real = true;
    if (d.x == 0.0 && d.y == 0.0) {
        u = constant / determinant;
        v = numerator / determinant;
    } else {
        let linear = qx * d.y - qy * d.x - determinant;
        if (abs(quadratic) < 1e-8) {
            if (abs(linear) > 1e-8) {
                u = -constant / linear;
            }
        } else {
            let discriminant = linear * linear - (4.0 * quadratic) * constant;
            real = discriminant >= 0.0;
            let magnitude = sqrt(max(discriminant, 0.0));
            let root = select(magnitude, -magnitude, -determinant < 0.0);
            let denominator = -linear - root;
            if (linear * determinant > 0.0) {
                u = (-linear + root) / (2.0 * quadratic);
            } else if (abs(denominator) > 1e-8) {
                u = 2.0 * constant / denominator;
            }
        }
        let below = determinant - quadratic * u;
        if (abs(below) > 1e-8) {
            v = numerator / below;
        }
    }
    let inside = real && u >= -1e-5 && u <= 1.00001 && v >= -1e-5 && v <= 1.00001;
    if (!inside) {
        discard;
    }
    let sx = edge_x(col);
    let sy = edge_y(row);
    let sw = edge_x(col + 1u) - sx;
    let sh = edge_y(row + 1u) - sy;
    let s = vec2<f32>(sx + u * sw - 0.5, sy + v * sh - 0.5);
    let taps = remap_sample(s, params.frame.zw, params.header.w > 0.5);
    if (taps.coverage * 255.0 < 0.5) {
        // cv2.copyTo keeps an earlier cell where this one has no coverage.
        discard;
    }
    let base = textureLoad(base_tex, vec2<i32>(texel), 0);
    let warped = taps.color * taps.coverage;
    return straight(warped + base * (1.0 - warped.a));
}
""" + PREVIEW_SAMPLING_WGSL
