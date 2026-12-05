"""Scalar tool settings."""

from dataclasses import dataclass

from ..sdk.tool import ToolSettings


@dataclass
class SelectionSettings(ToolSettings):
    """Settings for the selection rectangle tool."""

    selection_mode: str = "Rectangle"
    operation: str = "Replace"
    pixel_perfect: bool = False
    feather_enabled: bool = False
    feather_radius: int = 0
    mask_radius: int = 8
    transform_x: float = 0.0
    transform_y: float = 0.0
    transform_scale_x: float = 1.0
    transform_scale_y: float = 1.0
    transform_rotation: float = 0.0
    mesh_divisions: int = 2
    depth_wrap_strength: int = 100
    depth_wrap_perspective: int = 60
    depth_wrap_clip_zero: bool = True
    depth_wrap_tile: bool = False
    liquify_radius: int = 80
    liquify_strength: int = 50
