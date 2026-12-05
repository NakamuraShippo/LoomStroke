"""Encode nested PSD groups through the installed psd-tools API."""

from __future__ import annotations

from itertools import count
from pathlib import Path

import numpy as np
from PIL import Image

from .atomic_export_writer import write_atomically
from .psd_document_data import PsdDocumentData
from .psd_layer_style_writer import attach_layer_styles
from .psd_levels import attach_psd_levels
from .psd_point_text import attach_point_text
from .psd_smart_object import PsdSmartObjectWriter
from .psd_solid_shape import attach_solid_shape


class PsdDocumentWriter:
    @staticmethod
    def write(
        path: Path, document: PsdDocumentData, *, merged_rgba: np.ndarray | None = None
    ) -> None:
        from psd_tools import PSDImage  # noqa: PLC0415
        from psd_tools.constants import BlendMode, Compression  # noqa: PLC0415

        # Keep pixel transparency in its own channel so a user mask remains
        # independently editable instead of replacing the layer's alpha.
        psd = PSDImage.new("RGBA", (document.width, document.height))
        if path.suffix.lower() == ".psb":
            psd._record.header.version = 2
        text_indices = count()
        shapes = []
        smart_objects = PsdSmartObjectWriter()

        def append(nodes, parent):
            for node in nodes:
                blend = getattr(BlendMode, node.blend_mode.upper(), None)
                if blend is None:
                    raise ValueError(f"Unsupported PSD blend mode: {node.blend_mode}")
                opacity = round(min(1.0, max(0.0, node.opacity)) * 255)
                if node.group:
                    layer = psd.create_group(name=node.name, opacity=opacity, blend_mode=blend)
                    if parent is not psd:
                        layer.move_to_group(parent)
                    append(node.children, layer)
                else:
                    if node.levels is not None:
                        image = Image.new("RGBA", (1, 1))
                    elif node.image is None:
                        raise ValueError(f"PSD layer has no export pixels: {node.name}")
                    else:
                        image = Image.fromarray(node.image)
                    layer = psd.create_pixel_layer(
                        image,
                        name=node.name,
                        left=node.offset[0],
                        top=node.offset[1],
                        opacity=opacity,
                        blend_mode=blend,
                        compression=Compression.RLE,
                    )
                    if node.levels is not None:
                        attach_psd_levels(layer, node.levels)
                    if node.text is not None:
                        attach_point_text(layer, node.text, next(text_indices))
                    if node.shape is not None:
                        shapes.append((layer, node.shape))
                    if parent is not psd:
                        layer.move_to_group(parent)
                PsdDocumentWriter._set_layer_properties(layer, node)
                smart_objects.attach(layer, node)

        append(document.layers, psd)
        psd._update_record()
        smart_objects.write_links(psd, path)
        # Compute the preview from original rasterized pixels before adding
        # the geometry records, which otherwise apply a second mask pass.
        if merged_rgba is None:
            merged_rgba = np.asarray(psd.composite(ignore_preview=True).convert("RGBA"))
        smart_objects.write_native_rasters(psd.version)
        for layer, shape in shapes:
            attach_solid_shape(layer, shape, document.width, document.height)
        PsdDocumentWriter._set_merged_pixels(psd, merged_rgba)
        # Attach the profile only after composition. Otherwise psd-tools can
        # convert the merged preview to sRGB while the layers retain their values.
        PsdDocumentWriter._set_image_resources(psd, document)
        write_atomically(path, lambda temporary: psd.save(str(temporary)))

    @staticmethod
    def _set_image_resources(psd, document: PsdDocumentData) -> None:
        from psd_tools.constants import Resource  # noqa: PLC0415
        from psd_tools.psd.image_resources import ImageResource, ResoulutionInfo  # noqa: PLC0415

        if document.dpi is not None and 0 < document.dpi < (1 << 16):
            ppi = document.dpi << 16
            psd.image_resources[Resource.RESOLUTION_INFO] = ImageResource(
                key=Resource.RESOLUTION_INFO, data=ResoulutionInfo(ppi, 1, 1, ppi, 1, 1)
            )
        if document.icc_profile:
            psd.image_resources[Resource.ICC_PROFILE] = ImageResource(
                key=Resource.ICC_PROFILE, data=document.icc_profile
            )

    @staticmethod
    def _set_layer_properties(layer, node) -> None:
        from psd_tools.psd.layer_and_mask import ChannelDataList  # noqa: PLC0415

        if node.styles:
            attach_layer_styles(layer, node.styles)
        # The API's name setter synchronizes the Unicode name and
        # legacy MacRoman record, unlike PSDImage.create_*().
        layer.name = node.name
        if node.mask is not None:
            if node.group:
                # psd-tools shares the group's channel list with its
                # closing record. Keep the mask on the group alone.
                layer._channels = ChannelDataList(list(layer._channels))
            left, top = node.mask_offset if node.mask_offset is not None else node.offset
            layer.create_mask(Image.fromarray(node.mask), left=left, top=top)
            layer.mask.disabled = not node.mask_enabled
        layer.visible = node.visible
        if not node.group or node.clipping:
            layer.clipping = node.clipping

    @staticmethod
    def _set_merged_pixels(psd, rgba: np.ndarray) -> None:
        if rgba.shape != (psd.height, psd.width, 4) or rgba.dtype != np.uint8:
            raise ValueError("PSD export received an invalid merged image.")
        merged = Image.fromarray(rgba)
        alpha = merged.getchannel("A")
        # Photoshop stores merged RGB over white and the true alpha separately.
        # A negative layer count marks that plane as merged transparency.
        color = Image.alpha_composite(Image.new("RGBA", merged.size, "white"), merged)
        record = psd._record
        layer_info = record.layer_and_mask_information.layer_info
        layer_info.layer_count = -abs(layer_info.layer_count)
        record.image_data.set_data(
            [channel.tobytes() for channel in (*color.split()[:3], alpha)], record.header
        )
        # Keep the prepared Photoshop-compatible merge when the file is saved.
        psd._updated = False
