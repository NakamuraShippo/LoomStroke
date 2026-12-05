"""Document-space controls for selection warps."""

from __future__ import annotations

import math
from dataclasses import replace

from loomstroke.core.geometry import Affine2D
from loomstroke.core.selection_cage import Cage
from loomstroke.core.selection_depth_wrap import DepthWrap
from loomstroke.core.selection_polar import PolarWarp
from loomstroke.core.selection_spine import Spine, straight_spine

WarpShape = Spine | PolarWarp | Cage | DepthWrap
Point = tuple[float, float]
_CONTROLS = ("start", "tangent-start", "tangent-end", "end")
_MAX_CAGE_VERTICES = 32


def unchanged_mapping(shape: Spine, original: Spine) -> bool:
    if not math.isclose(shape.half_width, original.half_width, abs_tol=1e-9, rel_tol=0):
        return False
    if any(math.dist(shape.controls[i], original.controls[i]) > 1e-9 for i in (0, 3)):
        return False
    axis = int(shape.vertical)
    normal = 1 - axis
    if any(abs(p[normal] - original.controls[0][normal]) > 1e-9 for p in shape.controls):
        return False
    # Arc-length parametrization also makes sliding tangent handles along a
    # straight line an identity, as long as the cubic keeps moving forwards.
    a, b, c, d = (p[axis] for p in shape.controls)
    first, middle, last = b - a, c - b, d - c
    if min(first, last) < 0:
        return False
    quadratic = first - 2 * middle + last
    if quadratic > 0:
        t = (first - middle) / quadratic
        if 0 < t < 1:
            return first + 2 * (middle - first) * t + quadratic * t * t >= 0
    return True


def placed_spine(bounds, matrix: Affine2D, vertical: bool | None = None) -> Spine:
    _, _, width, height = bounds
    local = straight_spine((0, 0, width, height), vertical)
    scale = math.hypot(matrix.a, matrix.c) if local.vertical else math.hypot(matrix.b, matrix.d)
    if matrix.a * matrix.d - matrix.b * matrix.c < 0:
        scale = -scale
    return replace(
        local,
        controls=tuple(matrix.apply(*p) for p in local.controls),
        half_width=local.half_width * scale,
    )


def placed_cage(bounds: tuple[int, int, int, int], matrix: Affine2D) -> Cage:
    x, y, width, height = bounds
    local = ((0, 0), (width, 0), (width, height), (0, height))
    source = tuple((x + dx, y + dy) for dx, dy in local)
    destination = tuple(matrix.apply(dx, dy) for dx, dy in local)
    return Cage(source, destination, bounds)


def _midpoint(first: Point, second: Point) -> Point:
    return (first[0] + second[0]) * 0.5, (first[1] + second[1]) * 0.5


def is_cage_vertex(name: str) -> bool:
    return name.startswith("cage-") and not name.startswith("cage-mid-")


def _cage_centroid(points: tuple[Point, ...]) -> Point:
    origin_x, origin_y = points[0]
    local = [(x - origin_x, y - origin_y) for x, y in points]
    twice_area = moment_x = moment_y = 0.0
    for (x0, y0), (x1, y1) in zip(local, local[1:] + local[:1], strict=True):
        cross = x0 * y1 - x1 * y0
        twice_area += cross
        moment_x += (x0 + x1) * cross
        moment_y += (y0 + y1) * cross
    if abs(twice_area) <= 1e-9:
        return sum(x for x, _ in points) / len(points), sum(y for _, y in points) / len(points)
    return origin_x + moment_x / (3 * twice_area), origin_y + moment_y / (3 * twice_area)


def _cage_handles(shape: Cage) -> dict[str, Point]:
    points = shape.destination
    handles = {f"cage-{i}": point for i, point in enumerate(points)}
    if len(points) < _MAX_CAGE_VERTICES:
        handles.update(
            (f"cage-mid-{i}", _midpoint(point, points[(i + 1) % len(points)]))
            for i, point in enumerate(points)
        )
    handles["move-area"] = _cage_centroid(points)
    return handles


def radial_point(shape: PolarWarp, radius: float, degrees: float) -> Point:
    angle = math.radians(degrees)
    return shape.center[0] + radius * math.cos(angle), shape.center[1] + radius * math.sin(angle)


def _depth_wrap_handles(shape: DepthWrap) -> dict[str, Point]:
    tl, tr, br, bl = shape.frame_corners()
    top_mid = _midpoint(tl, tr)
    right_mid = _midpoint(tr, br)
    bottom_mid = _midpoint(br, bl)
    rad = math.radians(shape.rotation_deg)
    # Local upward unit vector is (sin(rad), -cos(rad)).
    _, _, _, height = shape.source_bounds
    offset = max(20.0, min(60.0, height * shape.scale_y * 0.25))
    rotate_pt = (top_mid[0] + math.sin(rad) * offset, top_mid[1] - math.cos(rad) * offset)
    return {
        "corner-tl": tl,
        "corner-tr": tr,
        "corner-br": br,
        "corner-bl": bl,
        "edge-right": right_mid,
        "edge-bottom": bottom_mid,
        "rotate": rotate_pt,
        "move-area": shape.center,
    }


