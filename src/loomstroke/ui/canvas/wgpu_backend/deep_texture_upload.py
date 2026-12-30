"""Display textures of 16-bit layers, sent from their 16-bit pixels (Step 5-8b).

A 16-bit layer (``layer.deep_color``) is shown from an 8-bit display copy
(``layer.image``). A display compositor whose texture manager allows it
(``deep_textures_enabled``) instead keeps such a layer in an ``rgba16float``
texture, dense or in tiles of a separate ``rgba16float`` atlas, made from the
16-bit pixels the engine holds.

The texels are straight alpha, like every other layer texture, so mips,
transforms and the blend shader read them as they read an 8-bit layer. The
16-bit pixels are premultiplied: dividing them in 32-bit floats and storing
the quotient as float16 keeps about 11 bits of colour at any alpha, where the
8-bit copy has none left below an alpha of 1/255.

The 16-bit pixels are read only while the snapshot still shows the display
copy made from them: the image has the ``cacheKey`` it had when the snapshot
was taken. A preview that puts another image in the snapshot (a paint preview,
a selection preview) is sent from that image into the same float texture.

A 32-bit layer (Step 5-9) is sent as it is, in linear light above 1.0 too, and its handle
says so (``linear_light``): the shader applies the exposure and the sRGB curve, so a change
of the exposure sends nothing again, and mips average light. The engine makes its texels.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import numpy as np
from PySide6.QtCore import QRect

from loomstroke.engine.pixel_format import PixelFormat

from .sparse_layer_upload import upload_rgba
from .sparse_tile_atlas import SPARSE_TILE, SparseLayerTexture, is_sparse
from .types import WgpuTextureHandle, WgpuTextureUploadReport

FLOAT_TEXTURE_FORMAT = "rgba16float"
_ALPHA_ONE = 65535.0


def float_layer(manager: Any, layer: Any) -> bool:
    """The display keeps ``layer`` in an ``rgba16float`` texture."""

    pixels = getattr(layer, "deep_pixels", None)
    image = getattr(layer, "image", None)
    return (
        bool(getattr(manager, "deep_textures_enabled", False))
        and pixels is not None
        and str(getattr(layer, "layer_type", "raster")) == "raster"
        and getattr(layer, "native_display", None) is None
        and getattr(layer, "projective_preview", None) is None
        and image is not None
        and not image.isNull()
        and (image.width(), image.height()) == (int(pixels.width), int(pixels.height))
    )


def reads_engine(layer: Any) -> bool:
    """The snapshot's image is still the display copy of the 16-bit pixels."""

    key = getattr(layer, "deep_image_key", None)
    return key is not None and layer.image.cacheKey() == key


def straight_half(values: np.ndarray) -> np.ndarray:
    """Premultiplied RGBA uint16 as straight RGBA float16 (transparent pixels are 0)."""

    pixels = values.astype(np.float32)
    alpha = pixels[..., 3:4]
    colour = np.zeros_like(pixels[..., :3])
    np.divide(pixels[..., :3], alpha, out=colour, where=alpha > 0)
    out = np.empty(values.shape, np.float16)
    out[..., :3] = np.minimum(colour, 1.0)
    out[..., 3:] = alpha / _ALPHA_ONE
    return out


def _is_linear(layer: Any, engine: bool) -> bool:
    return engine and layer.deep_pixels.pixel_format is PixelFormat.RGBA32F


def _engine_rect(layer: Any, x: int, y: int, width: int, height: int) -> np.ndarray:
    if _is_linear(layer, True):
        texels = np.empty((height, width, 4), np.float16)
        if width and height:
            layer.deep_pixels.tiles.half_into(x, y, width, height, texels.view(np.uint8))
        return texels
    values = np.empty((height, width, 4), np.uint16)
    if width and height:
        layer.deep_pixels.tiles.read_into(x, y, width, height, values.view(np.uint8))
    return straight_half(values)


