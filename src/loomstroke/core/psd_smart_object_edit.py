"""Extract and replace layered Smart Object contents and all of their placements."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from threading import Event
from typing import Any

import numpy as np
from numpy.typing import NDArray
from PySide6.QtGui import QImage

from loomstroke.io.atomic_export_writer import write_atomically
from loomstroke.io.psd_document_reader import PsdDocumentReader
from loomstroke.io.psd_smart_object import MAX_SMART_OBJECT_DOCUMENT_BYTES, PsdSmartObject
from loomstroke.io.psd_smart_object_link import (
    local_smart_object_path,
    resolve_smart_object_link,
    retarget_smart_object_link,
)
from loomstroke.io.psd_smart_object_preview import load_smart_object_replacement
from loomstroke.io.psd_smart_object_transform import (
    render_smart_object_preview,
    smart_object_needs_photoshop,
)
from loomstroke.platform.photoshop_smart_object_renderer import (
    PhotoshopSmartObjectRenderError,
    render_with_photoshop,
)

from .command_types import LayerTransform
from .psd_smart_object_metadata import (
    encode_smart_object,
    get_smart_object,
    has_smart_object,
    smart_object_cache_matches,
    smart_object_raw_size,
    smart_object_source_id,
)
from .resource_refresh_command import _ImageAndMetadata, _ResourceRefreshCommand
from .resource_refresh_submit import _ResourceRefreshScope

__all__ = [
    "export_smart_object_contents",
    "get_smart_object",
    "has_smart_object",
    "replace_smart_object_contents",
    "replace_smart_object_contents_async",
    "smart_object_contents_suffix",
]


def smart_object_contents_suffix(smart_object: PsdSmartObject) -> str:
    if smart_object.link is not None:
        return ".psb" if smart_object.source_name.lower().endswith(".psb") else ".psd"
    return _contents_suffix(smart_object.contents)


def _contents_suffix(contents: bytes) -> str:
    return ".psb" if contents[4:6] == b"\x00\x02" else ".psd"


def export_smart_object_contents(
    smart_object: PsdSmartObject, path: Path, *, document_dir: Path | None = None
) -> None:
    contents = smart_object.contents
    if smart_object.link is not None:
        source = resolve_smart_object_link(smart_object.link, smart_object.source_id, document_dir)
        if source is None:
            raise ValueError("The linked Photoshop document is unavailable.")
        if path.resolve() == source.resolve() or (path.exists() and path.samefile(source)):
            raise ValueError("Choose a copy location other than the linked Photoshop document.")
        contents, _ = load_smart_object_replacement(source, smart_object.size)
    if path.suffix.lower() != _contents_suffix(contents):
        raise ValueError("Smart Object contents require the matching PSD or PSB extension")
    write_atomically(path, lambda temporary: temporary.write_bytes(contents))


def replace_smart_object_contents(
    canvas: Any, layer: Any, original_object: PsdSmartObject, path: Path
) -> bool:
    captured = _capture_replacement(canvas, layer, original_object, path)
    if captured is None:
        return False
    scope, request = captured
    return _commit_replacement(scope, request, request.render())


async def replace_smart_object_contents_async(
    canvas: Any,
    layer: Any,
    original_object: PsdSmartObject,
    path: Path,
    *,
    cancelled: Event | None = None,
) -> bool:
    captured = _capture_replacement(canvas, layer, original_object, path)
    if captured is None:
        return False
    scope, request = captured
    cancellation = cancelled if cancelled is not None else Event()
    try:
        rendered = await asyncio.to_thread(request.render, cancellation)
    except asyncio.CancelledError:
        cancellation.set()
        raise
    return not cancellation.is_set() and _commit_replacement(scope, request, rendered)


def _capture_replacement(
    canvas: Any, layer: Any, original_object: PsdSmartObject, path: Path
) -> tuple[_ResourceRefreshScope, _ReplacementRequest] | None:
    layers = tuple(canvas._flatten_layers())
    if not smart_object_cache_matches(layer, original_object) or any(
        getattr(candidate, "native_cmyk", None) is not None for candidate in layers
    ):
        return None
    consumers = tuple(
        candidate
        for candidate in layers
        if smart_object_source_id(candidate) == original_object.source_id
    )
    scope = _ResourceRefreshScope(canvas, None, layers=consumers)
    objects = _matching_objects(consumers, layer, original_object)
    if objects is None or not any(candidate is layer for candidate in consumers):
        return None
    prior_pixels = tuple(
        _copy_rgba(consumer.image) if smart_object_needs_photoshop(obj) else None
        for consumer, obj in zip(consumers, objects, strict=True)
    )
    request = _ReplacementRequest(
        path,
        canvas.get_canvas_size(),
        objects,
        prior_pixels,
        sum(smart_object_raw_size(candidate) for candidate in layers),
    )
    return scope, request


def _copy_rgba(image: QImage) -> NDArray[np.uint8]:
    rgba = image.convertToFormat(QImage.Format.Format_RGBA8888)
    return (
        np.frombuffer(rgba.constBits(), dtype=np.uint8)
        .reshape(rgba.height(), rgba.width(), 4)
        .copy()
    )


def _commit_replacement(
    scope: _ResourceRefreshScope,
    request: _ReplacementRequest,
    rendered: tuple[tuple[PsdSmartObject, NDArray], ...] | None,
) -> bool:
    if (
        rendered is None
        or not scope.matches()
        or scope.canvas.get_canvas_size() != request.canvas_size
        or not all(
            smart_object_cache_matches(layer, original)
            for layer, original in zip(scope.layers, request.placements, strict=True)
        )
    ):
        return False
    layers = tuple(scope.canvas._flatten_layers())
    source_id = request.placements[0].source_id
    if {id(layer) for layer in layers if smart_object_source_id(layer) == source_id} != {
        id(layer) for layer in scope.layers
    }:
        return False
    growth = request.growth(rendered)
    if (
        growth > 0
        and sum(smart_object_raw_size(layer) for layer in layers) + growth
        > MAX_SMART_OBJECT_DOCUMENT_BYTES
    ):
        return False
    replacements = tuple(
        _prepare_layer(layer, obj, rgba)
        for layer, (obj, rgba) in zip(scope.layers, rendered, strict=True)
    )
    return bool(
        scope.canvas.submit(
            _ResourceRefreshCommand(
                scope, None, None, "Replace Smart Object Contents", replacements=replacements
            )
        )
    )


@dataclass(frozen=True)
class _ReplacementRequest:
    """Detached input to the renderer. Canvas and QImage stay on the Qt thread."""

    path: Path
    canvas_size: tuple[int, int]
    placements: tuple[PsdSmartObject, ...]
    prior_pixels: tuple[NDArray[np.uint8] | None, ...]
    document_bytes: int

    def render(
        self, cancelled: Event | None = None
    ) -> tuple[tuple[PsdSmartObject, NDArray], ...] | None:
        if cancelled is not None and cancelled.is_set():
            return None
        original = self.placements[0]
        path = self.path
        if original.link is not None:
            linked_path = local_smart_object_path(path.absolute(), selected=True)
            if linked_path is None:
                return None
            path = linked_path
        contents, pixels = load_smart_object_replacement(path, original.size)
        if original.link is None and not self._fits(len(contents) - len(original.contents)):
            return None
        previews = self._render_placements(pixels, cancelled)
        if previews is None:
            return None
        source = _replacement_source(original, path, contents)
        updated = tuple(
            (
                replace(
                    obj, contents=source.contents, source_name=source.source_name, link=source.link
                ),
                rgba,
            )
            for obj, rgba in previews
        )
        growth = self.growth(updated)
        if growth > 0 and self.document_bytes + growth > MAX_SMART_OBJECT_DOCUMENT_BYTES:
            return None
        return updated

    def growth(self, rendered: tuple[tuple[PsdSmartObject, NDArray], ...]) -> int:
        return sum(
            new.raw_size - old.raw_size
            for (new, _), old in zip(rendered, self.placements, strict=True)
        )

    def _fits(self, growth_per_placement: int) -> bool:
        return growth_per_placement <= 0 or (
            self.document_bytes + growth_per_placement * len(self.placements)
            <= MAX_SMART_OBJECT_DOCUMENT_BYTES
        )

    def _render_placements(
        self, pixels: NDArray[np.uint8], cancelled: Event | None
    ) -> tuple[tuple[PsdSmartObject, NDArray[np.uint8]], ...] | None:
        previews = []
        remaining_pixels = PsdDocumentReader.MAX_PIXELS
        for obj, old in zip(self.placements, self.prior_pixels, strict=True):
            if cancelled is not None and cancelled.is_set():
                return None
            updated, rgba = _render_placement(obj, old, pixels, self.canvas_size, cancelled)
            remaining_pixels -= rgba.shape[0] * rgba.shape[1]
            if remaining_pixels < 0:
                raise ValueError(
                    "Updated Photoshop Smart Object previews exceed the import budget."
                )
            previews.append((updated, rgba))
        return tuple(previews)


def _render_placement(
    obj: PsdSmartObject,
    old: NDArray[np.uint8] | None,
    pixels: NDArray[np.uint8],
    canvas_size: tuple[int, int],
    cancelled: Event | None,
) -> tuple[PsdSmartObject, NDArray[np.uint8]]:
    if old is None:
        rgba, origin = render_smart_object_preview(obj, pixels)
        return _with_preview_geometry(obj, rgba, origin), rgba
    from loomstroke.io.psd_smart_object_native_preview import (  # noqa: PLC0415
        render_native_smart_object_preview,
    )

    try:
        runner = (
            partial(render_with_photoshop, cancelled=cancelled) if cancelled is not None else None
        )
        preview = render_native_smart_object_preview(
            obj, old, pixels, canvas_size=canvas_size, runner=runner
        )
    except PhotoshopSmartObjectRenderError:
        raise
    except (OSError, ValueError) as error:
        raise PhotoshopSmartObjectRenderError(str(error)) from error
    updated = replace(obj, global_tags=preview.global_tags, native_raster=preview.native_raster)
    return _with_preview_geometry(updated, preview.rgba, preview.origin), preview.rgba


def _with_preview_geometry(
    obj: PsdSmartObject, rgba: NDArray[np.uint8], origin: tuple[int, int]
) -> PsdSmartObject:
    size = (rgba.shape[1], rgba.shape[0])
    return replace(obj, origin=origin, cache_size=None if size == obj.size else size)


def _matching_objects(
    consumers: tuple[Any, ...], layer: Any, original: PsdSmartObject
) -> tuple[PsdSmartObject, ...] | None:
    objects = []
    for consumer in consumers:
        current = get_smart_object(consumer)
        if (
            current is None
            or (consumer is layer and current != original)
            or current.contents != original.contents
            or current.link != original.link
            or current.size != original.size
            or not smart_object_cache_matches(consumer, current)
        ):
            return None
        objects.append(current)
    return tuple(objects)


def _replacement_source(original: PsdSmartObject, path: Path, contents: bytes) -> PsdSmartObject:
    if original.link is not None:
        link = retarget_smart_object_link(original.link, original.source_id, path, contents)
        return replace(original, link=link, source_name=path.name)
    suffix = _contents_suffix(contents)
    stem, _, prior_suffix = original.source_name.rpartition(".")
    if not stem or prior_suffix.lower() not in {"psd", "psb"}:
        stem = original.source_name
    return replace(original, contents=contents, source_name=stem[:251] + suffix)


def _prepare_layer(layer: Any, obj: PsdSmartObject, rgba: NDArray) -> _ImageAndMetadata:
    height, width = rgba.shape[:2]
    image = QImage(rgba.data, width, height, width * 4, QImage.Format.Format_RGBA8888)
    image = image.convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
    if image.isNull():
        raise ValueError("Could not prepare the smart object preview.")
    origin = obj.origin
    placement = (
        (LayerTransform.translation(*origin), *origin)
        if origin != (layer.offset_x, layer.offset_y)
        else None
    )
    return _ImageAndMetadata(image, encode_smart_object(layer.metadata, obj, image), placement)
