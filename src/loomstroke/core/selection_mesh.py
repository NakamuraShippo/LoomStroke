"""Continuous cell sampling for a raster selection mesh."""

from __future__ import annotations

import math
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, wait

import cv2
import numpy as np
from numpy.typing import NDArray

from .selection_clipboard import SelectionPayload
from .selection_mesh_maps import MeshMapKernel, prepare_map_kernel, ready_map_kernel
from .selection_projective import Quad, read_selection_pixels, valid_quad
from .selection_resample import (
    high_quality,
    homography_from_forward,
    resample_bands,
    resample_homography,
)
from .transform_resample_kernel import ResampleKernel

Mesh = tuple[tuple[float, float], ...]

# The pool starts threads only for large cells and shares the limit across canvases.
_ROW_WORKERS = 4
_PARALLEL_CELL_PIXELS = 512 * 512
_ROW_POOL = ThreadPoolExecutor(max_workers=_ROW_WORKERS, thread_name_prefix="mesh-rows")


def regular_mesh(bounds: tuple[int, int, int, int], divisions: int = 2) -> Mesh:
    if not 1 <= divisions <= 10:
        raise ValueError("Mesh divisions must be between 1 and 10")
    x, y, width, height = bounds
    return tuple(
        (float(x + width * col / divisions), float(y + height * row / divisions))
        for row in range(divisions + 1)
        for col in range(divisions + 1)
    )


def mesh_divisions(mesh: Mesh) -> int:
    side = math.isqrt(len(mesh))
    return side - 1 if side * side == len(mesh) and 2 <= side <= 11 else 0


def resample_mesh(mesh: Mesh, divisions: int) -> Mesh | None:
    """Interpolate an existing mesh onto a different control grid."""
    old = mesh_divisions(mesh)
    if old == 0 or not 1 <= divisions <= 10 or not valid_mesh(mesh):
        return None
    if old == divisions:
        return mesh
    side = old + 1
    result = []
    for row in range(divisions + 1):
        v = row * old / divisions
        source_row = min(old - 1, math.floor(v))
        fy = v - source_row
        for col in range(divisions + 1):
            u = col * old / divisions
            source_col = min(old - 1, math.floor(u))
            fx = u - source_col
            a = mesh[source_row * side + source_col]
            b = mesh[source_row * side + source_col + 1]
            c = mesh[(source_row + 1) * side + source_col]
            d = mesh[(source_row + 1) * side + source_col + 1]
            result.append(
                tuple(
                    (1 - fy) * ((1 - fx) * a[i] + fx * b[i]) + fy * ((1 - fx) * c[i] + fx * d[i])
                    for i in range(2)
                )
            )
    sampled = tuple(result)
    return sampled if valid_mesh(sampled) else None


def _cell(mesh: Mesh, row: int, col: int, side: int) -> Quad:
    return (
        mesh[row * side + col],
        mesh[row * side + col + 1],
        mesh[(row + 1) * side + col + 1],
        mesh[(row + 1) * side + col],
    )


def valid_mesh(mesh: Mesh) -> bool:
    divisions = mesh_divisions(mesh)
    if divisions == 0 or not all(math.isfinite(value) for point in mesh for value in point):
        return False
    signs = []
    for row in range(divisions):
        for col in range(divisions):
            cell = _cell(mesh, row, col, divisions + 1)
            if not valid_quad(cell):
                return False
            first, second, _, fourth = cell
            cross = (second[0] - first[0]) * (fourth[1] - first[1]) - (second[1] - first[1]) * (
                fourth[0] - first[0]
            )
            signs.append(cross > 0)
    return all(sign == signs[0] for sign in signs)


