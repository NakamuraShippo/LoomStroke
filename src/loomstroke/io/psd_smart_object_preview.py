"""Validate embedded Photoshop documents and read their stored RGBA composite."""

from __future__ import annotations

import warnings
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np

from .psd_levels import _matches_srgb

if TYPE_CHECKING:
    from psd_tools import PSDImage

    from .psd_layer_node import PsdLayerNode

MAX_SMART_OBJECT_BYTES = 8 * 1024 * 1024
MAX_SMART_OBJECT_VALIDATION_BYTES = 32 * 1024 * 1024
MAX_SMART_OBJECT_VALIDATION_PIXELS = 128_000_000
MAX_SMART_OBJECT_VALIDATION_DEPTH = 4
_PSD_READ_ERRORS = (
    AssertionError,
    AttributeError,
    IndexError,
    KeyError,
    OSError,
    RecursionError,
    TypeError,
    ValueError,
)


@dataclass(slots=True)
class SmartObjectValidationBudget:
    """Account for validation work across the embedded document tree."""

    contents_bytes: int = 0
    decoded_pixels: int = 0

    def consume_contents(self, size: int, depth: int) -> None:
        if not 0 <= depth <= MAX_SMART_OBJECT_VALIDATION_DEPTH:
            raise ValueError("The Smart Object nesting exceeds the validation depth limit.")
        if self.contents_bytes + size > MAX_SMART_OBJECT_VALIDATION_BYTES:
            raise ValueError("The Smart Objects exceed the validation byte limit.")
        self.contents_bytes += size

    def consume_pixels(self, pixels: int) -> None:
        if self.decoded_pixels + pixels > MAX_SMART_OBJECT_VALIDATION_PIXELS:
            raise ValueError("The Smart Objects exceed the validation pixel limit.")
        self.decoded_pixels += pixels


def load_smart_object_replacement(path: Path, size: tuple[int, int]) -> tuple[bytes, np.ndarray]:
    """Load a PSD/PSB replacement and its Photoshop merged pixels."""
    from psd_tools import PSDDecompressionWarning  # noqa: PLC0415

    contents = _read_replacement_file(path)
    budget = SmartObjectValidationBudget()
    psd = open_smart_object_contents(contents, validation_budget=budget)
    if (psd.width, psd.height) != size:
        raise ValueError("The smart object replacement must have the same canvas size.")
    validate_smart_object_layers(path, psd, validation_budget=budget)
    if not psd.has_preview():
        raise ValueError("The smart object replacement has no stored merged image.")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", PSDDecompressionWarning)
            # topil reads ImageData directly and removes Photoshop's merged
            # white matte when the extra channel marks merged transparency.
            merged = psd.topil()
    except (*_PSD_READ_ERRORS, PSDDecompressionWarning) as error:
        raise ValueError("The smart object replacement has an invalid merged image.") from error
    if merged is None or merged.size != size:
        raise ValueError("The smart object replacement has an invalid merged image.")
    return contents, np.array(merged.convert("RGBA"), dtype=np.uint8)


def open_smart_object_contents(
    contents: bytes,
    *,
    validation_budget: SmartObjectValidationBudget | None = None,
    depth: int = 0,
) -> PSDImage:
    """Open bounded PSD bytes after validating their header and RGB profile."""
    from psd_tools import PSDImage  # noqa: PLC0415
    from psd_tools.constants import ColorMode, Resource  # noqa: PLC0415
    from psd_tools.psd.header import FileHeader  # noqa: PLC0415

    from .file_io import FileIO  # noqa: PLC0415

    if len(contents) > MAX_SMART_OBJECT_BYTES:
        raise ValueError("The smart object file size exceeds 8 MiB.")
    if validation_budget is not None:
        validation_budget.consume_contents(len(contents), depth)
    stream = BytesIO(contents)
    try:
        header = FileHeader.read(stream)
    except _PSD_READ_ERRORS as error:
        raise ValueError("The smart object contents must be a valid PSD or PSB file.") from error
    if header.color_mode is not ColorMode.RGB or header.depth != 8 or header.channels not in (3, 4):
        raise ValueError("The smart object contents must be an 8-bit RGB document.")
    if header.width * header.height > FileIO._MAX_IMPORTED_IMAGE_PIXELS:
        raise ValueError("The smart object canvas dimensions exceed the PSD import limit.")
    try:
        stream.seek(0)
        psd = PSDImage.open(stream)
    except _PSD_READ_ERRORS as error:
        raise ValueError("The smart object contents have an invalid PSD structure.") from error
    if not _matches_srgb(psd.image_resources.get_data(Resource.ICC_PROFILE)):
        raise ValueError("The smart object contents must have an sRGB-compatible color profile.")
    return psd


