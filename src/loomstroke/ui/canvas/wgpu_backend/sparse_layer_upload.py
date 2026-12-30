"""Upload layer pixels into sparse tiles (see ``sparse_tile_atlas``).

A full upload scans the layer image for non-empty tiles without converting
it, converts each run of neighbouring non-empty tiles of a tile row once, and
writes every tile of the run out of that band. Empty tiles are neither
converted nor sent, and tiles that became empty give their slot back.

A partial upload (paint tiles, dirty rectangles) writes the part of each
touched tile. A tile without a slot is skipped while the new pixels are
transparent; otherwise it gets a slot that is cleared first, because the rest
of that tile is transparent in the uploaded state.

The occupancy test reads the stored bytes: in the four 32-bit formats with
alpha an all-zero pixel converts to transparent black, so a tile skipped here
holds exactly what the dense texture would hold. Other formats stay dense.
"""

from __future__ import annotations

from typing import Any

import numpy as np
from PySide6.QtGui import QImage

from loomstroke.core.appearance.live_styles import layer_styles

from .sparse_tile_atlas import ATLAS_TILES_PER_ROW, SPARSE_TILE, SparseLayerTexture, is_sparse
from .types import WgpuTextureUploadReport

_SPARSE_FORMATS = frozenset(
    {
        QImage.Format.Format_ARGB32,
        QImage.Format.Format_ARGB32_Premultiplied,
        QImage.Format.Format_RGBA8888,
        QImage.Format.Format_RGBA8888_Premultiplied,
    }
)


def sparse_image_supported(image: Any) -> bool:
    return isinstance(image, QImage) and not image.isNull() and image.format() in _SPARSE_FORMATS


