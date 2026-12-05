"""Preserve PSD/PSB smart objects, native placements, and stored pixels."""

from __future__ import annotations

import math
from collections.abc import Iterable
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path
from struct import error as StructError
from typing import TYPE_CHECKING
from uuid import UUID

from psd_tools.constants import LinkedLayerType, Resource, Tag
from psd_tools.psd.filter_effects import FilterEffects
from psd_tools.psd.linked_layer import LinkedLayer, LinkedLayers
from psd_tools.psd.tagged_blocks import TYPES, TaggedBlock

from .psd_layer_effects import UsePsdMergedAppearance
from .psd_levels import _matches_srgb
from .psd_smart_object_filter_raster import (
    MAX_SMART_OBJECT_NATIVE_RASTER_BYTES,
    decode_native_smart_object_raster,
    encode_native_smart_object_raster,
    visible_smart_object_filter_raster,
)
from .psd_smart_object_link import (
    capture_smart_object_link,
    parse_smart_object_link,
    prepare_smart_object_link_for_export,
    smart_object_link_targets_path,
)
from .psd_smart_object_preview import MAX_SMART_OBJECT_BYTES, MAX_SMART_OBJECT_VALIDATION_PIXELS

if TYPE_CHECKING:
    from .psd_smart_object_preview import SmartObjectValidationBudget

MAX_SMART_OBJECT_TAG_BYTES = 64 * 1024
MAX_SMART_OBJECT_AUX_BYTES = 8 * 1024 * 1024
MAX_SMART_OBJECT_DOCUMENT_BYTES = 16 * 1024 * 1024
_CONFIG_TAGS = (Tag.SMART_OBJECT_LAYER_DATA1, Tag.SMART_OBJECT_LAYER_DATA2)
_PLACEMENT_TAGS = (Tag.PLACED_LAYER1, Tag.PLACED_LAYER2)
_SMART_FILTER_COMPANION_TAGS = (Tag.FILTER_EFFECTS1, Tag.FILTER_EFFECTS2, Tag.FILTER_EFFECTS3)
_SMART_FILTER_LAYER_CONTEXT_TAGS = (
    Tag.LAYER_ID,
    Tag.BLEND_CLIPPING_ELEMENTS,
    Tag.BLEND_INTERIOR_ELEMENTS,
    Tag.KNOCKOUT_SETTING,
    Tag.PROTECTED_SETTING,
    Tag.SHEET_COLOR_SETTING,
    Tag.METADATA_SETTING,
)
_ORDINARY_TAGS = (*_CONFIG_TAGS, *_PLACEMENT_TAGS, Tag.REFERENCE_POINT)
_ALLOWED_TAGS = (*_ORDINARY_TAGS, *_SMART_FILTER_COMPANION_TAGS, *_SMART_FILTER_LAYER_CONTEXT_TAGS)
_GLOBAL_AUXILIARY_TAGS = (*_SMART_FILTER_COMPANION_TAGS, Tag.FILTER_MASK)
SMART_OBJECT_AUX_TAGS = frozenset(tag.value for tag in _GLOBAL_AUXILIARY_TAGS)
_EXPORT_ERROR = "PSD export cannot preserve this Smart Object."
_INVALID_DATA = (
    AttributeError,
    AssertionError,
    IndexError,
    KeyError,
    NotImplementedError,
    OSError,
    OverflowError,
    RecursionError,
    StructError,
    TypeError,
    ValueError,
)


class _NativeSmartFilterEffects(FilterEffects):
    """Keep native record padding and extensions alongside the typed data."""

    _native_payload: bytes | None = None

    @classmethod
    def frombytes(cls, data, *args, **kwargs):
        result = cls()
        if len(data) <= MAX_SMART_OBJECT_AUX_BYTES:
            with suppress(_INVALID_DATA):
                result = super().frombytes(data, *args, **kwargs)
        result._native_payload = data
        return result

    def write(self, fp, **kwargs) -> int:
        if self._native_payload is not None:
            return fp.write(self._native_payload)
        return super().write(fp, **kwargs)


