"""Packed row coverage for PSD-derived outside strokes on the GPU."""

from functools import lru_cache

from loomstroke.core.appearance.psd_stroke_coverage import (
    PSD_STROKE_MAX_RADIUS,
    psd_stroke_alpha_rows,
    psd_stroke_rows,
)

from .relief_style_uniforms import EMPTY_RELIEF


@lru_cache(maxsize=128)
def psd_stroke_uniforms(radius: int, *, underlay: bool = False) -> tuple[float, ...] | None:
    if not 1 <= radius <= PSD_STROKE_MAX_RADIUS:
        return None
    if underlay:
        return _underlay_uniforms(radius)
    packed: list[float] = []
    # Two exactly representable 24-bit words per row. The opaque extent is
    # biased by one so an empty row and the absent fringe are all zeros.
    for solid, fringe in psd_stroke_rows(radius):
        row = bytes((solid + 1, *fringe)).ljust(6, b"\x00")
        packed.extend(
            (float(int.from_bytes(row[:3], "little")), float(int.from_bytes(row[3:], "little")))
        )
    # Op 2 reuses the style-specific uniform slots. Relief uses them on op 11.
    packed.extend(EMPTY_RELIEF[len(packed) :])
    return tuple(packed)


def _underlay_uniforms(radius: int) -> tuple[float, ...]:
    packed = list(EMPTY_RELIEF)
    biases = []
    # Profile points 0-16 index the rows. The rest of the unused profile
    # and lighting slots hold two exactly representable 9-bit biases each.
    for row, (solid, fringe) in enumerate(psd_stroke_alpha_rows(radius)):
        header = (len(biases) << 11) | (len(fringe) << 7) | (solid + 1)
        packed[4 + row] = float(header)
        biases.extend(value + 255 for value in fringe)
    slots = (*range(72, 132), *range(136, 200))
    for index, start in enumerate(range(0, len(biases), 2)):
        high = biases[start + 1] if start + 1 < len(biases) else 0
        packed[slots[index]] = float(biases[start] | (high << 9))
    return tuple(packed)


PSD_STROKE_WGSL = """
fn psd_stroke_row(dy: i32) -> vec2u {
    let row = u32(abs(dy));
    if row < 2u {
        return vec2u(select(params.profile_info.xy, params.profile_info.zw, row == 1u));
    }
    let value = params.profile_points[(row - 2u) / 2u];
    return vec2u(select(value.xy, value.zw, (row % 2u) == 1u));
}
fn psd_solid_extent(row: vec2u) -> i32 { return i32(row.x & 255u) - 1; }
fn psd_stroke_fringe(p: vec2i, dy: i32, row: vec2u, solid: f32) -> f32 {
    let start = psd_solid_extent(row) + 1;
    var coverage = solid;
    for (var i = 0u; i < 5u; i++) {
        let word = select(row.y, row.x, i < 2u);
        let shift = 8u * ((i + 1u) % 3u);
        let weight = f32((word >> shift) & 255u) / 255.;
        if weight <= coverage { break; }
        let dx = start + i32(i);
        let left = psd_stroke_alpha(p + vec2i(-dx, dy));
        let right = psd_stroke_alpha(p + vec2i(dx, dy));
        coverage = max(coverage, max(left, right) * weight);
    }
    return coverage;
}

fn psd_underlay_row(dy: i32) -> u32 {
    let row = u32(abs(dy));
    return u32(params.profile_points[row / 4u][row % 4u]);
}

fn psd_underlay_bias(index: u32) -> f32 {
    let word = index / 2u;
    let component = word % 4u;
    var packed: u32;
    if word < 60u {
        packed = u32(params.profile_points[17u + word / 4u][component]);
    } else if word < 92u {
        packed = u32(params.light_directions[(word - 60u) / 4u][component]);
    } else {
        packed = u32(params.light_colors[(word - 92u) / 4u][component]);
    }
    let code = (packed >> (9u * (index % 2u))) & 511u;
    return f32(i32(code) - 255) / 255.;
}

fn psd_underlay_fringe(p: vec2i, dy: i32, header: u32, solid: f32) -> f32 {
    let start = i32(header & 127u);
    let count = (header >> 7u) & 15u;
    let first_bias = header >> 11u;
    var coverage = solid;
    for (var i = 0u; i < count; i++) {
        let bias = psd_underlay_bias(first_bias + i);
        if 1. + bias <= coverage { break; }
        let dx = start + i32(i);
        let left = psd_stroke_alpha(p + vec2i(-dx, dy));
        let right = psd_stroke_alpha(p + vec2i(dx, dy));
        let alpha = max(left, right);
        if alpha > 0. { coverage = max(coverage, min(1., alpha + bias)); }
    }
    return coverage;
}

fn psd_stroke_horizontal(p: vec2i, dx: i32, width: i32) -> f32 {
    if dx < 0 { return 0.; }
    let x0 = max(p.x - dx, 0);
    let x1 = min(p.x + dx, width - 1);
    let level = i32(floor(log2(f32(x1 - x0 + 1))));
    let window = 1 << u32(level);
    let left = psd_stroke_range(level, vec2i(x0, p.y));
    let right = psd_stroke_range(level, vec2i(x1 - window + 1, p.y));
    return max(left, right);
}

fn psd_stroke_dilate(p: vec2i, radius: i32, width: i32, underlay: bool) -> f32 {
    var coverage = 0.;
    for (var dy = -radius - 1; dy <= radius + 1; dy++) {
        let q = p + vec2i(0, dy);
        if underlay {
            let row = psd_underlay_row(dy);
            let dx = i32(row & 127u) - 1;
            if psd_stroke_horizontal(q, dx, width) > 0. { return 1.; }
            coverage = psd_underlay_fringe(p, dy, row, coverage);
        } else {
            let row = psd_stroke_row(dy);
            let dx = psd_solid_extent(row);
            coverage = max(coverage, psd_stroke_horizontal(q, dx, width));
            if coverage >= 1. { return 1.; }
            coverage = psd_stroke_fringe(p, dy, row, coverage);
        }
    }
    return coverage;
}
"""
