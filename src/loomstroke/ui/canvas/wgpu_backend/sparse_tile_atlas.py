"""Sparse tiles for display layer textures: a shared atlas plus per-layer tables.

Most raster layers of a page are empty or cover only part of it, yet a dense
layer texture costs ``width * height * 4`` bytes (1 GiB for a 16384 square).
A sparse layer instead keeps only its non-empty 256 x 256 tiles, in slots of
one atlas shared by every sparse layer of a compositor, and a small page table
(``r32uint``, one texel per tile) that holds ``slot + 1`` or 0 for an empty
tile. This is the indirection of sparse virtual texturing (Barrett 2008).

Every read is a ``textureLoad`` of one texel through the table, never a
hardware-filtered sample of the atlas, so tiles need no border texels and an
empty tile reads exactly as transparent black, as the zero-initialized dense
texture did.

Slot lifetime follows the frame: ``queue.write_texture`` reaches the queue
before the frame's command buffer, so a slot freed during a frame could be
rewritten while a draw recorded earlier in that frame still reads it. Freed
slots therefore wait in quarantine until the compositor has submitted the
frame (``flush``). Growing the atlas copies it into a larger texture with a
separate submit; the old texture stays alive for the draws already recorded
and is destroyed at the same point.
"""

from __future__ import annotations

from typing import Any

import numpy as np

SPARSE_TILE = 256
ATLAS_SIDE = 4096
ATLAS_TILES_PER_ROW = ATLAS_SIDE // SPARSE_TILE
TILES_PER_ATLAS_LAYER = ATLAS_TILES_PER_ROW * ATLAS_TILES_PER_ROW
_MAX_ATLAS_LAYERS = 2048
# D3D12 refuses any texture of 2**32 bytes or more (E_OUTOFMEMORY with
# gigabytes of VRAM free, whatever its shape or format; Vulkan accepts it):
# keep each atlas texture below 4 GiB; layers past it stay dense.
_MAX_ATLAS_BYTES = 2**32 - 1
# Bytes of one texel in each atlas format. 16-bit documents keep their layers
# in a separate ``rgba16float`` atlas (``deep_texture_upload``).
TEXEL_BYTES = {"rgba8unorm": 4, "rgba16float": 8}


class SparseAtlasFull(RuntimeError):
    """The atlas cannot grow further; the layer must stay dense."""


def sparse_texel_wgsl(atlas_binding: int, table_binding: int) -> str:
    """WGSL declaring the atlas/table bindings and ``sparse_texel``."""

    return f"""
@group(0) @binding({atlas_binding}) var sparse_atlas: texture_2d_array<f32>;
@group(0) @binding({table_binding}) var sparse_table: texture_2d<u32>;

// Texel ``p`` (inside the layer) of a sparse layer: straight alpha, like a
// dense layer texture; a tile without a slot is transparent black.
fn sparse_texel(p: vec2<i32>) -> vec4<f32> {{
    let entry = textureLoad(sparse_table, p / {SPARSE_TILE}, 0).r;
    if (entry == 0u) {{
        return vec4<f32>(0.0);
    }}
    let slot = i32(entry - 1u);
    let index = slot % {TILES_PER_ATLAS_LAYER};
    let origin = vec2<i32>(index % {ATLAS_TILES_PER_ROW}, index / {ATLAS_TILES_PER_ROW});
    return textureLoad(
        sparse_atlas, origin * {SPARSE_TILE} + p % {SPARSE_TILE}, slot / {TILES_PER_ATLAS_LAYER}, 0
    );
}}
"""


def slot_origin(slot: int) -> tuple[int, int, int]:
    """Atlas texel origin and array layer of ``slot``."""

    layer, index = divmod(int(slot), TILES_PER_ATLAS_LAYER)
    row, column = divmod(index, ATLAS_TILES_PER_ROW)
    return column * SPARSE_TILE, row * SPARSE_TILE, layer


