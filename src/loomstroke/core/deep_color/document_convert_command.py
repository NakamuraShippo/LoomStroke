"""Convert every page of a document between 8 and 16 bits a channel (Rust engine Step 5-7a).

One entry of the book history, like the CMYK conversion: Undo puts every page back. Live
layers keep their identity, so each page keeps its own history; an Undo or Redo puts back
the very same 16-bit pixels, which the 16-bit edits recorded after it expect.

8 to 16 bits: each premultiplied 8-bit value times 257, so the display copy, made back with
(v + 128) // 257, stays as it was to the pixel. 16 to 8 bits: the straight values as
Photoshop 27.5 converts them with "Use Dither" off (measured 2026-12-16).
"""

from __future__ import annotations

from collections.abc import Iterator
from copy import copy
from typing import Any

import numpy as np
from numpy.typing import NDArray
from PySide6.QtGui import QImage

from loomstroke.core.document_snapshot_builder import DocumentSnapshotBuilder
from loomstroke.core.fill.flood_fill import photoshop_8bit
from loomstroke.core.page_history_memory import estimate_layer_snapshot_bytes
from loomstroke.engine.pixel_format import PixelFormat

from .buffer import DeepColorBuffer
from .document_convert_check import DeepColorConversionRefused, unconvertible_layers
from .edit_guard import is_deep_color_document, replacing_document, view_only_refused
from .pixels import DeepColorPixels

_WORKING_MEMORY = 2 * 1024 * 1024 * 1024
_PREMULTIPLIED = QImage.Format.Format_ARGB32_Premultiplied