for _tag in _SMART_FILTER_COMPANION_TAGS:
    if TYPES.get(_tag) is FilterEffects:
        TYPES[_tag] = _NativeSmartFilterEffects


@dataclass(frozen=True, slots=True)
class PsdSmartObject:
    source_id: str
    contents: bytes
    tags: tuple[tuple[bytes, bytes], ...]
    source_name: str
    origin: tuple[int, int]
    size: tuple[int, int]
    link: bytes | None = None
    cache_size: tuple[int, int] | None = None
    global_tags: tuple[tuple[bytes, bytes], ...] = ()
    native_raster: bytes | None = None

    @property
    def raw_size(self) -> int:
        return (
            len(self.contents)
            + len(self.link or b"")
            + len(self.native_raster or b"")
            + sum(len(data) for _, data in (*self.tags, *self.global_tags))
        )

    @property
    def raster_size(self) -> tuple[int, int]:
        return self.size if self.cache_size is None else self.cache_size


def _valid_name(name: str) -> bool:
    return (
        0 < len(name) <= 255
        and name not in {".", ".."}
        and all(ord(char) >= 32 and char not in '/\\:<>|?*"' for char in name)
    )


def _valid_size(size: tuple[int, int]) -> bool:
    return (
        len(size) == 2
        and all(type(value) is int and value > 0 for value in size)
        and size[0] * size[1] <= MAX_SMART_OBJECT_VALIDATION_PIXELS
    )


def _declared_size(config) -> tuple[int, int] | None:
    size = config.get(b"Sz  ")
    if size is None:
        return None
    width, height = (size[key].value for key in (b"Wdth", b"Hght"))
    dimensions = (int(width), int(height))
    if dimensions != (width, height) or not _valid_size(dimensions):
        raise ValueError(_EXPORT_ERROR)
    return dimensions


def _finite_quad(values) -> bool:
    return len(values) == 8 and all(math.isfinite(value) for value in values)


def _block_payload(block: TaggedBlock) -> bytes:
    return block.data if isinstance(block.data, bytes) else block.data.tobytes()


def _filter_records(payload: bytes) -> tuple[bytes, dict[str, bytes]]:
    version = payload[:4]
    if int.from_bytes(version, "big") not in (1, 2, 3) or len(version) != 4:
        raise ValueError(_EXPORT_ERROR)
    records = {}
    offset = 4
    while offset < len(payload):
        size = int.from_bytes(payload[offset : offset + 8], "big")
        start, end = offset + 8, offset + 8 + size
        padded_end = end + (-size % 4)
        if size <= 0 or padded_end > len(payload):
            raise ValueError(_EXPORT_ERROR)
        name_end = start + 1 + payload[start]
        if name_end + 12 > end:
            raise ValueError(_EXPORT_ERROR)
        uid = payload[start + 1 : name_end].decode("ascii")
        data_size = int.from_bytes(payload[name_end + 4 : name_end + 12], "big")
        if not uid or uid in records or not 24 <= data_size <= end - name_end - 12:
            raise ValueError(_EXPORT_ERROR)
        records[uid] = payload[offset:padded_end]
        offset = padded_end
    return version, records


def _tag_sizes_fit(tags: tuple[tuple[bytes, bytes], ...]) -> bool:
    placement = sum(len(raw) for tag, raw in tags if tag not in SMART_OBJECT_AUX_TAGS)
    auxiliary = sum(len(raw) for tag, raw in tags if tag in SMART_OBJECT_AUX_TAGS)
    return placement <= MAX_SMART_OBJECT_TAG_BYTES and auxiliary <= MAX_SMART_OBJECT_AUX_BYTES


def _decode_blocks(tags, allowed) -> dict[Tag, TaggedBlock]:
    blocks = {}
    for name, raw in tags:
        tag = Tag(name)
        if tag not in allowed or tag in blocks or raw[4:8] != name:
            raise ValueError(_EXPORT_ERROR)
        block = TaggedBlock.frombytes(raw)
        if block is None or block.key != tag or block.tobytes() != raw:
            raise ValueError(_EXPORT_ERROR)
        blocks[tag] = block
    return blocks


