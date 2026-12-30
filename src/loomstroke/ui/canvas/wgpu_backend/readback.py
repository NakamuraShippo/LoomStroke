"""Readback helpers for wgpu offscreen textures."""

from __future__ import annotations

from typing import Any, cast

import numpy as np
from PySide6.QtCore import QRect

from loomstroke.gpu.readback import (
    GpuReadbackService,
)
from loomstroke.gpu.readback import align_bytes_per_row as _common_align_bytes_per_row

from .types import WgpuRenderTargetHandle


def align_bytes_per_row(value: int, alignment: int = 256) -> int:
    if alignment == 256:
        return _common_align_bytes_per_row(value)
    if value <= 0:
        return alignment
    return ((value + alignment - 1) // alignment) * alignment


class WgpuReadback:
    """Read an offscreen texture into RGBA bytes, with straight alpha by default."""

    def __init__(self, bundle: Any) -> None:
        self._bundle = bundle
        self._service = GpuReadbackService(bundle.queue)

    def read_rgba(
        self, target: WgpuRenderTargetHandle, *, premultiplied: bool = False
    ) -> np.ndarray:
        if getattr(target, "format", None) == "rgba16float":
            return self._read_float_as_bytes(target, premultiplied=premultiplied)
        return self._service.read_rgba(cast(Any, target), premultiplied=premultiplied)

    def _read_float_as_bytes(
        self, target: WgpuRenderTargetHandle, *, premultiplied: bool
    ) -> np.ndarray:
        """RGBA bytes of an ``rgba16float`` composite (16-bit documents, Step 5-8c).

        Straight alpha is taken from the float values, so faint colours are not
        first rounded to premultiplied bytes.
        """

        width, height = int(target.width), int(target.height)
        row = align_bytes_per_row(width * 8)
        raw = self._bundle.queue.read_texture(
            {"texture": target.texture, "origin": (0, 0, 0)},
            {"offset": 0, "bytes_per_row": row, "rows_per_image": height},
            (width, height, 1),
        )
        rows = np.frombuffer(raw, np.uint8).reshape(height, row)[:, : width * 8]
        values = rows.copy().view(np.float16).astype(np.float32).reshape(height, width, 4)
        values = np.clip(np.nan_to_num(values), 0.0, 1.0)
        if not premultiplied:
            alpha = values[..., 3:4]
            np.divide(values[..., :3], alpha, out=values[..., :3], where=alpha > 0)
            values[..., :3] = np.where(alpha > 0, np.minimum(values[..., :3], 1.0), 0.0)
        return np.ascontiguousarray(np.round(values * 255.0).astype(np.uint8))

    def read_rgba_region(
        self,
        target: WgpuRenderTargetHandle,
        rect: QRect,
    ) -> tuple[np.ndarray, QRect] | None:
        """Read a clipped texture region into straight-alpha RGBA bytes."""

        return self._service.read_rgba_region(cast(Any, target), rect)