def _inverse_bilinear(
    corners: NDArray[np.float32], x: NDArray[np.float32], y: NDArray[np.float32]
) -> tuple[NDArray[np.float32], NDArray[np.float32], NDArray[np.bool_]]:
    """Invert A + B*u + C*v + D*u*v for pixel centers in a convex cell."""
    a = corners[0]
    b, c = corners[1] - a, corners[3] - a
    d = a - corners[1] + corners[2] - corners[3]
    qx, qy = x - a[0], y - a[1]
    determinant = float(b[0] * c[1] - b[1] * c[0])
    if not np.any(d):
        u = (qx * c[1] - qy * c[0]) / determinant
        v = (b[0] * qy - b[1] * qx) / determinant
        inside = (u >= -1e-5) & (u <= 1.00001) & (v >= -1e-5) & (v <= 1.00001)
        return u, v, inside
    quadratic = float(b[1] * d[0] - b[0] * d[1])
    linear = qx * d[1] - qy * d[0] - determinant
    constant = qx * c[1] - qy * c[0]
    if abs(quadratic) < 1e-8:
        u = np.divide(
            -constant, linear, out=np.full_like(constant, -1), where=np.abs(linear) > 1e-8
        )
        real = np.ones_like(u, dtype=bool)
    else:
        discriminant = linear * linear - 4 * quadratic * constant
        # For a convex cell the valid root's derivative has the opposite sign
        # to its Jacobian. Select that root directly, including reflected cells.
        real = discriminant >= 0
        np.maximum(discriminant, 0, out=discriminant)
        root = np.sqrt(discriminant, out=discriminant)
        np.copysign(root, -determinant, out=root)
        denominator = -linear - root
        u = np.divide(
            2 * constant,
            denominator,
            out=np.full_like(constant, -1),
            where=np.abs(denominator) > 1e-8,
        )
        direct = linear * determinant > 0
        if np.any(direct):
            u[direct] = (-linear[direct] + root[direct]) / (2 * quadratic)
    # Taking the cross product with B cancels B*u without subtracting large
    # nearly equal coordinates, which also keeps thin convex cells stable.
    numerator = b[0] * qy - b[1] * qx
    denominator = determinant - quadratic * u
    v = np.divide(
        numerator,
        denominator,
        out=np.full_like(numerator, -1),
        where=np.abs(denominator) > 1e-8,
    )
    inside = real & (u >= -1e-5) & (u <= 1.00001) & (v >= -1e-5) & (v <= 1.00001)
    return u, v, inside