def _has_custom_filter_mask(layer) -> bool:
    if layer.kind == "smartobject":
        with suppress(_INVALID_DATA):
            filters = layer.smart_object._config.data.get(b"filterFX")
            return (
                filters is not None
                and getattr(filters.get(b"filterMaskEnable"), "value", True)
                and not getattr(filters.get(b"filterMaskExtendWithWhite"), "value", True)
            )
    return False


def _valid_placement(blocks: dict[Tag, TaggedBlock], obj: PsdSmartObject) -> bool:
    configs = [blocks[tag].data for tag in _CONFIG_TAGS if tag in blocks]
    placements = [blocks[tag].data for tag in _PLACEMENT_TAGS if tag in blocks]
    if len(configs) != 1 or len(placements) > 1:
        return False
    config = configs[0].data
    declared_size = _declared_size(config)
    if (
        config[b"Idnt"].value.strip("\0") != obj.source_id
        or (getattr(config.get(b"linked"), "value", False) and obj.link is None)
        or (declared_size is not None and declared_size != obj.size)
        or (obj.link is not None and declared_size is None)
    ):
        return False
    if not _finite_quad(tuple(value.value for value in config[b"Trnf"])):
        return False
    non_affine = config.get(b"nonAffineTransform")
    if non_affine is not None and not _finite_quad(tuple(value.value for value in non_affine)):
        return False
    if placements:
        placement = placements[0]
        if placement.uuid.decode("macroman") != obj.source_id or not _finite_quad(
            placement.transform
        ):
            return False
    ref = blocks.get(Tag.REFERENCE_POINT)
    return ref is None or all(math.isfinite(value) for value in ref.data)


def _validated_placement_tags(obj: PsdSmartObject) -> dict[Tag, TaggedBlock]:
    if (
        str(UUID(obj.source_id)) != obj.source_id.lower()
        or not _valid_name(obj.source_name)
        or not 1 <= len(obj.tags) <= len(_ALLOWED_TAGS)
        or len(obj.global_tags) > len(_GLOBAL_AUXILIARY_TAGS)
        or not _tag_sizes_fit((*obj.tags, *obj.global_tags))
        or len(obj.origin) != 2
        or not all(type(value) is int for value in obj.origin)
        or not _valid_size(obj.size)
        or not _valid_size(obj.raster_size)
        or len(obj.native_raster or b"") > MAX_SMART_OBJECT_NATIVE_RASTER_BYTES
    ):
        raise ValueError(_EXPORT_ERROR)
    blocks = _decode_blocks(obj.tags, _ALLOWED_TAGS)
    if not _valid_placement(blocks, obj):
        raise ValueError(_EXPORT_ERROR)
    if (
        not obj.global_tags
        and not any(tag in blocks for tag in _SMART_FILTER_COMPANION_TAGS)
        and any(tag in blocks for tag in _SMART_FILTER_LAYER_CONTEXT_TAGS)
    ):
        raise ValueError(_EXPORT_ERROR)
    for tag in _SMART_FILTER_COMPANION_TAGS:
        if tag in blocks:
            _filter_records(_block_payload(blocks[tag]))
    _validated_global_tags(obj, blocks)
    return blocks


def _validated_global_tags(obj, layers):
    if not obj.global_tags:
        return {}
    config = next(layers[tag].data.data for tag in _CONFIG_TAGS if tag in layers)
    placed_id = config[b"placed"].value.strip("\0")
    globals_ = _decode_blocks(obj.global_tags, _GLOBAL_AUXILIARY_TAGS)
    for tag, block in globals_.items():
        if tag in _SMART_FILTER_COMPANION_TAGS:
            _, records = _filter_records(_block_payload(block))
            if set(records) != {placed_id}:
                raise ValueError(_EXPORT_ERROR)
        elif len(_block_payload(block)) != 12:
            raise ValueError(_EXPORT_ERROR)
    return globals_