def _image_rect(layer: Any, x: int, y: int, width: int, height: int) -> np.ndarray:
    from .texture_manager import qimage_to_straight_rgba  # noqa: PLC0415 - import cycle

    rgba = qimage_to_straight_rgba(layer.image.copy(x, y, width, height))
    return (rgba.astype(np.float32) / 255.0).astype(np.float16)


def _rect_pixels(layer: Any, engine: bool, rect: tuple[int, int, int, int]) -> np.ndarray:
    pixels = _engine_rect(layer, *rect) if engine else _image_rect(layer, *rect)
    return np.ascontiguousarray(pixels)


def sync_float_texture(
    manager: Any,
    layer: Any,
    *,
    invalidation: Any,
    active_layer_id: str | None,
    sparse: bool,
) -> tuple[WgpuTextureHandle, WgpuTextureUploadReport, tuple[str, ...]]:
    """Upload a 16-bit layer of the display; ``sparse`` keeps it in atlas tiles."""

    layer_id = str(getattr(layer, "id", ""))
    image = layer.image
    width, height = int(image.width()), int(image.height())
    version = int(getattr(layer, "texture_version", 0))
    offset = (int(getattr(layer, "offset_x", 0)), int(getattr(layer, "offset_y", 0)))
    engine = reads_engine(layer)
    key = image.cacheKey()
    existing = manager.get(layer_id)
    if (
        existing is None
        or existing.texture_format != FLOAT_TEXTURE_FORMAT
        or (existing.width, existing.height) != (width, height)
        or is_sparse(existing) != sparse
    ):
        if existing is not None:
            manager.remove(layer_id)
        handle = _create(manager, layer_id, (width, height), offset, sparse=sparse)
        handle = replace(
            handle,
            texture_version=version,
            image_key=key,
            engine_pixels=engine,
            linear_light=_is_linear(layer, engine),
        )
        try:
            report = _upload_full(manager, handle, layer, engine, version)
        except Exception:
            handle.texture.destroy()
            raise
        manager._textures[layer_id] = handle
        return handle, report, ()

    resources_invalidated = invalidation is not None and (
        invalidation.gpu_resources.all_resources or layer_id in invalidation.gpu_resources.layer_ids
    )
    updated = replace(
        existing,
        texture_version=version,
        image_key=key,
        engine_pixels=engine,
        linear_light=_is_linear(layer, engine),
        offset_x=offset[0],
        offset_y=offset[1],
    )
    if (
        not resources_invalidated
        and existing.texture_version == version
        and existing.image_key == key
        and existing.engine_pixels == engine
    ):
        manager._textures[layer_id] = updated
        return updated, WgpuTextureUploadReport(layer_id, version, uploaded=False), ()

    rect = _partial_rect(
        manager, layer, existing, engine, invalidation, active_layer_id, resources_invalidated
    )
    try:
        if rect is None:
            report = _upload_full(manager, updated, layer, engine, version)
        else:
            report = _upload_rect(manager, updated, layer, engine, rect, version)
    except Exception:
        # A partially written texture no longer shows the previous version either.
        manager.remove(layer_id)
        raise
    manager._textures[layer_id] = updated
    return updated, report, ()


def _partial_rect(
    manager: Any,
    layer: Any,
    existing: WgpuTextureHandle,
    engine: bool,
    invalidation: Any,
    active_layer_id: str | None,
    resources_invalidated: bool,
) -> tuple[int, int, int, int] | None:
    """The changed rectangle, when only it needs sending (as the 8-bit path decides)."""

    if resources_invalidated or existing.engine_pixels != engine:
        return None
    size = (existing.width, existing.height)
    preview = getattr(layer, "preview_dirty_rect", None)
    if preview is not None:
        rect = QRect(*(int(value) for value in preview)).intersected(QRect(0, 0, *size))
        return None if rect.isEmpty() else (rect.x(), rect.y(), rect.width(), rect.height())
    if (
        active_layer_id is None
        or str(getattr(layer, "id", "")) != active_layer_id
        or invalidation is None
        or invalidation.full_recompose
    ):
        return None
    rect = manager._layer_upload_rect(layer, invalidation.dirty_rect, size)
    if rect is None:
        return None
    return rect.x(), rect.y(), rect.width(), rect.height()


