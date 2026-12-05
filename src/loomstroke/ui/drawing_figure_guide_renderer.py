"""Capture a figure projection and reuse it for both guide formats."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from PySide6.QtGui import QImage

from loomstroke.core.assets_3d.scene import Scene3DDocument
from loomstroke.core.drawing_figures.guide_links import GuideKind
from loomstroke.core.drawing_figures.model import FigurePose, pose_from_layer
from loomstroke.core.layer_3d_rendering import orbit_camera_state
from loomstroke.rendering_3d import OrbitCameraState
from loomstroke.rendering_3d.figure_pose_export import pose_image, pose_json

if TYPE_CHECKING:
    from .three_d_preview_renderer import ThreeDPreviewRenderer


@dataclass(frozen=True, eq=False)
class FigureGuideProjection:
    scene: Scene3DDocument
    pose: FigurePose
    camera: OrbitCameraState
    width: int
    height: int
    offset: tuple[int, int]
    live_frame: tuple[object, int] | None = None

    @property
    def key(self) -> tuple:
        return id(self.scene), self.camera, self.width, self.height, self.offset

    def precedes_live_frame(self, other: FigureGuideProjection) -> bool:
        if self.live_frame is None or other.live_frame is None:
            return False
        stream, revision = self.live_frame
        other_stream, other_revision = other.live_frame
        return (
            stream is other_stream
            and revision < other_revision
            and (self.width, self.height, self.offset) == (other.width, other.height, other.offset)
        )

    def openpose(self) -> dict:
        return pose_json(
            self.pose,
            self.scene,
            self.camera,
            self.width,
            self.height,
            offset=self.offset,
            include_details=True,
        )


def figure_guide_projection(canvas: Any, layer: Any) -> FigureGuideProjection | None:
    pose = pose_from_layer(layer)
    if pose is None or getattr(layer, "layer_type", None) != "3d":
        return None
    scene = layer.scene_3d
    if not isinstance(scene, Scene3DDocument):
        return None
    live = getattr(canvas, "_cascadeur_pose_preview", None)
    projection = live.projection_for(layer) if live is not None else None
    live_frame = None
    if projection is None:
        camera = orbit_camera_state(layer.camera_3d, scene)
    else:
        scene, camera = projection
        pose = live.pose_for(layer) or pose
        live_frame = live.guide_frame
    width, height = canvas.get_canvas_size()
    return FigureGuideProjection(
        scene, pose, camera, width, height, (layer.offset_x, layer.offset_y), live_frame
    )


def render_figure_guide(
    projection: FigureGuideProjection, kind: GuideKind, depth: ThreeDPreviewRenderer
) -> QImage:
    if kind == "openpose":
        image = pose_image(projection.openpose())
    else:
        image = depth.render_depth(
            projection.scene,
            width=projection.width,
            height=projection.height,
            camera=projection.camera,
            offset=projection.offset,
        )
    return image.convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