def validate_psd_smart_object(obj: PsdSmartObject) -> dict[Tag, TaggedBlock]:
    """Validate detached content and native records before export."""
    from .psd_smart_object_preview import open_smart_object_contents  # noqa: PLC0415

    try:
        blocks = _validated_placement_tags(obj)
        if obj.link is not None:
            if obj.contents:
                raise ValueError(_EXPORT_ERROR)
            parse_smart_object_link(obj.link, obj.source_id)
        elif open_smart_object_contents(obj.contents).size != obj.size:
            raise ValueError(_EXPORT_ERROR)
        return blocks
    except _INVALID_DATA as error:
        raise ValueError(_EXPORT_ERROR) from error


class PsdSmartObjectReader:
    """Validate shared contents once per document and retain each native placement."""

    def __init__(self, budget: SmartObjectValidationBudget, depth: int, max_bytes: int) -> None:
        self._budget = budget
        self._depth = depth
        self._remaining_bytes = max_bytes
        self._validated_sizes: dict[bytes, tuple[int, int] | None] = {}
        self._global_filters: dict[Tag, tuple[bytes, dict[str, bytes]]] | None = None

    def read(self, layer, path: Path, rgba):
        raster_size = rgba.shape[1], rgba.shape[0]
        obj = self._read_placement(layer, path, raster_size)
        if _has_custom_filter_mask(layer) and (
            obj is None or not any(name != Tag.FILTER_MASK.value for name, _ in obj.global_tags)
        ):
            raise UsePsdMergedAppearance("The PSD Smart Filter mask needs the stored composite")
        if obj is None:
            return None, rgba
        try:
            visible = visible_smart_object_filter_raster(rgba, obj)
        except ValueError as error:
            raise UsePsdMergedAppearance(
                "The PSD Smart Filter mask needs the stored composite"
            ) from error
        if visible is not rgba:
            try:
                obj = replace(obj, native_raster=encode_native_smart_object_raster(rgba))
            except ValueError:
                return None, visible
        if obj.raw_size > self._remaining_bytes:
            return None, visible
        self._remaining_bytes -= obj.raw_size
        return obj, visible

    def _read_placement(
        self, layer, path: Path, raster_size: tuple[int, int]
    ) -> PsdSmartObject | None:
        if (
            layer.kind != "smartobject"
            or layer.clipping
            or layer.has_mask()
            or layer.has_vector_mask()
            or layer.has_effects()
            or (layer.width, layer.height) != raster_size
        ):
            return None
        try:
            obj = self._read_source(layer, path, raster_size)
            if obj is None or obj.raw_size > self._remaining_bytes:
                return None
            _validated_placement_tags(obj)
            return obj
        except _INVALID_DATA:
            return None

    def _read_source(
        self, layer, path: Path, raster_size: tuple[int, int]
    ) -> PsdSmartObject | None:
        source = layer.smart_object
        if not _matches_srgb(layer._psd.image_resources.get_data(Resource.ICC_PROFILE)):
            return None
        global_tags = self._read_global_filter_tags(layer, source._config.data)
        layer_blocks = layer.tagged_blocks
        if global_tags or any(tag in layer_blocks for tag in _SMART_FILTER_COMPANION_TAGS):
            # Photoshop loads filter cache records against ordered layer context.
            keys = (tag for tag in layer_blocks if tag in _ALLOWED_TAGS)
        else:
            keys = (tag for tag in _ORDINARY_TAGS if tag in layer_blocks)
        tags = tuple((bytes(tag), layer_blocks[tag].tobytes()) for tag in keys)
        tag_bytes = sum(len(data) for _, data in (*tags, *global_tags))
        remaining = self._remaining_bytes - tag_bytes
        if not _tag_sizes_fit((*tags, *global_tags)) or remaining <= 0:
            return None
        contents, link = b"", None
        if source.kind == "external":
            size = _declared_size(source._config.data)
            link = capture_smart_object_link(source._data, source.unique_id)
        elif (
            source.kind == "data"
            and source.is_psd()
            and 0 < source.filesize <= min(MAX_SMART_OBJECT_BYTES, remaining)
        ):
            contents = source.data
            if contents not in self._validated_sizes:
                self._validated_sizes[contents] = _editable_contents_size(
                    path, contents, self._budget, self._depth + 1
                )
            size = self._validated_sizes[contents]
        else:
            return None
        if size is None:
            return None
        return PsdSmartObject(
            source.unique_id,
            contents,
            tags,
            source.filename,
            (layer.left, layer.top),
            size,
            link=link,
            cache_size=raster_size if raster_size != size else None,
            global_tags=global_tags,
        )

    def _read_global_filter_tags(self, layer, config) -> tuple[tuple[bytes, bytes], ...]:
        placed = config.get(b"placed")
        globals_ = layer._psd.tagged_blocks
        if placed is None or globals_ is None:
            return ()
        if self._global_filters is None:
            self._global_filters = {
                tag: _filter_records(_block_payload(globals_[tag]))
                for tag in _SMART_FILTER_COMPANION_TAGS
                if tag in globals_
                and len(_block_payload(globals_[tag])) <= MAX_SMART_OBJECT_DOCUMENT_BYTES
            }
        placed_id = placed.value.strip("\0")
        tags = [
            (tag.value, TaggedBlock(key=tag, data=version + records[placed_id]).tobytes())
            for tag, (version, records) in self._global_filters.items()
            if placed_id in records
        ]
        if tags and Tag.FILTER_MASK in globals_:
            old_mask = globals_[Tag.FILTER_MASK]
            tags.append((Tag.FILTER_MASK.value, old_mask.tobytes()))
        return tuple(tags)


