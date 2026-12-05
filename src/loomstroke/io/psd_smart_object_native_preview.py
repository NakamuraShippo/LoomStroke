"""Render a detached Smart Object cache through a single-layer Photoshop scratch PSD."""

from __future__ import annotations

import math
import os
import warnings
from collections.abc import Callable
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from struct import error as StructError
from tempfile import TemporaryDirectory

import numpy as np
from PIL import Image, ImageCms
from psd_tools import PSDDecompressionWarning, PSDImage
from psd_tools.api.layers import SmartObjectLayer
from psd_tools.constants import ColorMode, Compression, LinkedLayerType, Resource, Tag
from psd_tools.psd.descriptor import Alias, Descriptor
from psd_tools.psd.descriptor import List as DescriptorList
from psd_tools.psd.descriptor import Path as DescriptorPath
from psd_tools.psd.header import FileHeader
from psd_tools.psd.image_resources import ImageResource, ResoulutionInfo
from psd_tools.psd.linked_layer import LinkedLayer, LinkedLayers
from psd_tools.psd.tagged_blocks import TaggedBlock

from .psd_document_writer import PsdDocumentWriter
from .psd_levels import _matches_srgb
from .psd_smart_object import (
    _CONFIG_TAGS,
    PsdSmartObject,
    refresh_smart_object_auxiliary_tags,
    validate_psd_smart_object,
    write_smart_object_auxiliary_tags,
)
from .psd_smart_object_filter_raster import (
    decode_native_smart_object_raster,
    encode_native_smart_object_raster,
)
from .psd_smart_object_preview import _PSD_READ_ERRORS

_LAYER_NAME = "LoomStroke Smart Object Preview"
_LAYER_ID = 1
_PROXY_NAME = "source.psd"
_MAX_SCRATCH_PIXELS = 16_777_216
_MAX_PSD_DIMENSION = 30_000
_MAX_RESULT_BYTES = 256 * 1024 * 1024
_INVALID_RESULT = "Photoshop did not produce a valid Smart Object preview."
_UNSUPPORTED = "The Smart Object exceeds the Photoshop preview limits."
_FILE_BACKED_FILTER = "Photoshop preview cannot render a Smart Filter that references a file."


@dataclass(frozen=True, slots=True)
class NativeSmartObjectPreview:
    rgba: np.ndarray
    origin: tuple[int, int]
    native_raster: bytes | None = None
    global_tags: tuple[tuple[bytes, bytes], ...] = ()


@dataclass(frozen=True, slots=True)
class _ScratchSource:
    blocks: dict[Tag, TaggedBlock]
    resolution: float
    profile: bytes
    filtered: bool

    @property
    def layer_id(self) -> int:
        block = self.blocks.get(Tag.LAYER_ID)
        return _LAYER_ID if block is None else block.data.value


def render_native_smart_object_preview(
    obj: PsdSmartObject,
    old_rgba: np.ndarray,
    replacement_rgba: np.ndarray,
    *,
    canvas_size: tuple[int, int],
    runner: Callable[[Path, Path, Path], None] | None = None,
) -> NativeSmartObjectPreview:
    """Return Photoshop's new cached layer pixels and their original-document origin."""
    _check_size(canvas_size)
    _check_pixels(old_rgba, obj.raster_size)
    _check_pixels(replacement_rgba, obj.size)
    _check_origin(obj.origin)
    source = _scratch_source(obj)
    old_image = _old_cache_image(obj, old_rgba)

    if runner is None:
        from loomstroke.platform.photoshop_smart_object_renderer import (  # noqa: PLC0415
            render_with_photoshop,
        )

        runner = render_with_photoshop

    with TemporaryDirectory(prefix="loomstroke-ps-smart-object-") as directory:
        scratch = Path(directory)
        template = scratch / "input.psd"
        replacement = scratch / _PROXY_NAME
        result = scratch / "output.psd"
        _write_pixel_proxy(replacement, replacement_rgba, source.resolution, source.profile)
        _write_template(template, obj, old_image, canvas_size, source)
        runner(template, replacement, result)
        return _read_result(result, canvas_size, obj, source)