def warp_handles(shape: WarpShape) -> dict[str, Point]:
    if isinstance(shape, DepthWrap):
        return _depth_wrap_handles(shape)
    if isinstance(shape, Cage):
        return _cage_handles(shape)
    if isinstance(shape, Spine):
        handles = dict(zip(_CONTROLS, shape.controls, strict=True))
        a, b, c, d = shape.controls
        handles["move-area"] = (
            (a[0] + 3 * b[0] + 3 * c[0] + d[0]) / 8,
            (a[1] + 3 * b[1] + 3 * c[1] + d[1]) / 8,
        )
        return handles
    start, end = shape.start_degrees, shape.start_degrees + shape.sweep_degrees
    # Distinct radii keep the two angle controls selectable at a full turn.
    return {
        "polar-center": shape.center,
        "polar-inner": radial_point(shape, shape.inner_radius, start + shape.sweep_degrees / 2),
        "polar-outer": radial_point(shape, shape.outer_radius, start + shape.sweep_degrees / 2),
        "polar-start": radial_point(shape, shape.inner_radius, start),
        "polar-end": radial_point(shape, shape.outer_radius, end),
    }


def dragged_shape(shape: WarpShape, handle: str, dx: float, dy: float) -> WarpShape:
    if dx == dy == 0:
        return shape
    if isinstance(shape, DepthWrap):
        return _drag_depth_wrap(shape, handle, dx, dy)
    if isinstance(shape, Cage):
        return _drag_cage(shape, handle, dx, dy)
    if isinstance(shape, Spine):
        indices = {
            "start": (0, 1),
            "end": (2, 3),
            "tangent-start": (1,),
            "tangent-end": (2,),
            "move-area": (0, 1, 2, 3),
        }[handle]
        points = tuple(
            (x + dx, y + dy) if i in indices else (x, y) for i, (x, y) in enumerate(shape.controls)
        )
        return replace(shape, controls=points)
    return _drag_polar(shape, handle, dx, dy)


def _drag_depth_wrap(shape: DepthWrap, handle: str, dx: float, dy: float) -> DepthWrap:
    cx, cy = shape.center
    if handle == "move-area":
        return replace(shape, center=(cx + dx, cy + dy))
    origin = _depth_wrap_handles(shape).get(handle)
    if origin is None:
        return shape
    target_x, target_y = origin[0] + dx, origin[1] + dy
    if handle == "rotate":
        angle0 = math.atan2(origin[1] - cy, origin[0] - cx)
        angle1 = math.atan2(target_y - cy, target_x - cx)
        return replace(shape, rotation_deg=shape.rotation_deg + math.degrees(angle1 - angle0))
    return _scale_depth_wrap(shape, handle, origin, (target_x, target_y))


def _scale_depth_wrap(shape: DepthWrap, handle: str, origin: Point, target: Point) -> DepthWrap:
    cx, cy = shape.center
    vx, vy = target[0] - cx, target[1] - cy
    rad = math.radians(shape.rotation_deg)
    cos_a, sin_a = math.cos(rad), math.sin(rad)
    _, _, width, height = shape.source_bounds
    if handle == "edge-right":
        local_x = vx * cos_a + vy * sin_a
        return replace(shape, scale_x=abs(local_x) / max(0.5, width * 0.5))
    if handle == "edge-bottom":
        local_y = -vx * sin_a + vy * cos_a
        return replace(shape, scale_y=abs(local_y) / max(0.5, height * 0.5))
    r0 = math.hypot(origin[0] - cx, origin[1] - cy)
    if r0 <= 1e-6:
        return shape
    factor = math.hypot(vx, vy) / r0
    return replace(shape, scale_x=shape.scale_x * factor, scale_y=shape.scale_y * factor)


def _drag_cage(shape: Cage, handle: str, dx: float, dy: float) -> Cage:
    source, destination = shape.source, shape.destination
    if handle == "move-area":
        return replace(shape, destination=tuple((x + dx, y + dy) for x, y in destination))
    i = int(handle.rsplit("-", 1)[1])
    if handle.startswith("cage-mid-"):
        if len(source) >= _MAX_CAGE_VERTICES:
            return shape
        following = (i + 1) % len(destination)
        source_midpoint = _midpoint(source[i], source[following])
        mx, my = _midpoint(destination[i], destination[following])
        return replace(
            shape,
            source=(*source[: i + 1], source_midpoint, *source[i + 1 :]),
            destination=(*destination[: i + 1], (mx + dx, my + dy), *destination[i + 1 :]),
        )
    x, y = destination[i]
    return replace(shape, destination=(*destination[:i], (x + dx, y + dy), *destination[i + 1 :]))


def _drag_polar(shape: PolarWarp, handle: str, dx: float, dy: float) -> PolarWarp:
    cx, cy = shape.center
    if handle == "polar-center":
        return replace(shape, center=(cx + dx, cy + dy))
    x, y = warp_handles(shape)[handle]
    x, y = x + dx - cx, y + dy - cy
    radius = math.hypot(x, y)
    if handle == "polar-outer":
        return replace(shape, outer_radius=max(shape.inner_radius + 0.01, radius))
    if handle == "polar-inner":
        return replace(shape, inner_radius=max(0.01, min(shape.outer_radius - 0.01, radius)))
    angle = math.degrees(math.atan2(y, x))
    if handle == "polar-start":
        return replace(shape, start_degrees=angle)
    sweep = (angle - shape.start_degrees) % 360.0
    return replace(shape, sweep_degrees=360.0 if sweep < 0.5 or sweep > 359.5 else sweep)
