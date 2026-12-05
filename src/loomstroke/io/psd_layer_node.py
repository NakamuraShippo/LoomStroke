"""Detached PSD hierarchy; no live Qt or canvas objects cross the I/O boundary."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import numpy as np

if TYPE_CHECKING:
    from loomstroke.core.appearance import LayerStyleSpec

    from .clip_balloon import ClipOvalBalloon
    from .clip_frames import FrameRect
    from .psd_levels import PsdLevels
    from .psd_point_text import PsdPointText
    from .psd_smart_object import PsdSmartObject
    from .psd_solid_shape import PsdSolidShape


@dataclass(frozen=True)
class PsdLayerNode:
    name: str
    image: np.ndarray | None = None
    offset: tuple[int, int] = (0, 0)
    blend_mode: str = "normal"
    opacity: float = 1.0
    visible: bool = True
    group: bool = False
    children: tuple[PsdLayerNode, ...] = ()
    mask: np.ndarray | None = None
    mask_enabled: bool = True
    clipping: bool = False
    warnings: tuple[str, ...] = field(default_factory=tuple)
    styles: tuple[LayerStyleSpec, ...] = ()
    text: PsdPointText | None = None
    shape: PsdSolidShape | None = None
    mask_offset: tuple[int, int] | None = None
    levels: PsdLevels | None = None
    locked: bool = False
    alpha_lock: bool = False
    clip_frame_rects: tuple[FrameRect, ...] = ()
    clip_point_text: bool = False
    clip_oval_balloon: ClipOvalBalloon | None = None
    smart_object: PsdSmartObject | None = None