def _scratch_source(obj: PsdSmartObject) -> _ScratchSource:
    blocks = validate_psd_smart_object(obj)
    config_tag = next(tag for tag in _CONFIG_TAGS if tag in blocks)
    block = blocks[config_tag]
    config = block.data.data
    _check_placement(config)
    filter_settings = config.get(b"filterFX")
    _reject_file_backed_filters(filter_settings)
    resolution = float(getattr(config.get(b"Rslt"), "value", 72))
    if not math.isfinite(resolution) or not 1 <= resolution < 65_536:
        raise ValueError(_UNSUPPORTED)
    if config_tag == Tag.SMART_OBJECT_LAYER_DATA2:
        # Photoshop's external record stays in the real document. The scratch
        # instance uses an embedded, wholly local pixel proxy in its place.
        blocks.pop(config_tag)
        blocks[Tag.SMART_OBJECT_LAYER_DATA1] = block
        block.key = Tag.SMART_OBJECT_LAYER_DATA1
    config.pop(b"linked", None)
    profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    filtered = filter_settings is not None or bool(obj.global_tags)
    return _ScratchSource(blocks, resolution, profile, filtered)


def _reject_file_backed_filters(settings: Descriptor | None) -> None:
    pending = [settings]
    while pending:
        item = pending.pop()
        if isinstance(item, (Alias, DescriptorPath)):
            raise ValueError(_FILE_BACKED_FILTER)
        if isinstance(item, Descriptor):
            if item.classID == b"Dspl" or b"DspF" in item:
                raise ValueError(_FILE_BACKED_FILTER)
            pending.extend(item.values())
        elif isinstance(item, DescriptorList):
            pending.extend(item)


def _old_cache_image(obj: PsdSmartObject, rgba: np.ndarray) -> Image.Image:
    pixels = (
        rgba
        if obj.native_raster is None
        else decode_native_smart_object_raster(obj.native_raster, obj.raster_size)
    )
    return Image.fromarray(pixels)


def _check_size(size: tuple[int, int]) -> None:
    width, height = size
    if min(size) <= 0 or max(size) > _MAX_PSD_DIMENSION or width * height > _MAX_SCRATCH_PIXELS:
        raise ValueError(_UNSUPPORTED)


def _check_pixels(rgba: np.ndarray, size: tuple[int, int]) -> None:
    _check_size(size)
    width, height = size
    if rgba.dtype != np.uint8 or rgba.shape != (height, width, 4):
        raise ValueError("Invalid Smart Object preview pixels.")


def _check_origin(origin: tuple[int, int]) -> None:
    if any(abs(value) > 2 * _MAX_PSD_DIMENSION for value in origin):
        raise ValueError(_UNSUPPORTED)


def _check_placement(config) -> None:
    for key in (b"Trnf", b"nonAffineTransform"):
        values = config.get(key)
        if values is None:
            continue
        x, y = np.array([item.value for item in values]).reshape(4, 2).T
        _check_origin((x.min(), y.min()))
        _check_origin((x.max(), y.max()))
        _check_size((max(1, math.ceil(np.ptp(x))), max(1, math.ceil(np.ptp(y)))))


def _new_document(size: tuple[int, int], profile: bytes, resolution: float = 72) -> PSDImage:
    psd = PSDImage.new("RGBA", size, color=(255, 255, 255, 0), compression=Compression.RAW)
    ppi = round(resolution * 65_536)
    psd.image_resources[Resource.RESOLUTION_INFO] = ImageResource(
        key=Resource.RESOLUTION_INFO, data=ResoulutionInfo(ppi, 1, 1, ppi, 1, 1)
    )
    psd.image_resources[Resource.ICC_PROFILE] = ImageResource(
        key=Resource.ICC_PROFILE, data=profile
    )
    return psd


def _write_pixel_proxy(path: Path, rgba: np.ndarray, resolution: float, profile: bytes) -> None:
    height, width, _ = rgba.shape
    psd = _new_document((width, height), profile, resolution)
    psd.create_pixel_layer(Image.fromarray(rgba), name="Pixels", compression=Compression.RLE)
    psd._update_record()
    PsdDocumentWriter._set_merged_pixels(psd, rgba)
    psd.save(path)