def _editable_contents_size(
    path: Path, contents: bytes, budget: SmartObjectValidationBudget, depth: int
) -> tuple[int, int] | None:
    from .psd_smart_object_preview import (  # noqa: PLC0415
        open_smart_object_contents,
        validate_smart_object_layers,
    )

    try:
        psd = open_smart_object_contents(contents, validation_budget=budget, depth=depth)
        validate_smart_object_layers(path, psd, validation_budget=budget, depth=depth)
        return psd.size
    except _INVALID_DATA:
        return None


class PsdSmartObjectWriter:
    """Collect the embedded payloads and attach the individual placement records."""

    def __init__(self) -> None:
        self._objects: dict[str, PsdSmartObject] = {}
        self._filtered_objects: list[PsdSmartObject] = []
        self._native_rasters = []
        self._raw_size = 0

    def attach(self, layer, node) -> None:
        obj = node.smart_object
        if obj is None:
            return
        if (
            node.group
            or node.clipping
            or node.mask is not None
            or node.styles
            or node.shape is not None
            or node.text is not None
            or node.levels is not None
            or node.image is None
            or node.offset != obj.origin
            or node.image.shape != (obj.raster_size[1], obj.raster_size[0], 4)
        ):
            raise ValueError("PSD export cannot preserve this Smart Object placement.")
        self._raw_size += obj.raw_size
        if self._raw_size > MAX_SMART_OBJECT_DOCUMENT_BYTES:
            raise ValueError("PSD Smart Objects exceed the export budget.")
        prior = self._objects.setdefault(obj.source_id, obj)
        if prior.contents != obj.contents or prior.link != obj.link:
            raise ValueError("PSD Smart Objects with the same ID have different contents.")
        for tag, block in validate_psd_smart_object(obj).items():
            if tag in _SMART_FILTER_COMPANION_TAGS:
                block.signature = b"8B64" if layer._psd.version == 2 else b"8BIM"
            layer.tagged_blocks[tag] = block
        if obj.global_tags:
            self._filtered_objects.append(obj)
        if obj.native_raster is not None:
            self._native_rasters.append((layer, obj))

    def write_native_rasters(self, version: int) -> None:
        for layer, obj in self._native_rasters:
            rgba = decode_native_smart_object_raster(obj.native_raster, obj.raster_size)
            width, height = obj.raster_size
            for info, channel in zip(layer._record.channel_info, layer._channels, strict=True):
                band = 3 if info.id == -1 else int(info.id)
                channel.set_data(rgba[:, :, band].tobytes(), width, height, 8, version)
                info.length = len(channel.data) + 2

    def write_links(self, psd, path: Path) -> None:
        embedded, external = [], []
        for obj in self._objects.values():
            if obj.link is not None:
                record = prepare_smart_object_link_for_export(obj.link, obj.source_id)
                if smart_object_link_targets_path(record, path):
                    raise ValueError("PSD export would overwrite a linked Smart Object.")
                external.append(record)
            else:
                embedded.append(
                    LinkedLayer(
                        kind=LinkedLayerType.DATA,
                        version=2,
                        uuid=obj.source_id,
                        filename=obj.source_name + "\0",
                        filetype=b"8BPB" if obj.contents[4:6] == b"\x00\x02" else b"8BPS",
                        creator=b"8BIM",
                        data=obj.contents,
                    )
                )
        if embedded:
            psd.tagged_blocks.set_data(Tag.LINKED_LAYER2, LinkedLayers(embedded))
        if external:
            psd.tagged_blocks.set_data(Tag.LINKED_LAYER_EXTERNAL, LinkedLayers(external))
            if psd.version == 2:
                # Photoshop requires the 64-bit marker for this PSB block.
                psd.tagged_blocks[Tag.LINKED_LAYER_EXTERNAL].signature = b"8B64"
        write_smart_object_auxiliary_tags(psd, self._filtered_objects)


