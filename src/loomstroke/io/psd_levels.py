"""Translate Photoshop's master and channel RGB Levels to the Levels filter."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from io import BytesIO
from itertools import product
from typing import TYPE_CHECKING, Any

from PIL import Image, ImageChops, ImageCms

from .psd_layer_effects import UsePsdMergedAppearance, _has_default_blending_ranges

if TYPE_CHECKING:
    from psd_tools.api.adjustments import Levels
    from psd_tools.api.layers import PixelLayer


_MASTER_RECORD_COUNT = 29
_PHOTOSHOP_RECORD_COUNT = 62
_RGB_CHANNELS = ("red", "green", "blue")
_PARAM_NAMES = ("in_black", "in_white", "gamma", "out_black", "out_white")
_IDENTITY = (0, 255, 0, 255, 100)
_EXPORT_ERROR = "PSD export cannot preserve this Levels adjustment."


@dataclass(frozen=True, slots=True)
class _ChannelLevels:
    in_black: int = 0
    in_white: int = 255
    gamma: float = 1.0
    out_black: int = 0
    out_white: int = 255

    @classmethod
    def from_params(cls, params: Mapping[str, Any], prefix: str = "") -> _ChannelLevels:
        defaults = cls()
        in_black = _integer(params.get(f"{prefix}in_black", defaults.in_black))
        in_white = _integer(params.get(f"{prefix}in_white", defaults.in_white))
        out_black = _integer(params.get(f"{prefix}out_black", defaults.out_black))
        out_white = _integer(params.get(f"{prefix}out_white", defaults.out_white))
        gamma = params.get(f"{prefix}gamma", defaults.gamma)
        if (
            isinstance(gamma, bool)
            or not isinstance(gamma, (int, float))
            or not 0.1 <= gamma <= 9.99
            or not math.isclose(gamma * 100, round(gamma * 100), rel_tol=0, abs_tol=1e-9)
            or in_black >= in_white
        ):
            raise ValueError(_EXPORT_ERROR)
        return cls(in_black, in_white, float(gamma), out_black, out_white)

    def to_params(self, prefix: str = "") -> dict[str, int | float]:
        return {f"{prefix}{name}": getattr(self, name) for name in _PARAM_NAMES}

    def to_record(self) -> tuple[int, int, int, int, int]:
        return self.in_black, self.in_white, self.out_black, self.out_white, round(self.gamma * 100)


@dataclass(frozen=True, slots=True)
class PsdLevels:
    master: _ChannelLevels = _ChannelLevels()
    red: _ChannelLevels | None = None
    green: _ChannelLevels | None = None
    blue: _ChannelLevels | None = None

    @classmethod
    def from_params(cls, params: Mapping[str, Any]) -> PsdLevels:
        channels = {}
        for channel in _RGB_CHANNELS:
            prefix = f"{channel}_"
            if any(f"{prefix}{name}" in params for name in _PARAM_NAMES):
                channels[channel] = _ChannelLevels.from_params(params, prefix)
        return cls(master=_ChannelLevels.from_params(params), **channels)

    def to_params(self) -> dict[str, int | float]:
        params = self.master.to_params()
        for channel in _RGB_CHANNELS:
            levels = getattr(self, channel)
            if levels is not None:
                params.update(levels.to_params(f"{channel}_"))
        return params


def _integer(value: Any) -> int:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not 0 <= value <= 255
        or value != int(value)
    ):
        raise ValueError(_EXPORT_ERROR)
    return int(value)


def read_psd_levels(layer: Levels, *, rgb8: bool) -> PsdLevels:
    """Read a separable RGB adjustment or retain the stored composite."""
    from psd_tools.constants import Resource, Tag  # noqa: PLC0415

    fallback = UsePsdMergedAppearance("The PSD has Levels that need the stored composite")
    tags = layer.tagged_blocks
    if (
        not rgb8
        or layer.opacity != 255
        or layer.blend_mode.name != "NORMAL"
        or layer.fill_opacity != 255
        or layer.clipping
        or layer.has_pixels()
        or layer.has_vector_mask()
        or layer.has_effects()
        or bool(tags.get_data(Tag.KNOCKOUT_SETTING, 0))
        or Tag.CHANNEL_BLENDING_RESTRICTIONS_SETTING in tags
        or not _has_default_blending_ranges(layer)
        or not _has_trivial_mask(layer)
        or not _matches_srgb(layer._psd.image_resources.get_data(Resource.ICC_PROFILE))
    ):
        raise fallback
    try:
        data = layer.data
        if len(data) < _MASTER_RECORD_COUNT or any(
            _record_values(record) != _IDENTITY for record in data[1 + len(_RGB_CHANNELS) :]
        ):
            raise fallback
        params = _record_params(_record_values(data[0]))
        for index, channel in enumerate(_RGB_CHANNELS, start=1):
            record = _record_values(data[index])
            if record != _IDENTITY:
                params.update(_record_params(record, f"{channel}_"))
        return PsdLevels.from_params(params)
    except UsePsdMergedAppearance:
        raise
    except (AttributeError, IndexError, TypeError, ValueError) as error:
        raise fallback from error


def _has_trivial_mask(layer: Levels) -> bool:
    mask = layer.mask
    return mask is None or (
        mask.size == (0, 0)
        and mask.background_color == 255
        and not mask.flags.invert_mask
        and mask.parameters is None
        and not mask.has_real()
    )


@lru_cache(maxsize=4)
def _matches_srgb(profile: bytes | None) -> bool:
    if not profile:
        return True
    # Inputs are converted to sRGB while opening each pixel layer. Levels is
    # nonlinear and cannot be moved after a conversion between color spaces.
    # Accept standard sRGB profiles with only a byte of conversion rounding.
    try:
        source = ImageCms.ImageCmsProfile(BytesIO(profile))
        if not source.profile.profile_description.lower().startswith("srgb"):
            return False
        samples = tuple(product((*range(0, 255, 16), 255), repeat=3))
        original = Image.new("RGB", (len(samples), 1))
        original.putdata(samples)
        converted = ImageCms.profileToProfile(original, source, ImageCms.createProfile("sRGB"))
        return all(
            high <= 1 for _low, high in ImageChops.difference(original, converted).getextrema()
        )
    except (AttributeError, OSError, TypeError, ValueError, ImageCms.PyCMSError):
        return False


def _record_values(record: Any) -> tuple[int, int, int, int, int]:
    return (
        record.input_floor,
        record.input_ceiling,
        record.output_floor,
        record.output_ceiling,
        record.gamma,
    )


def _record_params(
    record: tuple[int, int, int, int, int], prefix: str = ""
) -> dict[str, int | float]:
    in_black, in_white, out_black, out_white, gamma = record
    return {
        f"{prefix}in_black": in_black,
        f"{prefix}in_white": in_white,
        f"{prefix}gamma": gamma / 100,
        f"{prefix}out_black": out_black,
        f"{prefix}out_white": out_white,
    }


def attach_psd_levels(layer: PixelLayer, levels: PsdLevels) -> None:
    """Attach a Photoshop adjustment record with no raster color data."""
    from psd_tools.constants import ChannelID, Compression, Tag  # noqa: PLC0415
    from psd_tools.psd.adjustments import LevelRecord  # noqa: PLC0415
    from psd_tools.psd.layer_and_mask import (  # noqa: PLC0415
        ChannelData,
        ChannelDataList,
        ChannelInfo,
        MaskData,
    )

    levels = PsdLevels.from_params(levels.to_params())
    records = [
        LevelRecord(*(channel.to_record() if channel is not None else _IDENTITY))
        for channel in (levels.master, levels.red, levels.green, levels.blue)
    ]
    records.extend(LevelRecord(*_IDENTITY) for _ in range(_PHOTOSHOP_RECORD_COUNT - len(records)))
    layer.tagged_blocks.set_data(Tag.LEVELS, items=records, version=2, extra_version=3)

    record = layer._record
    record.left = record.top = record.right = record.bottom = 0
    record.flags.pixel_data_irrelevant = True
    record.mask_data = MaskData(background_color=255)
    record.channel_info.append(ChannelInfo(id=ChannelID.USER_LAYER_MASK, length=2))
    for channel in record.channel_info:
        channel.length = 2
    layer._channels = ChannelDataList(
        [ChannelData(compression=Compression.RAW) for _ in record.channel_info]
    )
