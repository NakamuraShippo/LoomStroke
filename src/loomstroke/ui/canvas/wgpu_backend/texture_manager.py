"""Texture cache and upload path for the optional wgpu backend."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import replace
from typing import Any

import numpy as np
from PySide6.QtCore import QRect
from PySide6.QtGui import QImage

from loomstroke.core.canvas_invalidation import RenderInvalidation

from .deep_texture_upload import FLOAT_TEXTURE_FORMAT, float_layer, sync_float_texture
from .display_mip_chain import WgpuDisplayMipCache
from .initial_texture_upload import upload_initial_or_full
from .native_cmyk_tile_textures import NativeCmykTileTextures
from .paint_tile_upload import paint_image_key, sync_paint_tiles
from .projective_preview_renderer import WgpuProjectivePreviewRenderer
from .qimage_region_converter import WgpuQImageRegionConverter
from .sparse_layer_upload import occupied_tiles, sparse_image_supported, upload_image, upload_rgba
from .sparse_tile_atlas import (
    SPARSE_TILE,
    TEXEL_BYTES,
    SparseAtlasFull,
    SparseLayerTexture,
    WgpuSparseTileAtlas,
    is_sparse,
)
from .types import (
    WgpuDeviceBundle,
    WgpuTextureError,
    WgpuTextureHandle,
    WgpuTextureUploadReport,
)


class WgpuTextureManager:
    """Cache layer textures by ``layer_id`` and ``texture_version``."""

    def __init__(self, bundle: WgpuDeviceBundle, *, texture_format: str = "rgba8unorm") -> None:
        self._bundle = bundle
        self._wgpu = bundle.wgpu
        self._device = bundle.device
        self._queue = bundle.queue
        self.texture_format = texture_format
        self._textures: dict[str, WgpuTextureHandle] = {}
        self._region_converter = WgpuQImageRegionConverter()
        self._native_tiles = NativeCmykTileTextures()
        self._projective: WgpuProjectivePreviewRenderer | None = None
        # Display-only minification levels (zoomed-out view compositing).
        self.display_mips = WgpuDisplayMipCache(bundle)
        # Display compositors keep plain raster layers as sparse tiles.
        self.sparse_enabled = False
        self._atlas: WgpuSparseTileAtlas | None = None
        self._sparse_refused = False
        # Tile occupancy scanned before the frame's draws, reused by the upload.
        self._occupancy: dict[int, np.ndarray] = {}
        # Display compositors keep 16-bit layers in rgba16float (deep_texture_upload).
        self.deep_textures_enabled = False
        self._float_atlas: WgpuSparseTileAtlas | None = None
        self._float_sparse_refused = False

    @property
    def sparse_atlas(self) -> WgpuSparseTileAtlas | None:
        return self._atlas

    @property
    def sparse_refused(self) -> bool:
        return self._sparse_refused

    def tile_occupancy(self, image: QImage) -> np.ndarray:
        """``occupied_tiles(image)``, scanned once per image content and frame."""

        key = int(image.cacheKey())
        occupied = self._occupancy.get(key)
        if occupied is None or occupied.shape != (
            -(-image.height() // SPARSE_TILE),
            -(-image.width() // SPARSE_TILE),
        ):
            occupied = self._occupancy[key] = occupied_tiles(image)
        return occupied

    def float_atlas(self) -> WgpuSparseTileAtlas:
        """The ``rgba16float`` atlas of the 16-bit layers kept as tiles."""

        if self._float_atlas is None:
            self._float_atlas = WgpuSparseTileAtlas(
                self._bundle, texture_format=FLOAT_TEXTURE_FORMAT
            )
        return self._float_atlas

    def reserve_sparse_tiles(self, count: int) -> None:
        """Grow the atlas once for ``count`` more tiles; a full atlas refuses layers later."""

        if self._atlas is None:
            self._atlas = WgpuSparseTileAtlas(self._bundle)
        with suppress(SparseAtlasFull):
            self._atlas.reserve(count)

    @property
    def projective_renderer(self) -> WgpuProjectivePreviewRenderer:
        if self._projective is None:
            self._projective = WgpuProjectivePreviewRenderer(self._bundle, self.display_mips)
        return self._projective

    def get(self, layer_id: str) -> WgpuTextureHandle | None:
        return self._textures.get(layer_id)

    def remove(self, layer_id: str) -> None:
        self._native_tiles.forget(layer_id)
        self.display_mips.forget(layer_id)
        if self._projective is not None:
            self._projective.end(self._textures, layer_id)
        handle = self._textures.pop(layer_id, None)
        if handle is not None and hasattr(handle.texture, "destroy"):
            handle.texture.destroy()

    def remove_stale(self, active_layer_ids: set[str]) -> None:
        for layer_id in set(self._textures) - active_layer_ids:
            self.remove(layer_id)
        # Called after the frame's submit: freed slots can be reused now.
        for atlas in (self._atlas, self._float_atlas):
            if atlas is not None:
                atlas.flush()
        self._occupancy.clear()

    def release(self) -> None:
        """Destroy all cached textures owned by this manager."""

        for layer_id in tuple(self._textures):
            self.remove(layer_id)
        if self._projective is not None:
            self._projective.release()
        self.display_mips.release()
        if self._atlas is not None:
            self._atlas.release()
            self._atlas = None
        if self._float_atlas is not None:
            self._float_atlas.release()
            self._float_atlas = None
        self._sparse_refused = False
        self._float_sparse_refused = False

    def estimated_bytes(self) -> int:
        """Return a conservative cache-size estimate for diagnostics."""

        layers = sum(
            (
                handle.texture.entries.nbytes
                if is_sparse(handle)
                else handle.width * handle.height * TEXEL_BYTES[handle.texture_format]
            )
            for handle in self._textures.values()
        )
        atlas = sum(
            atlas.estimated_bytes()
            for atlas in (self._atlas, self._float_atlas)
            if atlas is not None
        )
        return layers + atlas + self.display_mips.estimated_bytes()

    def sync_layer_texture(
        self,
        layer: Any,
        *,
        invalidation: RenderInvalidation | None = None,
        active_layer_id: str | None = None,
        allow_sparse: bool = False,
        display_level: int = 0,
        visible: tuple[int, int, int, int] | None = None,
    ) -> tuple[WgpuTextureHandle, WgpuTextureUploadReport, tuple[str, ...]]:
        """Upload ``layer``; ``allow_sparse`` lets a plain raster use sparse tiles.

        ``display_level`` is the finest display mip level the view reads; a
        selection preview may then draw there instead of at full size, and
        otherwise only within ``visible``, the layer texels the view shows.

        Only a display compositor passes it, for a layer that it draws
        straight from the texture. Any other caller gets a dense texture, and a
        sparse layer turns dense when a caller needs one.
        """
        layer_id = str(getattr(layer, "id", ""))
        projective = getattr(layer, "projective_preview", None)
        if projective is not None:
            # Four-corner selection previews draw on the GPU from resident inputs.
            result = self.projective_renderer.sync(
                self._textures, layer, projective, display_level=display_level, visible=visible
            )
            drawn = self.projective_renderer.last_drawn
            if drawn is not None:
                self.display_mips.mark_dirty(layer_id, result[0].texture, drawn)
            return result
        if self._projective is not None and layer_id in self._projective:
            self._projective.end(self._textures, layer_id)
        if getattr(layer, "native_display", None) is not None:
            return self._native_tiles.sync(self, layer, invalidation, qimage_to_straight_rgba)
        if self._native_tiles.forget(layer_id) is not None:
            self.remove(layer_id)
        if float_layer(self, layer):
            return self._sync_float(layer, layer_id, invalidation, active_layer_id, allow_sparse)
        image = getattr(layer, "image", None)
        sparse = (
            allow_sparse
            and self.sparse_enabled
            # A refusal sends new layers dense; layers already in the atlas stay.
            and (not self._sparse_refused or is_sparse(self._textures.get(layer_id)))
            and sparse_image_supported(image)
        )
        try:
            return self._sync_raster(layer, layer_id, invalidation, active_layer_id, sparse)
        except SparseAtlasFull:
            # The atlas reached the device limit: this and later layers stay dense.
            self._sparse_refused = True
            self.remove(layer_id)
            return self._sync_raster(layer, layer_id, invalidation, active_layer_id, False)

    def _sync_float(self, layer, layer_id, invalidation, active_layer_id, allow_sparse):
        sparse = (
            allow_sparse
            and self.sparse_enabled
            and (not self._float_sparse_refused or is_sparse(self._textures.get(layer_id)))
        )
        try:
            return sync_float_texture(
                self,
                layer,
                invalidation=invalidation,
                active_layer_id=active_layer_id,
                sparse=sparse,
            )
        except SparseAtlasFull:
            # The float atlas reached the device limit: this and later 16-bit layers stay dense.
            self._float_sparse_refused = True
            self.remove(layer_id)
            return sync_float_texture(
                self,
                layer,
                invalidation=invalidation,
                active_layer_id=active_layer_id,
                sparse=False,
            )

    def _sync_raster(
        self,
        layer: Any,
        layer_id: str,
        invalidation: RenderInvalidation | None,
        active_layer_id: str | None,
        sparse: bool,
    ) -> tuple[WgpuTextureHandle, WgpuTextureUploadReport, tuple[str, ...]]:
        image, width, height, version, offset_x, offset_y = self._raster_input(layer, layer_id)
        existing = self._textures.get(layer_id)
        if existing is not None and (
            (is_sparse(existing) and not sparse) or existing.texture_format != "rgba8unorm"
        ):
            # Dense from sparse, or 8-bit from a 16-bit layer's float texture.
            self.remove(layer_id)
            existing = None
        resources_invalidated = invalidation is not None and (
            invalidation.gpu_resources.all_resources
            or layer_id in invalidation.gpu_resources.layer_ids
        )

        if existing is None or existing.width != width or existing.height != height:
            handle = self._create_layer_texture(
                layer_id=layer_id,
                width=width,
                height=height,
                texture_version=version,
                offset_x=offset_x,
                offset_y=offset_y,
                sparse=sparse,
            )
            return self._initialize_texture(layer, handle, existing)

        if getattr(layer, "paint_upload", None) is not None or existing.paint_display:
            return sync_paint_tiles(
                self, existing, layer, resources_invalidated, qimage_to_straight_rgba
            )

        if not resources_invalidated and existing.texture_version == version:
            self._textures[layer_id] = replace(existing, offset_x=offset_x, offset_y=offset_y)
            return (
                self._textures[layer_id],
                WgpuTextureUploadReport(
                    layer_id=layer_id,
                    texture_version=version,
                    uploaded=False,
                ),
                (),
            )

        handle = existing
        updated = replace(
            handle,
            texture_version=version,
            image_key=image.cacheKey(),
            offset_x=offset_x,
            offset_y=offset_y,
        )
        return self._update_raster_texture(
            layer, updated, invalidation, active_layer_id, resources_invalidated
        )

    def _update_raster_texture(
        self, layer, handle, invalidation, active_layer_id, resources_invalidated
    ):
        image, layer_id = layer.image, handle.layer_id
        width, height, version = handle.width, handle.height, handle.texture_version
        dirty_rect = invalidation.dirty_rect if invalidation is not None else None
        # transient preview layers carry their own texture-space dirty rect
        # (small per-frame region of an otherwise unchanged image)
        preview_rect = getattr(layer, "preview_dirty_rect", None)
        if preview_rect is not None:
            px, py, pw, ph = (int(v) for v in preview_rect)
            preview_qrect = QRect(px, py, pw, ph).intersected(QRect(0, 0, width, height))
            if not preview_qrect.isEmpty():
                converted_region = self._region_converter.convert_region(image, preview_qrect)
                if converted_region is not None:
                    region_rgba, region_rect = converted_region
                    report = self._upload_partial_region(handle, region_rgba, region_rect, version)
                    self._textures[layer_id] = handle
                    return handle, report, ()
        partial_rect = self._layer_upload_rect(layer, dirty_rect, (width, height))
        can_partial = (
            active_layer_id is not None
            and layer_id == active_layer_id
            and invalidation is not None
            and not invalidation.full_recompose
            # Backend resource invalidation (device regeneration etc.) is
            # independent of dirty pixels: the whole texture content must
            # be re-uploaded, so partial upload is excluded entirely.
            and not resources_invalidated
            and partial_rect is not None
            # Prescaled or tight-region vector/text rasters (view
            # compositing C2 / live-edit bypass) carry canvas-px dirty
            # rects that no longer map 1:1 to texels.
            and int(getattr(layer, "vector_raster_scale", 1) or 1) == 1
            and tuple(getattr(layer, "vector_raster_origin", (0, 0)) or (0, 0)) == (0, 0)
        )
        if can_partial and partial_rect is not None:
            # P0-02: version miss on a same-size dense raster with a safe
            # 1:1 dirty mapping converts only the clipped ROI.  A converter
            # miss falls back to the full conversion with the identical
            # partial-upload behaviour.
            converted_region = self._region_converter.convert_region(image, partial_rect)
            if converted_region is not None:
                region_rgba, region_rect = converted_region
                report = self._upload_partial_region(handle, region_rgba, region_rect, version)
            else:
                rgba = qimage_to_straight_rgba(image)
                report = self._upload_partial(handle, rgba, partial_rect, version)
            self._textures[layer_id] = handle
            return handle, report, ()

        reason = (
            "dirty rect partial upload was unsafe; used full upload fallback"
            if dirty_rect is not None
            else None
        )
        warnings = (f"layer {layer_id}: {reason}",) if reason else ()
        if is_sparse(handle):
            report = replace(
                upload_image(self, handle, image, version),
                fallback_full_upload=reason is not None,
                reason=reason,
            )
            self._textures[layer_id] = handle
            return handle, report, warnings
        pixels = (
            _straight_rgba_view(image)
            if getattr(layer, "selection_preview_image_key", None) == image.cacheKey()
            else nullcontext(qimage_to_straight_rgba(image))
        )
        with pixels as rgba:
            report = self._upload_full(handle, rgba, version, fallback_reason=reason)
        self._textures[layer_id] = handle
        return handle, report, warnings

    def _initialize_texture(self, layer, handle, existing):
        paint = getattr(layer, "paint_upload", None) is not None
        handle = replace(handle, image_key=paint_image_key(layer), paint_display=paint)
        try:
            if is_sparse(handle):
                report = upload_image(self, handle, layer.image, handle.texture_version)
            elif paint:
                report = self._upload_full(
                    handle, qimage_to_straight_rgba(layer.image), handle.texture_version
                )
            else:
                report = upload_initial_or_full(
                    self, layer, handle, handle.texture_version, qimage_to_straight_rgba
                )
        except Exception:
            handle.texture.destroy()
            raise
        if existing is not None:
            existing.texture.destroy()
        self._textures[handle.layer_id] = handle
        return handle, report, ()

    @staticmethod
    def _raster_input(layer: Any, layer_id: str) -> tuple[QImage, int, int, int, int, int]:
        image = getattr(layer, "image", None)
        if image is None or image.isNull():
            raise WgpuTextureError(f"layer {layer_id!r} has no raster image")
        return (
            image,
            int(image.width()),
            int(image.height()),
            int(getattr(layer, "texture_version", 0)),
            int(getattr(layer, "offset_x", 0)),
            int(getattr(layer, "offset_y", 0)),
        )

    def _layer_upload_rect(self, layer, dirty_rect, texture_size):
        from loomstroke.core.command_layer_access import (  # noqa: PLC0415
            _layer_transform,
        )
        from loomstroke.core.raster_edit_geometry import (  # noqa: PLC0415
            RasterEditGeometry,
        )

        if dirty_rect is not None and getattr(layer, "layer_type", None) in {"raster", "ai_effect"}:
            transform = _layer_transform(layer)
            if transform.scale_x != 1 or transform.scale_y != 1 or transform.rotation != 0:
                try:
                    return RasterEditGeometry.capture(layer).source_rect(dirty_rect)
                except ValueError:
                    return None
        return self._partial_upload_rect(
            dirty_rect,
            layer_offset=(int(getattr(layer, "offset_x", 0)), int(getattr(layer, "offset_y", 0))),
            texture_size=texture_size,
        )

    def _create_layer_texture(
        self,
        *,
        layer_id: str,
        width: int,
        height: int,
        texture_version: int,
        offset_x: int,
        offset_y: int,
        sparse: bool = False,
    ) -> WgpuTextureHandle:
        if sparse:
            if self._atlas is None:
                self._atlas = WgpuSparseTileAtlas(self._bundle)
            table = SparseLayerTexture(self._atlas, self._bundle, width, height)
            return WgpuTextureHandle(
                texture=table,
                view=table,
                width=width,
                height=height,
                layer_id=layer_id,
                texture_version=texture_version,
                offset_x=offset_x,
                offset_y=offset_y,
            )
        usage = (
            self._wgpu.TextureUsage.TEXTURE_BINDING
            | self._wgpu.TextureUsage.COPY_DST
            | self._wgpu.TextureUsage.COPY_SRC
        )
        texture = self._device.create_texture(
            size=(width, height, 1),
            usage=usage,
            format=self._wgpu.TextureFormat.rgba8unorm,
        )
        return WgpuTextureHandle(
            texture=texture,
            view=texture.create_view(),
            width=width,
            height=height,
            layer_id=layer_id,
            texture_version=texture_version,
            offset_x=offset_x,
            offset_y=offset_y,
        )

    def _upload_full(
        self,
        handle: WgpuTextureHandle,
        rgba: np.ndarray,
        texture_version: int,
        *,
        fallback_reason: str | None = None,
    ) -> WgpuTextureUploadReport:
        if is_sparse(handle):
            report = upload_rgba(
                self,
                handle,
                rgba,
                (0, 0, handle.width, handle.height),
                texture_version,
                partial=False,
            )
            return replace(
                report, fallback_full_upload=fallback_reason is not None, reason=fallback_reason
            )
        data = np.ascontiguousarray(rgba)
        self._queue.write_texture(
            {"texture": handle.texture, "origin": (0, 0, 0)},
            data,
            {"bytes_per_row": handle.width * 4, "rows_per_image": handle.height},
            (handle.width, handle.height, 1),
        )
        self.display_mips.mark_dirty(str(handle.layer_id), handle.texture, None)
        return WgpuTextureUploadReport(
            layer_id=str(handle.layer_id),
            texture_version=texture_version,
            uploaded=True,
            partial=False,
            fallback_full_upload=fallback_reason is not None,
            reason=fallback_reason,
        )

    def _upload_partial_region(
        self,
        handle: WgpuTextureHandle,
        region_rgba: np.ndarray,
        rect: QRect,
        texture_version: int,
    ) -> WgpuTextureUploadReport:
        """Upload an already ROI-converted array at ``rect`` (P0-02)."""

        if is_sparse(handle):
            box = (rect.x(), rect.y(), rect.width(), rect.height())
            return upload_rgba(self, handle, region_rgba, box, texture_version, partial=True)
        data = np.ascontiguousarray(region_rgba)
        self._queue.write_texture(
            {"texture": handle.texture, "origin": (rect.x(), rect.y(), 0)},
            data,
            {"bytes_per_row": rect.width() * 4, "rows_per_image": rect.height()},
            (rect.width(), rect.height(), 1),
        )
        self.display_mips.mark_dirty(
            str(handle.layer_id),
            handle.texture,
            (rect.x(), rect.y(), rect.x() + rect.width(), rect.y() + rect.height()),
        )
        return WgpuTextureUploadReport(
            layer_id=str(handle.layer_id),
            texture_version=texture_version,
            uploaded=True,
            partial=True,
        )

    def _upload_partial(
        self,
        handle: WgpuTextureHandle,
        rgba: np.ndarray,
        rect: QRect,
        texture_version: int,
    ) -> WgpuTextureUploadReport:
        x, y, width, height = rect.x(), rect.y(), rect.width(), rect.height()
        sub = np.ascontiguousarray(rgba[y : y + height, x : x + width])
        if is_sparse(handle):
            box = (x, y, width, height)
            return upload_rgba(self, handle, sub, box, texture_version, partial=True)
        self._queue.write_texture(
            {"texture": handle.texture, "origin": (x, y, 0)},
            sub,
            {"bytes_per_row": width * 4, "rows_per_image": height},
            (width, height, 1),
        )
        self.display_mips.mark_dirty(
            str(handle.layer_id), handle.texture, (x, y, x + width, y + height)
        )
        return WgpuTextureUploadReport(
            layer_id=str(handle.layer_id),
            texture_version=texture_version,
            uploaded=True,
            partial=True,
        )

    @staticmethod
    def _partial_upload_rect(
        dirty_rect: QRect | None,
        *,
        layer_offset: tuple[int, int],
        texture_size: tuple[int, int],
    ) -> QRect | None:
        if dirty_rect is None or dirty_rect.isEmpty():
            return None
        local = QRect(dirty_rect)
        local.translate(-layer_offset[0], -layer_offset[1])
        bounds = QRect(0, 0, texture_size[0], texture_size[1])
        clipped = local.intersected(bounds)
        if clipped.isEmpty():
            return None
        return clipped


@contextmanager
def _straight_rgba_view(image: QImage) -> Iterator[np.ndarray]:
    """Keep Qt storage alive until the GPU queue has taken its snapshot."""

    converted = image.convertToFormat(QImage.Format.Format_RGBA8888)
    width = converted.width()
    height = converted.height()
    row_bytes = converted.bytesPerLine()
    raw = np.frombuffer(converted.constBits(), dtype=np.uint8).reshape(height, row_bytes)
    yield raw[:, : width * 4].reshape(height, width, 4)


def qimage_to_straight_rgba(image: QImage) -> np.ndarray:
    """Copy a QImage into straight-alpha RGBA8 numpy storage."""

    with _straight_rgba_view(image) as rgba:
        return rgba.copy()