def write_smart_object_auxiliary_tags(psd, objects: Iterable[PsdSmartObject]) -> None:
    """Combine the individual Smart Filter records into native document blocks."""
    filters: dict[Tag, tuple[bytes, dict[str, bytes]]] = {}
    filter_mask = None
    for obj in objects:
        blocks = _decode_blocks(obj.global_tags, _GLOBAL_AUXILIARY_TAGS)
        for tag, block in blocks.items():
            payload = _block_payload(block)
            if tag == Tag.FILTER_MASK:
                if filter_mask is not None and filter_mask != payload:
                    raise ValueError("PSD export cannot combine different Smart Filter masks.")
                filter_mask = payload
                continue
            version, records = _filter_records(payload)
            previous_version, previous_records = filters.setdefault(tag, (version, {}))
            if version != previous_version:
                raise ValueError("PSD export cannot combine different Smart Filter data versions.")
            for uid, raw in records.items():
                if previous_records.setdefault(uid, raw) != raw:
                    raise ValueError("PSD export has conflicting records for a Smart Filter.")
    signature = b"8B64" if psd.version == 2 else b"8BIM"
    for tag, (version, records) in filters.items():
        data = version + b"".join(records.values())
        psd.tagged_blocks[tag] = TaggedBlock(signature=signature, key=tag, data=data)
    if filter_mask is not None:
        tag = Tag.FILTER_MASK
        psd.tagged_blocks[tag] = TaggedBlock(signature=signature, key=tag, data=filter_mask)


def refresh_smart_object_auxiliary_tags(
    obj: PsdSmartObject, psd, layer
) -> tuple[tuple[bytes, bytes], ...]:
    """Take the refreshed pre-filter channels without changing the original mask."""
    if not obj.global_tags:
        return ()
    placed_id = layer.smart_object._config.data[b"placed"].value.strip("\0")
    result = []
    for tag, block in _decode_blocks(obj.global_tags, _GLOBAL_AUXILIARY_TAGS).items():
        if tag == Tag.FILTER_MASK:
            result.append((tag.value, block.tobytes()))
            continue
        previous_payload = _block_payload(block)
        filters = FilterEffects.frombytes(previous_payload)
        if filters.tobytes() != previous_payload:
            raise ValueError("PSD Smart Filter data cannot be safely refreshed.")
        (previous,) = filters
        version, records = _filter_records(_block_payload(psd.tagged_blocks[tag]))
        (updated,) = FilterEffects.frombytes(version + records[placed_id])
        previous.rectangle = updated.rectangle
        previous.depth = updated.depth
        previous.max_channels = updated.max_channels
        previous.channels = updated.channels
        result.append((tag.value, TaggedBlock(key=tag, data=filters.tobytes()).tobytes()))
    return tuple(result)