def _create(
    manager: Any,
    layer_id: str,
    size: tuple[int, int],
    offset: tuple[int, int],
    *,
    sparse: bool,
) -> WgpuTextureHandle:
    width, height = size
    if sparse:
        texture = view = SparseLayerTexture(manager.float_atlas(), manager._bundle, width, height)
    else:
        wgpu = manager._wgpu
        texture = manager._device.create_texture(
            size=(width, height, 1),
            usage=wgpu.TextureUsage.TEXTURE_BINDING
            | wgpu.TextureUsage.COPY_DST
            | wgpu.TextureUsage.COPY_SRC,
            format=FLOAT_TEXTURE_FORMAT,
        )
        view = texture.create_view()
    return WgpuTextureHandle(
        texture=texture,
        view=view,
        width=width,
        height=height,
        layer_id=layer_id,
        offset_x=offset[0],
        offset_y=offset[1],
        texture_format=FLOAT_TEXTURE_FORMAT,
    )


def _upload_full(
    manager: Any, handle: WgpuTextureHandle, layer: Any, engine: bool, version: int
) -> WgpuTextureUploadReport:
    """Send every texel, a band of tile rows at a time (a band of floats, not the layer)."""

    width, height = handle.width, handle.height
    sparse: SparseLayerTexture | None = handle.texture if is_sparse(handle) else None
    for top in range(0, height, SPARSE_TILE):
        band_height = min(SPARSE_TILE, height - top)
        band = _rect_pixels(layer, engine, (0, top, width, band_height))
        if sparse is None:
            manager._queue.write_texture(
                {"texture": handle.texture, "origin": (0, top, 0)},
                band,
                {"bytes_per_row": width * 8, "rows_per_image": band_height},
                (width, band_height, 1),
            )
        else:
            _write_band(sparse, band, top // SPARSE_TILE)
    if sparse is not None:
        sparse.flush_table()
        manager.display_mips.mark_dirty(str(handle.layer_id), sparse, None)
    else:
        manager.display_mips.mark_dirty(str(handle.layer_id), handle.texture, None)
    return WgpuTextureUploadReport(str(handle.layer_id), version, uploaded=True)


def _write_band(sparse: SparseLayerTexture, band: np.ndarray, ty: int) -> None:
    """Write the non-empty tiles of one band of tile rows; empty ones give their slot back."""

    band_height, width = band.shape[:2]
    for tx in range(sparse.tiles_x):
        left = tx * SPARSE_TILE
        right = min(width, left + SPARSE_TILE)
        if not band[:, left:right, 3].any():
            sparse.drop(tx, ty)
            continue
        slot = sparse.ensure(tx, ty, cleared=False)
        sparse.atlas.write(
            slot,
            band,
            offset=left * 8,
            bytes_per_row=width * 8,
            size=(right - left, band_height),
        )


def _upload_rect(
    manager: Any,
    handle: WgpuTextureHandle,
    layer: Any,
    engine: bool,
    rect: tuple[int, int, int, int],
    version: int,
) -> WgpuTextureUploadReport:
    x, y, width, height = rect
    data = _rect_pixels(layer, engine, rect)
    if is_sparse(handle):
        return upload_rgba(manager, handle, data, rect, version, partial=True)
    manager._queue.write_texture(
        {"texture": handle.texture, "origin": (x, y, 0)},
        data,
        {"bytes_per_row": width * 8, "rows_per_image": height},
        (width, height, 1),
    )
    manager.display_mips.mark_dirty(
        str(handle.layer_id), handle.texture, (x, y, x + width, y + height)
    )
    return WgpuTextureUploadReport(str(handle.layer_id), version, uploaded=True, partial=True)


__all__ = (
    "FLOAT_TEXTURE_FORMAT",
    "float_layer",
    "reads_engine",
    "straight_half",
    "sync_float_texture",
)