def occupied_tiles(image: QImage) -> np.ndarray:
    """Boolean ``(tiles_y, tiles_x)``: tiles holding any non-zero stored pixel."""

    width, height = image.width(), image.height()
    raw = np.frombuffer(image.constBits(), dtype=np.uint8).reshape(height, image.bytesPerLine())
    # Two pixels per word when the row allows it: one memory-bound pass.
    if width % 2 == 0:
        words, per_tile = raw[:, : width * 4].view(np.uint64), SPARSE_TILE // 2
    else:
        words, per_tile = raw[:, : width * 4].view(np.uint32), SPARSE_TILE
    tiles_x = -(-width // SPARSE_TILE)
    occupied = np.zeros((-(-height // SPARSE_TILE), tiles_x), dtype=bool)
    for ty in range(occupied.shape[0]):
        row = words[ty * SPARSE_TILE : (ty + 1) * SPARSE_TILE].max(axis=0)
        full = row.shape[0] // per_tile
        occupied[ty, :full] = row[: full * per_tile].reshape(full, per_tile).any(axis=1)
        if full < tiles_x:
            occupied[ty, full] = row[full * per_tile :].any()
    return occupied


def _band_rgba(image: QImage, y: int, height: int) -> tuple[np.ndarray, int, int, Any]:
    """Straight RGBA8 of the full-width rows ``y`` to ``y + height``.

    Returns ``(buffer, offset, row_bytes, owner)``: the band starts ``offset``
    bytes into the flat ``buffer``; keep ``owner`` alive until it is written.
    An RGBA8888 image is read in place; other formats convert a view of the rows.
    """

    row_bytes = image.bytesPerLine()
    raw = np.frombuffer(image.constBits(), dtype=np.uint8)
    if image.format() == QImage.Format.Format_RGBA8888:
        return raw, y * row_bytes, row_bytes, image
    rows = raw[y * row_bytes : (y + height) * row_bytes]
    view = QImage(rows.data, image.width(), height, row_bytes, image.format())
    converted = view.convertToFormat(QImage.Format.Format_RGBA8888)
    buffer = np.frombuffer(converted.constBits(), dtype=np.uint8)
    return buffer, 0, converted.bytesPerLine(), converted


def _atlas_row_spans(slots: list[int]) -> list[tuple[int, int]]:
    """``(first index, count)`` runs of slots that sit side by side in one atlas row."""

    spans: list[tuple[int, int]] = []
    for index, slot in enumerate(slots):
        if spans and slot == slots[index - 1] + 1 and slot % ATLAS_TILES_PER_ROW != 0:
            first, count = spans[-1]
            spans[-1] = (first, count + 1)
        else:
            spans.append((index, 1))
    return spans


def upload_image(manager: Any, handle: Any, image: QImage, version: int) -> WgpuTextureUploadReport:
    """Make every tile of ``handle`` match ``image``."""

    sparse: SparseLayerTexture = handle.texture
    occupied = manager.tile_occupancy(image)
    sparse.atlas.reserve(int(np.count_nonzero(occupied & (sparse.entries == 0))))
    width, height = sparse.width, sparse.height
    for ty in range(sparse.tiles_y):
        y0 = ty * SPARSE_TILE
        band_height = min(SPARSE_TILE, height - y0)
        row = occupied[ty]
        if not row.any():
            for tx in np.flatnonzero(sparse.entries[ty]):
                sparse.drop(int(tx), ty)
            continue
        buffer, base, row_bytes, owner = _band_rgba(image, y0, band_height)
        tx = 0
        while tx < sparse.tiles_x:
            if not row[tx]:
                sparse.drop(tx, ty)
                tx += 1
                continue
            end = tx
            while end < sparse.tiles_x and row[end]:
                end += 1
            slots = [sparse.ensure(column, ty, cleared=False) for column in range(tx, end)]
            for first, count in _atlas_row_spans(slots):
                left = (tx + first) * SPARSE_TILE
                sparse.atlas.write(
                    slots[first],
                    buffer,
                    offset=base + left * 4,
                    bytes_per_row=row_bytes,
                    size=(min(count * SPARSE_TILE, width - left), band_height),
                )
            tx = end
        del owner
    sparse.flush_table()
    manager.display_mips.mark_dirty(str(handle.layer_id), sparse, None)
    return WgpuTextureUploadReport(str(handle.layer_id), version, uploaded=True)


def upload_rgba(
    manager: Any,
    handle: Any,
    rgba: np.ndarray,
    rect: tuple[int, int, int, int],
    version: int,
    *,
    partial: bool,
) -> WgpuTextureUploadReport:
    """Write straight RGBA ``rgba`` (the pixels of ``rect`` = x, y, w, h).

    ``rgba`` holds bytes for an ``rgba8unorm`` atlas and float16 for ``rgba16float``.
    """

    sparse: SparseLayerTexture = handle.texture
    data = np.ascontiguousarray(rgba)
    x, y, width, height = (int(value) for value in rect)
    texel = 4 * data.itemsize
    row_bytes = width * texel
    for ty in range(y // SPARSE_TILE, (y + height - 1) // SPARSE_TILE + 1):
        top = ty * SPARSE_TILE
        tile_height = min(SPARSE_TILE, sparse.height - top)
        sy0, sy1 = max(y, top), min(y + height, top + tile_height)
        for tx in range(x // SPARSE_TILE, (x + width - 1) // SPARSE_TILE + 1):
            left = tx * SPARSE_TILE
            tile_width = min(SPARSE_TILE, sparse.width - left)
            sx0, sx1 = max(x, left), min(x + width, left + tile_width)
            part = data[sy0 - y : sy1 - y, sx0 - x : sx1 - x]
            ink = bool(part.any())
            covered = (sx1 - sx0, sy1 - sy0) == (tile_width, tile_height)
            if sparse.slot(tx, ty) is None and not ink:
                continue
            if covered and not ink:
                sparse.drop(tx, ty)
                continue
            slot = sparse.ensure(tx, ty, cleared=not covered)
            sparse.atlas.write(
                slot,
                data,
                x=sx0 - left,
                y=sy0 - top,
                offset=((sy0 - y) * width + (sx0 - x)) * texel,
                bytes_per_row=row_bytes,
                size=(sx1 - sx0, sy1 - sy0),
            )
    sparse.flush_table()
    manager.display_mips.mark_dirty(
        str(handle.layer_id), sparse, (x, y, x + width, y + height) if partial else None
    )
    return WgpuTextureUploadReport(str(handle.layer_id), version, uploaded=True, partial=partial)


def reserve_first_uploads(compositor: Any, layers: Any) -> None:
    """Grow the atlas once for the sparse layers this frame uploads for the first time.

    A frame records each layer's draw right after its upload, so an atlas that grows
    between two uploads must keep its previous texture for the draws already recorded.
    Opening a page of many layers grew it once per layer and held every generation
    until the submit, several times the final atlas. Reserving their tiles before the
    first draw keeps one growth per frame. Layers already resident upload changed
    tiles only and keep their own reservation.
    """
    manager = compositor.texture_manager
    if not getattr(manager, "sparse_enabled", False) or manager.sparse_refused:
        return
    total = 0
    for layer in layers:
        image = getattr(layer, "image", None)
        if (
            not compositor._is_drawable(layer)
            or not sparse_image_supported(image)
            or not sparse_draw_candidate(compositor, layer)
            # 16-bit layers take tiles of their own float atlas (deep_texture_upload).
            or (
                getattr(manager, "deep_textures_enabled", False)
                and getattr(layer, "deep_pixels", None) is not None
            )
        ):
            continue
        existing = manager.get(str(getattr(layer, "id", "")))
        if (
            existing is not None
            and is_sparse(existing)
            and (existing.width, existing.height) == (image.width(), image.height())
        ):
            continue
        total += int(np.count_nonzero(manager.tile_occupancy(image)))
    if total:
        manager.reserve_sparse_tiles(total)


def sparse_draw_candidate(compositor: Any, layer: Any) -> bool:
    """A display draw reads this raster straight from its texture.

    Filters, layer styles and their backdrops, prescaled vector/text rasters,
    previews drawn on the GPU and native CMYK tiles all consume a dense
    texture, so such layers stay dense. Unknown style entries count as styles.
    """

    plain = (
        getattr(compositor.texture_manager, "sparse_enabled", False)
        and str(getattr(layer, "layer_type", "")) == "raster"
        and not getattr(layer, "filter_type", None)
        and not getattr(layer, "effect_type", None)
        and getattr(layer, "projective_preview", None) is None
        and getattr(layer, "native_display", None) is None
        and int(getattr(layer, "vector_raster_scale", 1) or 1) == 1
        and tuple(getattr(layer, "vector_raster_origin", (0, 0)) or (0, 0)) == (0, 0)
    )
    if not plain or compositor._visible_child_filters(layer):
        return False
    return not layer_styles(layer).render_order()


__all__ = (
    "occupied_tiles",
    "reserve_first_uploads",
    "sparse_draw_candidate",
    "sparse_image_supported",
    "upload_image",
    "upload_rgba",
)
