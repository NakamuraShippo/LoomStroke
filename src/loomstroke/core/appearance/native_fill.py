"""Apply a CMYK fill layer and its appearance definition as one history edit."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from typing import Any

import numpy as np
from PySide6.QtCore import QRect
from PySide6.QtGui import QImage

from ..channels.channel_pixel_policy import ChannelPixelPolicy
from ..command_types import Command
from ..commands_layer_lookup import find_layer
from ..layer_creation_history import CreatedLayerHistory
from ..native_cmyk.affine import document_rect, placement
from ..native_cmyk.buffer import NativeCmykBuffer
from ..native_cmyk.color_transform import CmykColorTransform
from ..native_cmyk.pixels import NativeCmykPixels
from .appearance_codec import AppearanceLayerMetadataCodec
from .fill_renderer import FillRenderer
from .fill_spec import FillSpec


def native_fill_reference(canvas: Any) -> NativeCmykBuffer | None:
    flatten = getattr(canvas, "_flatten_layers", None)
    layers = flatten() if callable(flatten) else getattr(canvas, "_layers", ())
    return next(
        (layer.native_cmyk for layer in layers if getattr(layer, "native_cmyk", None) is not None),
        None,
    )


@dataclass(frozen=True)
class _FillState:
    pixels: NativeCmykPixels
    image: QImage
    metadata: dict[str, Any] | None

    @property
    def retained_bytes(self) -> int:
        return self.pixels.inks.nbytes + self.pixels.alpha.nbytes + self.image.sizeInBytes()


class NativeFillLayerCommand(Command):
    """Prepare a complete raster before replacing a fill or attaching a new layer."""

    def __init__(
        self, renderer: FillRenderer, fill: FillSpec, *, name: str = "", layer_id: str | None = None
    ) -> None:
        super().__init__()
        self._renderer = renderer
        self._fill = fill
        self._name = name
        self.layer_id = layer_id
        self._created = CreatedLayerHistory() if layer_id is None else None
        self._before: _FillState | None = None
        self._after: _FillState | None = None

    @property
    def retained_bytes(self) -> int:
        if self._created is not None:
            return self._created.retained_bytes
        return sum(
            state.retained_bytes for state in (self._before, self._after) if state is not None
        )

    def _prepare(self, canvas: Any, layer: Any | None, reference: NativeCmykBuffer) -> _FillState:
        width, height = canvas._width, canvas._height
        dtype = reference.inks.dtype
        if width * height * 5 * dtype.itemsize > NativeCmykPixels.MAX_DECODED_BYTES:
            raise ValueError("CMYK fill exceeds the decoded layer budget")
        rgba = self._renderer.render(self._fill, width, height)
        inks, alpha = CmykColorTransform.from_rgb(rgba, reference.profile)
        if dtype == np.uint16:
            inks, alpha = inks.astype(dtype) * 257, alpha.astype(dtype) * 257
        pixels = NativeCmykPixels(inks, alpha, reference.profile)
        image = ChannelPixelPolicy.image(pixels.preview(), straight=True)
        if image.isNull():
            raise MemoryError("Failed to allocate the CMYK fill preview")
        codec = AppearanceLayerMetadataCodec()
        metadata = dict(getattr(layer, "metadata", None) or {})
        metadata[codec.NAMESPACE] = deepcopy(codec.payload_with_fill(metadata, self._fill))
        return _FillState(pixels, image, metadata)

    def apply(self, canvas: Any) -> bool:
        if self._created is not None:
            if self._created.layer is None:
                reference = native_fill_reference(canvas)
                if reference is None:
                    return False
                state = self._prepare(canvas, None, reference)
                created = self._created.create(
                    canvas,
                    self._name,
                    "raster",
                    {
                        "native_cmyk": NativeCmykBuffer(state.pixels),
                        "image": state.image,
                        "metadata": state.metadata,
                    },
                )
            else:
                created = self._created.restore(canvas)
            if not created:
                return False
            layer = self._created.layer
            self.layer_id = layer.id
            self._executed = True
            self._notify(canvas, layer, layer.image.width(), layer.image.height())
            return True

        layer = find_layer(canvas, self.layer_id)
        if (
            layer is None
            or layer.layer_type != "raster"
            or layer.native_cmyk is None
            or layer.locked
        ):
            return False
        if self._after is None:
            self._before = _FillState(
                layer.native_cmyk.snapshot(), QImage(layer.image), deepcopy(layer.metadata)
            )
            self._after = self._prepare(canvas, layer, layer.native_cmyk)
        return self._replace(canvas, layer, self._after, executed=True)

    def revert(self, canvas: Any) -> bool:
        if not self._executed:
            return False
        if self._created is not None:
            if not self._created.remove(canvas):
                return False
            self._executed = False
            return True
        layer = find_layer(canvas, self.layer_id)
        if layer is None or self._before is None:
            return False
        return self._replace(canvas, layer, self._before, executed=False)

    def _replace(self, canvas: Any, layer: Any, state: _FillState, *, executed: bool) -> bool:
        width = max(layer.image.width(), state.image.width())
        height = max(layer.image.height(), state.image.height())
        native = NativeCmykBuffer(state.pixels)
        image = QImage(state.image)
        metadata = deepcopy(state.metadata)
        layer.native_cmyk, layer.image, layer.metadata = native, image, metadata
        layer.texture_version += 1
        canvas._invalidate_layer_cache()
        self._executed = executed
        self._notify(canvas, layer, width, height)
        return True

    @staticmethod
    def _notify(canvas: Any, layer: Any, width: int, height: int) -> None:
        affected = document_rect(QRect(0, 0, width, height), placement(layer))
        canvas._emit_layer_content_changed(layer, affected, {"command": "native_fill_layer"})
