"""Read the independent user mask on a PSD solid shape."""

import numpy as np
from PIL import Image
from psd_tools.constants import ChannelID

from .psd_layer_effects import UsePsdMergedAppearance


def read_shape_mask(
    layer, source_size: tuple[int, int], output_size: tuple[int, int]
) -> tuple[np.ndarray, bool]:
    width, height = source_size
    record = layer.mask.data
    flags = record.flags
    channel = ChannelID.USER_LAYER_MASK
    left, top, right, bottom = record.left, record.top, record.right, record.bottom
    background = record.background_color
    if flags.user_mask_from_render:
        # The primary channel already includes the vector path. Photoshop
        # stores the editable pixel mask separately, even with default density.
        flags = record.real_flags
        channel = ChannelID.REAL_USER_LAYER_MASK
        left, top, right, bottom = (
            record.real_left,
            record.real_top,
            record.real_right,
            record.real_bottom,
        )
        background = record.real_background_color

    fallback = UsePsdMergedAppearance("The PSD shape needs the stored mask appearance")
    if (
        flags is None
        or flags.user_mask_from_render
        or flags.invert_mask
        or flags.pos_relative_to_layer
        or record.parameters is not None
        or background not in (0, 255)
        or None in (left, top, right, bottom)
        or not (0 <= left <= right <= width and 0 <= top <= bottom <= height)
    ):
        raise fallback
    mask = Image.new("L", output_size, background)
    if right > left and bottom > top:
        raw = layer.topil(channel)
        if raw is None or raw.size != (right - left, bottom - top):
            raise fallback
        mask.paste(raw, (left, top))
    return np.asarray(mask).copy(), not flags.mask_disabled