class WgpuSparseTileAtlas:
    """Shared 2D-array texture holding 256 x 256 tile slots (``rgba8unorm`` by default)."""

    def __init__(self, bundle: Any, *, texture_format: str = "rgba8unorm") -> None:
        self._wgpu = bundle.wgpu
        self._device = bundle.device
        self._queue = bundle.queue
        self.texture_format = texture_format
        self.texel_bytes = TEXEL_BYTES[texture_format]
        limits = getattr(self._device, "limits", {}) or {}
        self.max_layers = min(
            _MAX_ATLAS_LAYERS,
            int(limits.get("max-texture-array-layers", 256)),
            _MAX_ATLAS_BYTES // (ATLAS_SIDE * ATLAS_SIDE * self.texel_bytes),
        )
        self.texture: Any | None = None
        self.view: Any | None = None
        self.layers = 0
        self._next = 0
        self._free: list[int] = []
        self._quarantine: list[int] = []
        self._retired: list[Any] = []
        self._zeros: np.ndarray | None = None
        self.growths = 0

    @property
    def used_slots(self) -> int:
        return self._next - len(self._free) - len(self._quarantine)

    def estimated_bytes(self) -> int:
        return self.layers * ATLAS_SIDE * ATLAS_SIDE * self.texel_bytes

    def reserve(self, count: int) -> None:
        """Grow once for ``count`` more slots instead of once per slot.

        Past ``max_layers`` it grows to the limit, so the layers that fit share
        one generation and ``allocate`` refuses the rest.
        """

        spare = len(self._free) + self.layers * TILES_PER_ATLAS_LAYER - self._next
        if count > spare:
            needed = -(-(self._next + count - len(self._free)) // TILES_PER_ATLAS_LAYER)
            if self.layers < self.max_layers:
                self._grow(min(needed, self.max_layers))

    def allocate(self) -> int:
        if self._free:
            return self._free.pop()
        if self._next >= self.layers * TILES_PER_ATLAS_LAYER:
            self._grow(self._next // TILES_PER_ATLAS_LAYER + 1)
        slot = self._next
        self._next += 1
        return slot

    def free(self, slots: Any) -> None:
        self._quarantine.extend(int(slot) for slot in slots)

    def flush(self) -> None:
        """The frame that may still read freed slots or a grown-out atlas is submitted."""

        self._free.extend(self._quarantine)
        self._quarantine.clear()
        for texture in self._retired:
            if hasattr(texture, "destroy"):
                texture.destroy()
        self._retired.clear()

    def write(
        self,
        slot: int,
        data: np.ndarray,
        *,
        x: int = 0,
        y: int = 0,
        offset: int = 0,
        bytes_per_row: int | None = None,
        size: tuple[int, int] | None = None,
    ) -> None:
        """Write ``size`` texels of ``data`` at ``(x, y)`` inside ``slot``.

        ``offset`` and ``bytes_per_row`` read a tile out of a wider band without
        copying it.
        """

        origin_x, origin_y, layer = slot_origin(slot)
        width, height = size if size is not None else (data.shape[1], data.shape[0])
        self._queue.write_texture(
            {"texture": self.texture, "origin": (origin_x + x, origin_y + y, layer)},
            data,
            {
                "offset": int(offset),
                "bytes_per_row": int(bytes_per_row or data.shape[1] * self.texel_bytes),
                "rows_per_image": int(height),
            },
            (int(width), int(height), 1),
        )

    def clear(self, slot: int) -> None:
        if self._zeros is None:
            self._zeros = np.zeros((SPARSE_TILE, SPARSE_TILE, self.texel_bytes), np.uint8)
        self.write(slot, self._zeros)

    def release(self) -> None:
        self.flush()
        if self.texture is not None and hasattr(self.texture, "destroy"):
            self.texture.destroy()
        self.texture = self.view = None
        self.layers = self._next = 0
        self._free.clear()

    def _grow(self, needed: int) -> None:
        if needed > self.max_layers:
            raise SparseAtlasFull(f"sparse atlas needs {needed} layers > {self.max_layers}")
        # Grow by a quarter: every growth copies the atlas, and slack is VRAM.
        layers = min(self.max_layers, max(needed, -(-self.layers * 5 // 4)))
        usage = self._wgpu.TextureUsage
        texture = self._device.create_texture(
            size=(ATLAS_SIDE, ATLAS_SIDE, layers),
            usage=usage.TEXTURE_BINDING | usage.COPY_DST | usage.COPY_SRC,
            format=(
                self._wgpu.TextureFormat.rgba8unorm
                if self.texture_format == "rgba8unorm"
                else self.texture_format
            ),
        )
        old = self.texture
        if old is not None:
            encoder = self._device.create_command_encoder()
            encoder.copy_texture_to_texture(
                {"texture": old, "origin": (0, 0, 0)},
                {"texture": texture, "origin": (0, 0, 0)},
                (ATLAS_SIDE, ATLAS_SIDE, self.layers),
            )
            self._queue.submit([encoder.finish()])
            self._retired.append(old)
        self.texture = texture
        self.view = texture.create_view(dimension="2d-array")
        self.layers = layers
        self.growths += 1


class SparseLayerTexture:
    """One layer's page table; stands in for the dense texture in its handle.

    ``destroy`` returns the layer's slots to the atlas, so every owner that
    drops a handle by destroying its texture also frees the tiles.
    """

    def __init__(self, atlas: WgpuSparseTileAtlas, bundle: Any, width: int, height: int) -> None:
        self.atlas = atlas
        self._queue = bundle.queue
        self.width, self.height = int(width), int(height)
        self.tiles_x = -(-self.width // SPARSE_TILE)
        self.tiles_y = -(-self.height // SPARSE_TILE)
        self.entries = np.zeros((self.tiles_y, self.tiles_x), np.uint32)
        wgpu = bundle.wgpu
        self.table = bundle.device.create_texture(
            size=(self.tiles_x, self.tiles_y, 1),
            usage=wgpu.TextureUsage.TEXTURE_BINDING | wgpu.TextureUsage.COPY_DST,
            format=wgpu.TextureFormat.r32uint,
        )
        self.table_view = self.table.create_view()
        self._table_dirty = True
        self.destroyed = False

    @property
    def resident(self) -> int:
        return int(np.count_nonzero(self.entries))

    def estimated_bytes(self) -> int:
        texel = self.atlas.texel_bytes
        return self.resident * SPARSE_TILE * SPARSE_TILE * texel + self.entries.nbytes

    def slot(self, tx: int, ty: int) -> int | None:
        entry = int(self.entries[ty, tx])
        return entry - 1 if entry else None

    def ensure(self, tx: int, ty: int, *, cleared: bool) -> int:
        """The tile's slot, allocating one; ``cleared`` zeroes a new slot first."""

        existing = self.slot(tx, ty)
        if existing is not None:
            return existing
        slot = self.atlas.allocate()
        if cleared:
            self.atlas.clear(slot)
        self.entries[ty, tx] = slot + 1
        self._table_dirty = True
        return slot

    def drop(self, tx: int, ty: int) -> None:
        slot = self.slot(tx, ty)
        if slot is not None:
            self.atlas.free((slot,))
            self.entries[ty, tx] = 0
            self._table_dirty = True

    def flush_table(self) -> None:
        if not self._table_dirty:
            return
        self._queue.write_texture(
            {"texture": self.table, "origin": (0, 0, 0)},
            np.ascontiguousarray(self.entries),
            {"bytes_per_row": self.tiles_x * 4, "rows_per_image": self.tiles_y},
            (self.tiles_x, self.tiles_y, 1),
        )
        self._table_dirty = False

    def destroy(self) -> None:
        if self.destroyed:
            return
        self.destroyed = True
        self.atlas.free(int(entry) - 1 for entry in self.entries.ravel() if entry)
        self.entries[:] = 0
        if hasattr(self.table, "destroy"):
            self.table.destroy()


def is_sparse(handle: Any) -> bool:
    return isinstance(getattr(handle, "texture", None), SparseLayerTexture)


class SparseStandIns:
    """1 x 1 views bound where a shader's dense or sparse inputs are unused."""

    def __init__(self, bundle: Any) -> None:
        self._wgpu = bundle.wgpu
        self._device = bundle.device
        self._views: dict[str, Any] = {}
        self._textures: list[Any] = []

    def _view(self, name: str, texture_format: Any, dimension: str) -> Any:
        if name not in self._views:
            texture = self._device.create_texture(
                size=(1, 1, 1),
                usage=self._wgpu.TextureUsage.TEXTURE_BINDING,
                format=texture_format,
            )
            self._textures.append(texture)
            self._views[name] = texture.create_view(dimension=dimension)
        return self._views[name]

    def color(self) -> Any:
        return self._view("color", self._wgpu.TextureFormat.rgba8unorm, "2d")

    def atlas(self) -> Any:
        return self._view("atlas", self._wgpu.TextureFormat.rgba8unorm, "2d-array")

    def table(self) -> Any:
        return self._view("table", self._wgpu.TextureFormat.r32uint, "2d")

    def sparse_views(self, source: Any) -> tuple[Any, Any]:
        """Atlas and table views for a draw whose source is ``source``."""

        texture = getattr(source, "texture", None)
        if isinstance(texture, SparseLayerTexture):
            # A layer with no tile yet may precede the first atlas allocation.
            return texture.atlas.view or self.atlas(), texture.table_view
        return self.atlas(), self.table()


__all__ = (
    "ATLAS_SIDE",
    "SPARSE_TILE",
    "TEXEL_BYTES",
    "SparseAtlasFull",
    "SparseLayerTexture",
    "SparseStandIns",
    "WgpuSparseTileAtlas",
    "is_sparse",
    "slot_origin",
    "sparse_texel_wgsl",
)