def _write_template(
    path: Path,
    obj: PsdSmartObject,
    image: Image.Image,
    size: tuple[int, int],
    source: _ScratchSource,
) -> None:
    original = BytesIO()
    _new_document(obj.size, source.profile, source.resolution).save(original)
    psd = _new_document(size, source.profile)
    layer = psd.create_pixel_layer(
        image,
        name=_LAYER_NAME,
        left=obj.origin[0],
        top=obj.origin[1],
        compression=Compression.RLE,
    )
    layer.name = _LAYER_NAME
    layer.tagged_blocks.update(source.blocks)
    if Tag.LAYER_ID not in layer.tagged_blocks:
        layer.tagged_blocks.set_data(Tag.LAYER_ID, source.layer_id)
    psd._update_record()
    psd.tagged_blocks.set_data(
        Tag.LINKED_LAYER2,
        LinkedLayers(
            [
                LinkedLayer(
                    kind=LinkedLayerType.DATA,
                    version=2,
                    uuid=obj.source_id,
                    filename="Contents.psd\0",
                    filetype=b"8BPS",
                    creator=b"8BIM",
                    data=original.getvalue(),
                )
            ]
        ),
    )
    write_smart_object_auxiliary_tags(psd, (obj,))
    # Photoshop receives the original cache; the scratch canvas itself is blank.
    psd._record.layer_and_mask_information.layer_info.layer_count = -1
    psd._updated = False
    psd.save(path)


def _read_result(
    path: Path, canvas_size: tuple[int, int], obj: PsdSmartObject, source: _ScratchSource
) -> NativeSmartObjectPreview:
    if path.is_symlink() or not path.is_file():
        raise ValueError(_INVALID_RESULT)
    try:
        with warnings.catch_warnings(), path.open("rb") as stream:
            warnings.simplefilter("error", PSDDecompressionWarning)
            if os.fstat(stream.fileno()).st_size > _MAX_RESULT_BYTES:
                raise ValueError(_INVALID_RESULT)
            header = FileHeader.read(stream)
            if (
                header.version != 1
                or (header.width, header.height) != canvas_size
                or header.color_mode is not ColorMode.RGB
                or header.depth != 8
                or header.channels not in (3, 4)
            ):
                raise ValueError(_INVALID_RESULT)
            stream.seek(0)
            psd = PSDImage.open(stream)
            layer = _result_layer(psd, source.layer_id)
            image = layer.topil()
            if image is None or image.size != layer.size:
                raise ValueError(_INVALID_RESULT)
            image = image.convert("RGBA")
            if source.filtered:
                return _filtered_result(obj, psd, layer, image)
            return NativeSmartObjectPreview(np.array(image), (layer.left, layer.top))
    except (*_PSD_READ_ERRORS, PSDDecompressionWarning, StructError) as error:
        raise ValueError(_INVALID_RESULT) from error


def _result_layer(psd: PSDImage, layer_id: int) -> SmartObjectLayer:
    if len(psd) != 1 or not _matches_srgb(psd.image_resources.get_data(Resource.ICC_PROFILE)):
        raise ValueError(_INVALID_RESULT)
    layer = psd[0]
    if (
        not isinstance(layer, SmartObjectLayer)
        or layer.name != _LAYER_NAME
        or layer.layer_id != layer_id
        or layer.smart_object.kind != "data"
        or layer.smart_object.filename.casefold() != _PROXY_NAME
    ):
        raise ValueError(_INVALID_RESULT)
    _check_origin((layer.left, layer.top))
    _check_size(layer.size)
    return layer


def _filtered_result(
    obj: PsdSmartObject, psd: PSDImage, layer: SmartObjectLayer, image: Image.Image
) -> NativeSmartObjectPreview:
    merged = psd.topil()
    if merged is None or merged.size != psd.size:
        raise ValueError(_INVALID_RESULT)
    merged = merged.convert("RGBA")
    left, top, right, bottom = layer.bbox
    visible = merged.getbbox()
    if visible is not None:
        x0, y0, x1, y1 = visible
        left, top = min(left, x0), min(top, y0)
        right, bottom = max(right, x1), max(bottom, y1)
    size = right - left, bottom - top
    _check_size(size)
    visible_rgba = np.array(merged.crop((left, top, right, bottom)))
    visible_rgba[visible_rgba[:, :, 3] == 0, :3] = 0
    raw_image = Image.new("RGBA", size)
    raw_image.paste(image, (layer.left - left, layer.top - top))
    raw_rgba = np.asarray(raw_image)
    png = (
        None
        if np.array_equal(raw_rgba, visible_rgba)
        else encode_native_smart_object_raster(raw_rgba)
    )
    global_tags = refresh_smart_object_auxiliary_tags(obj, psd, layer)
    return NativeSmartObjectPreview(visible_rgba, (left, top), png, global_tags)