def validate_smart_object_layers(
    path: Path,
    psd: PSDImage,
    *,
    validation_budget: SmartObjectValidationBudget | None = None,
    depth: int = 0,
) -> None:
    """Require an editable hierarchy, including preserved Smart Object records."""
    from psd_tools import PSDDecompressionWarning  # noqa: PLC0415

    from .file_io import FileIO  # noqa: PLC0415
    from .psd_document_reader import PsdDocumentReader  # noqa: PLC0415

    budget = validation_budget if validation_budget is not None else SmartObjectValidationBudget()
    _validate_layer_records(psd, PsdDocumentReader.MAX_DEPTH, PsdDocumentReader.MAX_LAYERS)
    budget.consume_pixels(_validation_pixel_count(psd, FileIO._MAX_IMPORTED_IMAGE_PIXELS))

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", PSDDecompressionWarning)
            document = PsdDocumentReader(
                smart_object_budget=budget, smart_object_depth=depth
            ).read_opened(path, psd)
    except (*_PSD_READ_ERRORS, PSDDecompressionWarning) as error:
        raise ValueError(
            "The smart object contents include an invalid or unsupported layer."
        ) from error
    if not _contains_editable_layers(psd, document.layers):
        raise ValueError("The smart object contents must include editable layers.")


def _validation_pixel_count(psd: PSDImage, max_image_pixels: int) -> int:
    canvas_pixels = psd.width * psd.height
    pixels = canvas_pixels
    for layer in psd.descendants():
        if layer.kind not in {"pixel", "group", "type", "shape", "levels", "smartobject"}:
            raise ValueError("The smart object contents include an unsupported layer.")
        group = layer.is_group()
        layer_pixels = 0 if group else max(1, layer.width) * max(1, layer.height)
        if layer_pixels > max_image_pixels:
            raise ValueError("A smart object layer exceeds the PSD import limit.")
        pixels += layer_pixels
        mask = layer.mask
        if mask is not None:
            mask_pixels = mask.width * mask.height
            if min(mask.size) < 0 or mask_pixels > max_image_pixels:
                raise ValueError("A smart object mask exceeds the PSD import limit.")
            pixels += mask_pixels + (
                canvas_pixels if group or layer.kind == "shape" else layer_pixels
            )
    return pixels


def _read_replacement_file(path: Path) -> bytes:
    try:
        if not path.is_file():
            raise ValueError("The smart object replacement must be a regular file.")
        with path.open("rb") as stream:
            return stream.read(MAX_SMART_OBJECT_BYTES + 1)
    except OSError as error:
        raise ValueError("The smart object replacement could not be read.") from error


def _validate_layer_records(psd: PSDImage, max_depth: int, max_layers: int) -> None:
    from psd_tools.constants import SectionDivider, Tag  # noqa: PLC0415

    info = psd._record._get_layer_info()
    if info is None or not info.layer_records:
        raise ValueError("The smart object contents must include editable layers.")
    count = len(info.layer_records)
    invalid = "The smart object contents have an invalid PSD layer hierarchy."
    if abs(info.layer_count) != count or len(info.channel_image_data) != count:
        raise ValueError(invalid)
    depth = 0
    real_layers = 0
    for record in info.layer_records:
        divider = record.tagged_blocks.get_data(
            Tag.NESTED_SECTION_DIVIDER_SETTING,
            record.tagged_blocks.get_data(Tag.SECTION_DIVIDER_SETTING),
        )
        kind = divider.kind if divider is not None else SectionDivider.OTHER
        if kind is SectionDivider.BOUNDING_SECTION_DIVIDER:
            depth += 1
            if depth > max_depth:
                raise ValueError(invalid)
            continue
        real_layers += 1
        if kind in (SectionDivider.OPEN_FOLDER, SectionDivider.CLOSED_FOLDER):
            depth -= 1
            if depth < 0:
                raise ValueError(invalid)
    if depth != 0 or real_layers > max_layers:
        raise ValueError(invalid)


def _contains_editable_layers(layers: Any, nodes: tuple[PsdLayerNode, ...]) -> bool:
    editable = False
    for layer, node in zip(layers, nodes, strict=True):
        empty_pixel = layer.kind == "pixel" and layer.size == (0, 0) and not layer.has_pixels()
        if (
            (node.warnings and not empty_pixel)
            or (layer.kind == "type" and node.text is None)
            or (layer.kind == "shape" and node.shape is None)
            or (layer.kind == "smartobject" and node.smart_object is None)
        ):
            raise ValueError("The smart object contents include an unsupported layer.")
        if node.group:
            editable = _contains_editable_layers(layer, node.children) or editable
        elif layer.kind != "levels":
            editable = True
    return editable
