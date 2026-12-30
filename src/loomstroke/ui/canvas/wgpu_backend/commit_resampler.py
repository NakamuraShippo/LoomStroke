"""Resample a committed transform with the canvas device.

A session uploads the source and its selection once and then resamples any number of
maps of it, such as the row bands of a mesh. Each destination is computed and read back
in square tiles so that no buffer exceeds the default binding limits. The next tile is
computed while the previous one is copied out, and the selection comes back four pixels to
a word. A per-pixel map is
uploaded per tile with a one-pixel border, which shapes the footprints at the tile edge as
the whole map would. Calls are serialized: a worker thread may resample while the
interface thread draws, and ``close`` waits for a running call and frees every open
session before the device goes.
"""

from __future__ import annotations

import logging
import threading
from collections import deque
from typing import Any

import numpy as np

from loomstroke.core.transform_resample_kernel import (
    MAX_SCALE,
    MIN_COVERAGE,
    RES,
    ResampleKernel,
    kernel_radius,
    kernel_table,
)
from loomstroke.core.transform_resample_reference import GridMap, Homography, ResampleSource

from .commit_resample_shader import COMMIT_RESAMPLE_WGSL, MAX_TAPS

_LOGGER = logging.getLogger(__name__)

TILE = 2048
_IN_FLIGHT = 2
_DEFAULT_TEXTURE_LIMIT = 8192


def _texture_limit(device: Any) -> int:
    limits = getattr(device, "limits", None) or {}
    for key in ("max_texture_dimension_2d", "max-texture-dimension-2d"):
        value = limits.get(key) if isinstance(limits, dict) else None
        if value:
            return int(value)
    return _DEFAULT_TEXTURE_LIMIT


def tile_homography(
    matrix: tuple[float, ...], origin: tuple[int, int]
) -> tuple[float, float, float, float, float, float, float, float, float]:
    """The map of tile-local pixels, scaled so that its last term is one where possible."""
    h0, h1, h2, h3, h4, h5, h6, h7, h8 = (float(value) for value in matrix)
    i0, j0 = float(origin[0]), float(origin[1])
    h2 = h0 * i0 + h1 * j0 + h2
    h5 = h3 * i0 + h4 * j0 + h5
    h8 = h6 * i0 + h7 * j0 + h8
    values = (h0, h1, h2, h3, h4, h5, h6, h7, h8)
    if h8 > 0.0 and np.isfinite(values).all():
        return tuple(value / h8 for value in values)  # type: ignore[return-value]
    return values


def _destroy(resources: list[Any]) -> None:
    for resource in resources:
        destroy = getattr(resource, "destroy", None)
        if callable(destroy):
            destroy()


def _collect(
    tile: tuple[int, int, int, int],
    owned: list[Any],
    color: np.ndarray,
    selection: np.ndarray,
) -> None:
    """Wait for one tile, copy it into place and free its resources."""
    left, top, width, height = tile
    region = np.s_[top : top + height, left : left + width]
    try:
        *_resources, color_copy, mask_copy, promises = owned
        for promise in promises:
            promise.sync_wait()
        rgba = np.frombuffer(color_copy.read_mapped(copy=False), dtype=np.uint8)
        color[region] = rgba.reshape(height, width, 4)
        alpha = np.frombuffer(mask_copy.read_mapped(copy=False), dtype=np.uint8)
        selection[region] = alpha[: width * height].reshape(height, width)
        color_copy.unmap()
        mask_copy.unmap()
    finally:
        _destroy(owned)


Resampled = tuple[np.ndarray, np.ndarray]


class _Session:
    """An uploaded source; call it with each map and close it when done."""

    def __init__(
        self,
        resampler: WgpuCommitResampler,
        source: ResampleSource,
        kernel: ResampleKernel,
        owned: list[Any],
    ) -> None:
        self.resampler = resampler
        self.source = source
        self.kernel = kernel
        self.owned = owned
        self.closed = False

    def __call__(self, mapping: Homography | GridMap) -> Resampled | None:
        return self.resampler._run(self, mapping)

    def close(self) -> None:
        self.resampler._close_session(self)

    def release(self) -> None:
        """Free the uploaded source; the resampler's lock is held."""
        if not self.closed:
            self.closed = True
            _destroy(self.owned)
            self.owned = []


