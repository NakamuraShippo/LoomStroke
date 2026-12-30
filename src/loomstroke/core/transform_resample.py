"""Choose the backend that resamples a committed transform.

A GPU backend registered by a canvas runs first; it serializes its own calls, so worker
threads may use it too. Otherwise the native kernel runs, and without the extension the
NumPy definition runs for small results. ``None`` tells the caller to keep its bilinear
sampling. A ``ResampleSession`` resamples several maps of one source, such as the row
bands of a mesh, and keeps the source on the GPU between them.
"""

from __future__ import annotations

import logging
import threading
from types import TracebackType
from typing import Any, Protocol

import numpy as np
from numpy.typing import NDArray

from .paint_media.native import native_kernel
from .transform_resample_kernel import (
    MAX_SCALE,
    MIN_COVERAGE,
    RES,
    ResampleKernel,
    kernel_radius,
    kernel_table,
)
from .transform_resample_reference import (
    GridMap,
    Homography,
    ResampleSource,
    resample_grid,
    resample_homography,
)

_LOGGER = logging.getLogger(__name__)

Resampled = tuple[NDArray[np.uint8], NDArray[np.uint8]]


class GpuSession(Protocol):
    def __call__(self, mapping: Homography | GridMap) -> Resampled | None: ...

    def close(self) -> None: ...


class GpuResampler(Protocol):
    def open(self, source: ResampleSource, kernel: ResampleKernel) -> GpuSession | None: ...


# Without the native kernel, larger results keep the bilinear sampling instead of
# blocking for the minutes that NumPy needs.
REFERENCE_PIXEL_LIMIT = 512 * 512

_gpu_lock = threading.Lock()
# Canvases that offer their device, most recent last.
_gpu_resamplers: list[GpuResampler] = []


def add_gpu_resampler(resampler: GpuResampler) -> None:
    """Offer a canvas device; the most recently added one is used."""
    with _gpu_lock:
        _gpu_resamplers.append(resampler)


def remove_gpu_resampler(resampler: GpuResampler) -> None:
    with _gpu_lock:
        if resampler in _gpu_resamplers:
            _gpu_resamplers.remove(resampler)


def gpu_resampler() -> GpuResampler | None:
    with _gpu_lock:
        return _gpu_resamplers[-1] if _gpu_resamplers else None


def prepare_gpu_resampling(kernel: ResampleKernel) -> None:
    """Let the device get ready for a commit with ``kernel`` while the user drags.

    Without this, the first high-quality commit of a session also waits for the GPU
    backend to build its compute pipeline. The result does not change.
    """
    if kernel is ResampleKernel.BILINEAR:
        return
    prepare = getattr(gpu_resampler(), "prepare", None)
    if callable(prepare):
        prepare()


def _native(source: ResampleSource, kernel: ResampleKernel, mapping: Any) -> Resampled | None:
    name = "resample_homography" if isinstance(mapping, Homography) else "resample_grid"
    function = native_kernel(name)
    if function is None:
        return None
    image = np.ascontiguousarray(source.image, dtype=np.uint8)
    mask = np.ascontiguousarray(source.mask, dtype=np.uint8)
    filter_args = (
        kernel_table(kernel),
        float(kernel_radius(kernel)),
        float(RES),
        float(MAX_SCALE),
        float(MIN_COVERAGE),
        bool(source.binary),
        bool(source.periodic_x),
        bool(source.periodic_y),
    )
    if isinstance(mapping, Homography):
        matrix = np.asarray(mapping.matrix, dtype=np.float64)
        result: Resampled | None = function(
            image, mask, *filter_args, matrix, int(mapping.width), int(mapping.height)
        )
        return result
    x, y, width, height = mapping.window
    result = function(
        image,
        mask,
        *filter_args,
        np.ascontiguousarray(mapping.map_x, dtype=np.float32),
        np.ascontiguousarray(mapping.map_y, dtype=np.float32),
        np.ascontiguousarray(mapping.inside, dtype=bool),
        int(x),
        int(y),
        int(width),
        int(height),
    )
    return result


def _destination_pixels(mapping: Homography | GridMap) -> int:
    if isinstance(mapping, Homography):
        return mapping.width * mapping.height
    return mapping.window[2] * mapping.window[3]


def _reference(source: ResampleSource, kernel: ResampleKernel, mapping: Any) -> Resampled | None:
    if _destination_pixels(mapping) > REFERENCE_PIXEL_LIMIT:
        _LOGGER.info("No native resampling kernel; keeping bilinear sampling")
        return None
    if isinstance(mapping, Homography):
        return resample_homography(source, kernel, mapping)
    return resample_grid(source, kernel, mapping)


class ResampleSession:
    """Resample maps of one source; call it with each map and close it afterwards."""

    def __init__(self, source: ResampleSource, kernel: ResampleKernel) -> None:
        self._source = source
        self._kernel = kernel
        self._gpu: GpuSession | None = None
        # Opened lazily, once: a session without a device or after a failure stays on the CPU.
        self._gpu_tried = False

    def __enter__(self) -> ResampleSession:
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        gpu, self._gpu = self._gpu, None
        if gpu is not None:
            try:
                gpu.close()
            except Exception:  # noqa: BLE001 - releasing a lost device must not fail the commit
                _LOGGER.warning("Could not release a GPU resampling source", exc_info=True)

    def __call__(self, mapping: Homography | GridMap) -> Resampled | None:
        """Return the destination color and selection, or None to keep bilinear sampling."""
        source, kernel = self._source, self._kernel
        if kernel is ResampleKernel.BILINEAR or source.mask.size == 0:
            return None
        if _destination_pixels(mapping) <= 0:
            return None
        result = self._on_gpu(mapping)
        if result is None:
            result = _native(source, kernel, mapping)
        if result is None:
            result = _reference(source, kernel, mapping)
        return result

    def _on_gpu(self, mapping: Homography | GridMap) -> Resampled | None:
        try:
            if not self._gpu_tried:
                self._gpu_tried = True
                backend = gpu_resampler()
                self._gpu = backend.open(self._source, self._kernel) if backend else None
            return self._gpu(mapping) if self._gpu is not None else None
        except Exception:  # noqa: BLE001 - a failing device must not lose the commit
            _LOGGER.warning("GPU resampling failed; using the CPU", exc_info=True)
            self.close()
            return None


def resample(
    source: ResampleSource, kernel: ResampleKernel, mapping: Homography | GridMap
) -> Resampled | None:
    """Return the destination color and selection, or None to keep bilinear sampling."""
    with ResampleSession(source, kernel) as session:
        return session(mapping)