def straight_8bit(premultiplied: NDArray[np.uint16]) -> NDArray[np.uint8]:
    """Premultiplied RGBA16 as the straight RGBA8 that Photoshop makes of it."""
    alpha = premultiplied[..., 3:].astype(np.uint32)
    colour = premultiplied[..., :3].astype(np.uint32)
    straight = np.where(alpha > 0, (colour * 65535 + alpha // 2) // np.maximum(alpha, 1), 0)
    values = np.concatenate([np.minimum(straight, 65535), alpha], axis=2)
    return photoshop_8bit(values)


def _premultiplied_rgba16(image: QImage) -> NDArray[np.uint16]:
    """The premultiplied 8-bit image as RGBA16, each value times 257."""
    if image.format() != _PREMULTIPLIED:
        image = image.convertToFormat(_PREMULTIPLIED)
    rows = np.frombuffer(image.constBits(), np.uint8).reshape(image.height(), -1)
    bgra = rows[:, : image.width() * 4].reshape(image.height(), image.width(), 4)
    return bgra[..., [2, 1, 0, 3]].astype(np.uint16) * 257


def _walk(snapshots: list[Any]) -> Iterator[Any]:
    for snapshot in snapshots:
        yield snapshot
        yield from _walk(snapshot.children)


class DeepColorDocumentConvertCommand:
    label_key = "document.convert_bit_depth"

    def __init__(self, bits: int) -> None:
        if bits not in (8, 16):
            raise ValueError("A document is converted to 8 or 16 bits")
        self.bits = bits
        self.before: dict[str, list[Any]] | None = None
        self.after: dict[str, list[Any]] | None = None
        self.affected_page_ids: tuple[str, ...] = ()
        self._sources: dict[tuple[str, str], Any] = {}
        self._live_before: dict[str, tuple[QImage, DeepColorPixels | None]] = {}
        self._live_after: dict[str, tuple[QImage, DeepColorPixels | None]] = {}
        self._active_page_id = ""
        self._prepared_token: Any = None

    @staticmethod
    def _token(pages: Any) -> Any:
        canvas = pages._canvas
        return (
            pages.get_active_page_id(),
            tuple(
                (page.id, id(pages._find_page_state(page.id).page.layers))
                for page in pages.list_pages()
            ),
            tuple(
                (layer.id, layer.texture_version, id(layer.image), id(layer.deep_color))
                for layer in canvas._flatten_layers()
            ),
            canvas._width,
            canvas._height,
        )

    def prepare(self, pages: Any) -> bool:
        """Capture the pages on the UI thread; raise `DeepColorConversionRefused` if refused."""
        canvas = pages._canvas
        if canvas._in_transaction:
            return False
        if view_only_refused(canvas, "Bit Depth Conversion"):
            raise DeepColorConversionRefused("A 32-bit document is for viewing only")
        if is_deep_color_document(canvas) == (self.bits == 16):
            raise DeepColorConversionRefused(f"The document is already {self.bits}-bit")
        active = pages.get_active_page_id()
        before = {}
        for summary in pages.list_pages():
            if summary.id == active:
                before[summary.id] = DocumentSnapshotBuilder.capture_canvas_layers(canvas)
                continue
            page = pages.get_page_snapshot(summary.id)
            if page is None:
                raise ValueError("A page could not be loaded")
            before[summary.id] = page.layers
        size = (canvas._width, canvas._height)
        if self.bits == 16:
            issues = unconvertible_layers(before.values(), size)
            if issues:
                raise DeepColorConversionRefused("Some layers cannot be 16-bit", issues)
        rasters = [
            (identifier, snapshot)
            for identifier, layers in before.items()
            for snapshot in _walk(layers)
            if snapshot.layer_type == "raster"
            and (self.bits == 16 or snapshot.deep_color is not None)
        ]
        if sum(s.image.shape[0] * s.image.shape[1] * 20 for _, s in rasters) > _WORKING_MEMORY:
            raise ValueError("The conversion exceeds the document working-memory budget")
        live = {layer.id: layer for layer in canvas._flatten_layers()}
        self._sources, self._live_before = {}, {}
        for identifier, snapshot in rasters:
            layer = live.get(snapshot.id) if identifier == active else None
            if layer is not None:
                self._live_before[layer.id] = (QImage(layer.image), snapshot.deep_color)
            self._sources[(identifier, snapshot.id)] = (
                snapshot.deep_color
                if self.bits == 8
                else (QImage(layer.image) if layer is not None else snapshot.image)
            )
        self.before = before
        self._active_page_id = active
        self.affected_page_ids = tuple(before)
        self._prepared_token = self._token(pages)
        return bool(before)

    def prepare_pixels(self) -> None:
        """Make the converted pixels from the captured ones only; safe on a worker thread."""
        converted = {}
        for key, source in self._sources.items():
            converted[key] = self._convert(source)
        self._sources = {}
        assert self.before is not None
        self.after = {
            identifier: [self._converted(identifier, layer, converted) for layer in layers]
            for identifier, layers in self.before.items()
        }
        self._live_after = {}
        for snapshot in _walk(self.after[self._active_page_id]):
            if snapshot.id in self._live_before:
                image, pixels = converted[(self._active_page_id, snapshot.id)]
                if image is None:
                    image = QImage(self._live_before[snapshot.id][0])
                self._live_after[snapshot.id] = (image, pixels)

    def _convert(self, source: Any) -> tuple[QImage | None, DeepColorPixels | None]:
        if self.bits == 8:
            straight = straight_8bit(source.read(0, 0, source.width, source.height))
            return DocumentSnapshotBuilder.array_to_qimage_native_size(straight), None
        image = (
            source
            if isinstance(source, QImage)
            else DocumentSnapshotBuilder.array_to_qimage_native_size(source)
        )
        values = _premultiplied_rgba16(image)
        if not values[..., 3].any():
            return None, DeepColorPixels.transparent(
                PixelFormat.RGBA16, image.width(), image.height()
            )
        return None, DeepColorPixels.from_array(values)

    def _converted(self, identifier: str, snapshot: Any, converted: dict[Any, Any]) -> Any:
        result = copy(snapshot)
        result.children = [self._converted(identifier, c, converted) for c in snapshot.children]
        done = converted.get((identifier, snapshot.id))
        if done is not None:
            image, pixels = done
            result.deep_color = pixels
            if image is not None:
                result.image = DocumentSnapshotBuilder.qimage_to_array(image)
        return result

    def apply(self, pages: Any) -> bool:
        if pages._canvas._in_transaction:
            return False
        if self.before is None:
            if not self.prepare(pages):
                return False
            self.prepare_pixels()
        if self._prepared_token is not None and self._prepared_token != self._token(pages):
            raise ValueError("The document changed while preparing the conversion")
        result = self.after is not None and self._replace(pages, self.after, self._live_after)
        if result:
            self._prepared_token = None
        return result

    def revert(self, pages: Any) -> bool:
        return self.before is not None and self._replace(pages, self.before, self._live_before)

    def _replace(
        self, pages: Any, replacements: dict[str, list[Any]], live: dict[str, Any]
    ) -> bool:
        canvas = pages._canvas
        states = {identifier: pages._find_page_state(identifier) for identifier in replacements}
        if any(state is None for state in states.values()):
            return False
        current = {layer.id: layer for layer in canvas._flatten_layers()}
        if any(identifier not in current for identifier in live):
            raise ValueError("The layer tree changed while converting the document")
        with replacing_document(canvas):
            for identifier, (image, pixels) in live.items():
                layer = current[identifier]
                # A copy: an edit of the layer must not change the image kept here.
                layer.image = QImage(image)
                layer.deep_color = DeepColorBuffer(pixels) if pixels is not None else None
                layer.texture_version += 1
            for identifier, layers in replacements.items():
                states[identifier].page.layers = layers
                states[identifier].dirty = True
            canvas._invalidate_layer_cache()
        for identifier in replacements:
            pages._emit_page_dirty_changed(identifier, True)
        canvas._recompose()
        pages._emit_document_changed("document.color_mode")
        return True

    def estimated_retained_bytes(self, seen: set[int]) -> int:
        total = sum(
            estimate_layer_snapshot_bytes(layer, seen=seen)
            for group in (self.before or {}, self.after or {})
            for layers in group.values()
            for layer in layers
        )
        for image, _pixels in (*self._live_before.values(), *self._live_after.values()):
            if id(image) not in seen:
                seen.add(id(image))
                total += int(image.sizeInBytes())
        return total