class WgpuCommitResampler:
    """A ``transform_resample`` GPU backend bound to one device."""

    def __init__(self, bundle: Any) -> None:
        self._wgpu = bundle.wgpu
        self._device = bundle.device
        self._queue = bundle.queue
        self._lock = threading.Lock()
        self._closed = False
        self._layout: Any | None = None
        self._pipeline: Any | None = None
        self._preparing = False
        self._sessions: set[_Session] = set()

    def close(self) -> None:
        """Stop taking calls; returns once a running call has finished."""
        with self._lock:
            self._closed = True
            self._pipeline = self._layout = None
            for session in self._sessions:
                session.release()
            self._sessions.clear()

    def prepare(self) -> None:
        """Build the compute pipeline on a background thread, once.

        Building it takes about 140 ms on D3D12. A drag calls this, so that the first
        commit after it does not wait for the build. A commit that comes first builds it
        itself, as before; either way the same pipeline is used.
        """
        with self._lock:
            if self._closed or self._pipeline is not None or self._preparing:
                return
            self._preparing = True

        def build() -> None:
            with self._lock:
                try:
                    if not self._closed:
                        self._compute_pipeline()
                except Exception:  # noqa: BLE001 - the first commit builds it again
                    _LOGGER.debug("Could not prepare the commit pipeline", exc_info=True)

        threading.Thread(target=build, name="loomstroke-commit-pipeline", daemon=True).start()

    def open(self, source: ResampleSource, kernel: ResampleKernel) -> _Session | None:
        """Upload one source, or None for a source or kernel beyond this device."""
        height, width = source.mask.shape
        limit = _texture_limit(self._device)
        if width > limit or height > limit or 2 * kernel_radius(kernel) * MAX_SCALE + 2 > MAX_TAPS:
            return None
        with self._lock:
            if self._closed:
                return None
            formats = self._wgpu.TextureFormat
            owned: list[Any] = []
            try:
                owned.append(self._texture(source.image, formats.rgba8uint, 4))
                owned.append(self._texture(source.mask, formats.r8uint, 1))
                owned.append(
                    self._device.create_buffer_with_data(
                        data=kernel_table(kernel).tobytes(), usage=self._wgpu.BufferUsage.STORAGE
                    )
                )
            except BaseException:
                _destroy(owned)
                raise
            session = _Session(self, source, kernel, owned)
            self._sessions.add(session)
            return session

    def _run(self, session: _Session, mapping: Homography | GridMap) -> Resampled | None:
        with self._lock:
            if self._closed or session.closed:
                return None
            return self._resample(session, mapping)

    def _close_session(self, session: _Session) -> None:
        with self._lock:
            self._sessions.discard(session)
            session.release()

    # Pipeline ---------------------------------------------------------------

    def _bind_layout(self) -> Any:
        if self._layout is None:
            wgpu = self._wgpu
            stage = wgpu.ShaderStage.COMPUTE

            def texture(binding: int, sample_type: Any) -> dict[str, Any]:
                return {
                    "binding": binding,
                    "visibility": stage,
                    "texture": {"sample_type": sample_type, "view_dimension": "2d"},
                }

            def buffer(binding: int, kind: Any) -> dict[str, Any]:
                return {"binding": binding, "visibility": stage, "buffer": {"type": kind}}

            self._layout = self._device.create_bind_group_layout(
                entries=[
                    texture(0, wgpu.TextureSampleType.uint),
                    texture(1, wgpu.TextureSampleType.uint),
                    buffer(2, wgpu.BufferBindingType.read_only_storage),
                    texture(3, wgpu.TextureSampleType.unfilterable_float),
                    texture(4, wgpu.TextureSampleType.uint),
                    buffer(5, wgpu.BufferBindingType.storage),
                    buffer(6, wgpu.BufferBindingType.storage),
                    buffer(7, wgpu.BufferBindingType.uniform),
                ]
            )
        return self._layout

    def _compute_pipeline(self) -> Any:
        if self._pipeline is None:
            module = self._device.create_shader_module(code=COMMIT_RESAMPLE_WGSL)
            layout = self._device.create_pipeline_layout(bind_group_layouts=[self._bind_layout()])
            self._pipeline = self._device.create_compute_pipeline(
                layout=layout, compute={"module": module, "entry_point": "cs_main"}
            )
        return self._pipeline

    # Resources --------------------------------------------------------------

    def _texture(self, data: np.ndarray, texture_format: Any, texel_bytes: int) -> Any:
        height, width = data.shape[:2]
        texture = self._device.create_texture(
            size=(int(width), int(height), 1),
            usage=self._wgpu.TextureUsage.TEXTURE_BINDING | self._wgpu.TextureUsage.COPY_DST,
            format=texture_format,
        )
        self._queue.write_texture(
            {"texture": texture, "origin": (0, 0, 0)},
            np.ascontiguousarray(data),
            {"bytes_per_row": int(width * texel_bytes), "rows_per_image": int(height)},
            (int(width), int(height), 1),
        )
        return texture

    def _storage(self, size: int) -> Any:
        usage = self._wgpu.BufferUsage
        return self._device.create_buffer(size=int(size), usage=usage.STORAGE | usage.COPY_SRC)

    # Resampling -------------------------------------------------------------

    def _resample(self, session: _Session, mapping: Homography | GridMap) -> Resampled:
        if isinstance(mapping, GridMap):
            out_width, out_height = mapping.window[2], mapping.window[3]
        else:
            out_width, out_height = mapping.width, mapping.height
        source_texture, mask_texture, table_buffer = session.owned
        fixed = (source_texture.create_view(), mask_texture.create_view(), table_buffer)
        color = np.empty((out_height, out_width, 4), dtype=np.uint8)
        selection = np.empty((out_height, out_width), dtype=np.uint8)
        pending: deque[tuple[tuple[int, int, int, int], list[Any]]] = deque()
        try:
            for top in range(0, out_height, TILE):
                for left in range(0, out_width, TILE):
                    tile = (left, top, min(TILE, out_width - left), min(TILE, out_height - top))
                    tile_owned: list[Any] = []
                    pending.append((tile, tile_owned))
                    self._tile(session.source, session.kernel, mapping, tile, fixed, tile_owned)
                    if len(pending) >= _IN_FLIGHT:
                        _collect(*pending.popleft(), color, selection)
            while pending:
                _collect(*pending.popleft(), color, selection)
        finally:
            for _tile, tile_owned in pending:
                _destroy(tile_owned)
        return color, selection

    def _tile(  # noqa: PLR0913 - one dispatch takes the shared and the tile resources
        self,
        source: ResampleSource,
        kernel: ResampleKernel,
        mapping: Homography | GridMap,
        tile: tuple[int, int, int, int],
        fixed: tuple[Any, Any, Any],
        owned: list[Any],
    ) -> None:
        """Encode one tile and start mapping its results; ``owned`` ends with the two copies."""
        wgpu = self._wgpu
        left, top, tile_width, tile_height = tile
        height, width = source.mask.shape
        if isinstance(mapping, GridMap):
            matrix = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0)
            map_texture, inside_texture, grid_origin, grid_size = self._grid_tile(mapping, tile)
            owned += [map_texture, inside_texture]
            mode = 1
        else:
            matrix = tile_homography(mapping.matrix, (left, top))
            map_texture = self._texture(
                np.zeros((1, 1, 2), np.float32), wgpu.TextureFormat.rg32float, 8
            )
            inside_texture = self._texture(np.zeros((1, 1), np.uint8), wgpu.TextureFormat.r8uint, 1)
            owned += [map_texture, inside_texture]
            grid_origin, grid_size, mode = (0, 0), (1, 1), 0
        floats = np.array(
            [
                *matrix[:8],
                matrix[8],
                kernel_radius(kernel),
                RES,
                MAX_SCALE,
                MIN_COVERAGE,
                0.0,
                0.0,
                0.0,
            ],
            dtype=np.float32,
        )
        integers = np.array(
            [
                tile_width,
                tile_height,
                width,
                height,
                *grid_origin,
                *grid_size,
                mode,
                int(source.binary),
                int(source.periodic_x),
                int(source.periodic_y),
                len(kernel_table(kernel)),
                0,
                0,
                0,
            ],
            dtype=np.uint32,
        )
        uniform_data = floats.tobytes() + integers.tobytes()
        uniform = self._device.create_buffer_with_data(
            data=uniform_data, usage=wgpu.BufferUsage.UNIFORM
        )
        pixels = tile_width * tile_height
        color_bytes, mask_bytes = pixels * 4, (pixels + 3) // 4 * 4
        color_buffer = self._storage(color_bytes)
        mask_buffer = self._storage(mask_bytes)
        owned += [uniform, color_buffer, mask_buffer]
        source_view, mask_view, table_buffer = fixed
        bind_group = self._device.create_bind_group(
            layout=self._bind_layout(),
            entries=[
                {"binding": 0, "resource": source_view},
                {"binding": 1, "resource": mask_view},
                {"binding": 2, "resource": {"buffer": table_buffer}},
                {"binding": 3, "resource": map_texture.create_view()},
                {"binding": 4, "resource": inside_texture.create_view()},
                {"binding": 5, "resource": {"buffer": color_buffer}},
                {"binding": 6, "resource": {"buffer": mask_buffer}},
                {"binding": 7, "resource": {"buffer": uniform, "size": len(uniform_data)}},
            ],
        )
        encoder = self._device.create_command_encoder()
        compute_pass = encoder.begin_compute_pass()
        compute_pass.set_pipeline(self._compute_pipeline())
        compute_pass.set_bind_group(0, bind_group)
        compute_pass.dispatch_workgroups((tile_width + 7) // 8, (tile_height + 7) // 8, 1)
        compute_pass.end()
        usage = wgpu.BufferUsage.MAP_READ | wgpu.BufferUsage.COPY_DST
        copies = [
            self._device.create_buffer(size=size, usage=usage) for size in (color_bytes, mask_bytes)
        ]
        owned += copies
        encoder.copy_buffer_to_buffer(color_buffer, 0, copies[0], 0, color_bytes)
        encoder.copy_buffer_to_buffer(mask_buffer, 0, copies[1], 0, mask_bytes)
        self._queue.submit([encoder.finish()])
        owned.append([copy.map_async(wgpu.MapMode.READ) for copy in copies])

    def _grid_tile(
        self, mapping: GridMap, tile: tuple[int, int, int, int]
    ) -> tuple[Any, Any, tuple[int, int], tuple[int, int]]:
        left, top, tile_width, tile_height = tile
        rows, columns = mapping.map_x.shape
        x0, y0 = mapping.window[0] + left, mapping.window[1] + top
        ax0, ay0 = max(0, x0 - 1), max(0, y0 - 1)
        ax1, ay1 = min(columns, x0 + tile_width + 1), min(rows, y0 + tile_height + 1)
        region = np.s_[ay0:ay1, ax0:ax1]
        positions = np.stack((mapping.map_x[region], mapping.map_y[region]), axis=-1)
        inside = np.asarray(mapping.inside[region], dtype=np.uint8)
        formats = self._wgpu.TextureFormat
        return (
            self._texture(positions.astype(np.float32, copy=False), formats.rg32float, 8),
            self._texture(inside, formats.r8uint, 1),
            (x0 - ax0, y0 - ay0),
            (ax1 - ax0, ay1 - ay0),
        )