def _sample_bilinear_cell(
    image: NDArray[np.uint8],
    mask: NDArray[np.uint8],
    dest: NDArray[np.float32],
    *,
    source: NDArray[np.float32],
    clipped: tuple[int, int, int, int],
    origin: tuple[int, int],
    result_image: NDArray[np.uint8],
    result_mask: NDArray[np.uint8],
    mask_mode: str,
    kernel: MeshMapKernel | None,
) -> bool:
    """Remap short row bands and report whether this cell can use parallel workers."""
    left, top, right, bottom = clipped
    x = np.arange(left, right, dtype=np.float32)[None, :] + 0.5
    width = right - left
    band_height = max(1, min(128, 128 * 1024 // width))
    bands = range(top, bottom, band_height)
    large_cell = width * (bottom - top) >= _PARALLEL_CELL_PIXELS and len(bands) > 1
    if not large_cell:
        kernel = None
    sx, sy = source[0]
    sw, sh = source[1, 0] - sx, source[3, 1] - sy

    def sample_rows(rows: range) -> None:
        for band_top in rows:
            band_bottom = min(bottom, band_top + band_height)
            y = np.arange(band_top, band_bottom, dtype=np.float32)[:, None] + 0.5
            if kernel is None:
                u, v, inside = _inverse_bilinear(dest, x, y)
                map_x = sx + u * sw - 0.5
                map_y = sy + v * sh - 0.5
            else:
                map_x, map_y, inside = kernel(dest, x, y, sx, sy, sw, sh)
            sampled_image = cv2.remap(image, map_x, map_y, cv2.INTER_LINEAR)
            sampled_mask = cv2.remap(
                mask,
                map_x,
                map_y,
                cv2.INTER_LINEAR if mask_mode == "soft" else cv2.INTER_NEAREST,
            )
            if mask_mode == "binary":
                cv2.threshold(sampled_mask, 127, 255, cv2.THRESH_BINARY, dst=sampled_mask)
            oy, ox = band_top - origin[1], left - origin[0]
            height = band_bottom - band_top
            target_mask = result_mask[oy : oy + height, ox : ox + width]
            target_image = result_image[oy : oy + height, ox : ox + width]
            present = (inside & (sampled_mask > 0)).view(np.uint8)
            cv2.copyTo(sampled_mask, present, dst=target_mask)
            cv2.copyTo(sampled_image, present, dst=target_image)

    if not large_cell:
        sample_rows(bands)
        return False
    # Rows are disjoint. Finish this cell before the next one writes its shared edges.
    worker_count = min(_ROW_WORKERS, len(bands))
    jobs = [_ROW_POOL.submit(sample_rows, bands[i::worker_count]) for i in range(worker_count)]
    wait(jobs)
    for job in jobs:
        job.result()
    return True


def _copy_regular_grid(
    image: NDArray[np.uint8],
    mask: NDArray[np.uint8],
    points: NDArray[np.float32],
    divisions: int,
    bounds: tuple[int, int, int, int],
    mask_mode: str,
) -> tuple[NDArray[np.uint8], NDArray[np.uint8], tuple[int, int, int, int]] | None:
    """Copy an integer translation with an unchanged grid at pixel-aligned coordinates."""
    height, width = mask.shape
    origin_x, origin_y = map(int, points[0])
    # At very distant coordinates float32 rounding of the grid can change the
    # interpolation weights. Use the general sampler there.
    if (
        divisions == 1
        or np.max(np.abs(points)) >= 32767
        or not np.array_equal(points[0], (origin_x, origin_y))
    ):
        return None
    grid = regular_mesh((origin_x, origin_y, width, height), divisions)
    if not np.array_equal(points, np.asarray(grid, dtype=np.float32)):
        return None
    x, y, out_width, out_height = bounds
    sx, sy = x - origin_x, y - origin_y
    region = np.s_[sy : sy + out_height, sx : sx + out_width]
    selected = mask[region]
    result_mask = (
        cv2.threshold(selected, 127, 255, cv2.THRESH_BINARY)[1]
        if mask_mode == "binary"
        else selected.copy()
    )
    return cv2.copyTo(image[region], result_mask), result_mask, bounds


def warp_mesh_payload(
    payload: SelectionPayload,
    mesh: Mesh,
    *,
    premultiplied: bool,
    mask_mode: str,
    canvas_size: tuple[int, int] | None = None,
    on_large_sample: Callable[[], None] | None = None,
    kernel: ResampleKernel = ResampleKernel.BILINEAR,
) -> tuple[NDArray[np.uint8], NDArray[np.uint8], tuple[int, int, int, int]] | None:
    """Sample each cell into one image and mask patch in canvas coordinates."""
    if not valid_mesh(mesh):
        return None
    with read_selection_pixels(payload, premultiplied=premultiplied) as (image, mask):
        if image is None or mask is None or image.shape[:2] != mask.shape or 0 in mask.shape:
            return None
        return _warp_mesh_arrays(
            image,
            mask,
            mesh,
            mask_mode,
            canvas_size,
            on_large_sample,
            kernel=kernel,
            premultiplied=premultiplied,
        )


def prepare_mesh_sampler() -> None:
    """Prepare accelerated sampling after a large interactive edit becomes idle."""
    prepare_map_kernel(_ROW_POOL)


def _cell_source(
    width: int, height: int, row: int, col: int, divisions: int
) -> NDArray[np.float32]:
    return np.asarray(
        (
            (width * col / divisions, height * row / divisions),
            (width * (col + 1) / divisions, height * row / divisions),
            (width * (col + 1) / divisions, height * (row + 1) / divisions),
            (width * col / divisions, height * (row + 1) / divisions),
        ),
        dtype=np.float32,
    )


def mesh_inverse_map(mesh: Mesh, source_size: tuple[int, int]) -> Callable[
    [tuple[int, int, int, int]],
    tuple[NDArray[np.float32], NDArray[np.float32], NDArray[np.bool_]],
]:
    """Source index positions of document pixels, as the bilinear cells sample them.

    A pixel on an edge shared by two cells takes the later cell, which is where the cell
    sampler writes it last.
    """
    width, height = source_size
    divisions = mesh_divisions(mesh)
    kernel = ready_map_kernel()

    def inverse_map(
        bounds: tuple[int, int, int, int],
    ) -> tuple[NDArray[np.float32], NDArray[np.float32], NDArray[np.bool_]]:
        bx, by, bw, bh = bounds
        map_x = np.zeros((bh, bw), np.float32)
        map_y = np.zeros((bh, bw), np.float32)
        inside = np.zeros((bh, bw), bool)
        for row in range(divisions):
            for col in range(divisions):
                dest = np.asarray(_cell(mesh, row, col, divisions + 1), dtype=np.float32)
                left = max(bx, math.floor(float(dest[:, 0].min())))
                top = max(by, math.floor(float(dest[:, 1].min())))
                right = min(bx + bw, math.ceil(float(dest[:, 0].max())))
                bottom = min(by + bh, math.ceil(float(dest[:, 1].max())))
                if right <= left or bottom <= top:
                    continue
                source = _cell_source(width, height, row, col, divisions)
                sx, sy = source[0]
                sw, sh = source[1, 0] - sx, source[3, 1] - sy
                x = np.arange(left, right, dtype=np.float32)[None, :] + 0.5
                y = np.arange(top, bottom, dtype=np.float32)[:, None] + 0.5
                if kernel is None:
                    u, v, cell_inside = _inverse_bilinear(dest, x, y)
                    cell_x, cell_y = sx + u * sw - 0.5, sy + v * sh - 0.5
                else:
                    cell_x, cell_y, cell_inside = kernel(dest, x, y, sx, sy, sw, sh)
                region = np.s_[top - by : bottom - by, left - bx : right - bx]
                np.copyto(map_x[region], cell_x, where=cell_inside)
                np.copyto(map_y[region], cell_y, where=cell_inside)
                inside[region] |= cell_inside
        return map_x, map_y, inside

    return inverse_map


def _resample_mesh(  # noqa: PLR0913 - the source, its mesh and the destination
    image: NDArray[np.uint8],
    mask: NDArray[np.uint8],
    mesh: Mesh,
    bounds: tuple[int, int, int, int],
    mask_mode: str,
    kernel: ResampleKernel,
    *,
    premultiplied: bool,
) -> tuple[NDArray[np.uint8], NDArray[np.uint8]] | None:
    """Sample the mesh with ``kernel``; None keeps the bilinear cells."""
    height, width = mask.shape
    x0, y0, out_width, out_height = bounds
    if mesh_divisions(mesh) > 1:
        return resample_bands(
            image,
            mask,
            kernel,
            bounds,
            mesh_inverse_map(mesh, (width, height)),
            premultiplied=premultiplied,
            mask_mode=mask_mode,
        )
    # A single cell keeps the four-corner projective map and the polygon's coverage.
    dest = np.asarray(_cell(mesh, 0, 0, 2), dtype=np.float32)
    source = _cell_source(width, height, 0, 0, 1)
    matrix = cv2.getPerspectiveTransform(source - 0.5, dest - 0.5).astype(np.float64)
    mapping = homography_from_forward(matrix, (x0, y0), (out_width, out_height))
    sampled = mapping and resample_homography(
        image, mask, kernel, mapping, premultiplied=premultiplied, mask_mode=mask_mode
    )
    if not sampled:
        return None
    color, selection = sampled
    coverage = np.zeros((out_height, out_width), dtype=np.uint8)
    cv2.fillConvexPoly(coverage, np.rint(dest - (x0, y0)).astype(np.int32), 255)
    selection[coverage == 0] = 0
    color[selection == 0] = 0
    return color, selection


def _warp_mesh_arrays(  # noqa: PLR0913, PLR0915 - the source, its mesh and the sampling
    image: NDArray[np.uint8],
    mask: NDArray[np.uint8],
    mesh: Mesh,
    mask_mode: str,
    canvas_size: tuple[int, int] | None,
    on_large_sample: Callable[[], None] | None,
    *,
    kernel: ResampleKernel = ResampleKernel.BILINEAR,
    premultiplied: bool = True,
) -> tuple[NDArray[np.uint8], NDArray[np.uint8], tuple[int, int, int, int]] | None:
    height, width = mask.shape
    points = np.asarray(mesh, dtype=np.float32)
    if not np.isfinite(points).all():
        return None
    x0, y0 = math.floor(float(points[:, 0].min())), math.floor(float(points[:, 1].min()))
    x1, y1 = math.ceil(float(points[:, 0].max())), math.ceil(float(points[:, 1].max()))
    if canvas_size is not None:
        x0, y0 = max(x0, 0), max(y0, 0)
        x1, y1 = min(x1, canvas_size[0]), min(y1, canvas_size[1])
    out_width, out_height = x1 - x0, y1 - y0
    if out_width < 1 or out_height < 1 or out_width * out_height > 100_000_000:
        return None
    divisions = mesh_divisions(mesh)
    bounds = (x0, y0, out_width, out_height)
    copied = _copy_regular_grid(image, mask, points, divisions, bounds, mask_mode)
    if copied is None and high_quality(kernel):
        sampled = _resample_mesh(
            image, mask, mesh, bounds, mask_mode, kernel, premultiplied=premultiplied
        )
        copied = None if sampled is None else (*sampled, bounds)
    if copied is not None:
        return copied
    result_image = np.zeros((out_height, out_width, 4), dtype=np.uint8)
    result_mask = np.zeros((out_height, out_width), dtype=np.uint8)
    map_kernel = ready_map_kernel()
    used_workers = False
    for row in range(divisions):
        for col in range(divisions):
            source = _cell_source(width, height, row, col, divisions)
            dest = np.asarray(_cell(mesh, row, col, divisions + 1), dtype=np.float32)
            left = max(x0, math.floor(float(dest[:, 0].min())))
            top = max(y0, math.floor(float(dest[:, 1].min())))
            right = min(x1, math.ceil(float(dest[:, 0].max())))
            bottom = min(y1, math.ceil(float(dest[:, 1].max())))
            if right <= left or bottom <= top:
                continue
            if divisions > 1:
                large_cell = _sample_bilinear_cell(
                    image,
                    mask,
                    dest,
                    source=source,
                    clipped=(left, top, right, bottom),
                    origin=(x0, y0),
                    result_image=result_image,
                    result_mask=result_mask,
                    mask_mode=mask_mode,
                    kernel=map_kernel,
                )
                used_workers |= large_cell
                continue
            # A single cell retains the existing four-corner projective behavior.
            matrix = cv2.getPerspectiveTransform(source - 0.5, dest - 0.5)
            matrix[0, :] -= left * matrix[2, :]
            matrix[1, :] -= top * matrix[2, :]
            size = (right - left, bottom - top)
            sampled_image = cv2.warpPerspective(image, matrix, size, flags=cv2.INTER_LINEAR)
            sampled_mask = cv2.warpPerspective(
                mask,
                matrix,
                size,
                flags=cv2.INTER_LINEAR if mask_mode == "soft" else cv2.INTER_NEAREST,
            )
            coverage = np.zeros((size[1], size[0]), dtype=np.uint8)
            cv2.fillConvexPoly(coverage, np.rint(dest - (left, top)).astype(np.int32), 255)
            sampled_mask = cv2.bitwise_and(sampled_mask, coverage)
            if mask_mode == "binary":
                sampled_mask = np.where(sampled_mask > 127, 255, 0).astype(np.uint8)
            oy, ox = top - y0, left - x0
            target_mask = result_mask[oy : oy + size[1], ox : ox + size[0]]
            target_image = result_image[oy : oy + size[1], ox : ox + size[0]]
            present = sampled_mask > 0
            target_mask[present] = sampled_mask[present]
            target_image[present] = sampled_image[present]
    if used_workers and map_kernel is None and on_large_sample is not None:
        on_large_sample()
    return result_image, result_mask, (x0, y0, out_width, out_height)
