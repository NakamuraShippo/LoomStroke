"""Convert editable PSD colors consistently with its decoded pixel channels."""

from typing import Any, cast

from PIL import Image


def psd_color_to_srgb(layer: Any, color: tuple[int, int, int]) -> tuple[int, int, int]:
    from psd_tools.api.pil_io import post_process  # noqa: PLC0415
    from psd_tools.constants import Resource  # noqa: PLC0415

    profile = layer._psd.image_resources.get_data(Resource.ICC_PROFILE)
    if not profile:
        return color
    converted = post_process(Image.new("RGB", (1, 1), color), None, profile)
    return cast("tuple[int, int, int]", converted.getpixel((0, 0)))
