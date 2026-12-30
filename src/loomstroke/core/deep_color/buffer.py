"""The live pixels of one deep colour layer, held by the engine."""

from __future__ import annotations

from .pixels import DeepColorPixels


class DeepColorBuffer:
    def __init__(self, pixels: DeepColorPixels) -> None:
        self.pixel_format = pixels.pixel_format
        self.width = pixels.width
        self.height = pixels.height
        self.tiles = pixels.layer()

    @property
    def mode_id(self) -> str:
        return self.snapshot().mode_id

    def snapshot(self) -> DeepColorPixels:
        return DeepColorPixels(self.pixel_format, self.width, self.height, self.tiles.snapshot())

    def copy(self) -> DeepColorBuffer:
        return DeepColorBuffer(self.snapshot())
