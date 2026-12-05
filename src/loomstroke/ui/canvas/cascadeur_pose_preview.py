"""Show a live figure pose in render snapshots without editing the document."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING, Any

import numpy as np
from PySide6.QtCore import QObject

from loomstroke.core.assets_3d.scene import Scene3DDocument
from loomstroke.core.drawing_figures.model import FigurePose
from loomstroke.core.drawing_figures.scene import build_scene
from loomstroke.core.layer_3d_rendering import orbit_camera_state
from loomstroke.rendering_3d import OrbitCameraState

if TYPE_CHECKING:
    from .render_scene import RenderLayerSnapshot


def _scene_extent(scene: Scene3DDocument) -> float:
    low, high = scene.bounds()
    return float(np.linalg.norm(high - low))


class CascadeurCanvasPosePreview:
    """Own one temporary geometry override for the original figure layer."""

    def __init__(
        self,
        canvas: Any,
        layer: Any,
        owner: Any,
        target_is_current: Callable[[], bool],
    ) -> None:
        self._canvas = canvas
        self._layer = layer
        self._original_scene = layer.scene_3d
        self._original_extent = max(_scene_extent(self._original_scene), 1e-8)
        self._owner = owner
        self._target_is_current = target_is_current
        self._closed = False
        self._pose: FigurePose | None = None
        self._scene: Scene3DDocument | None = None
        self._guide_stream = object()
        self._guide_revision = 0
        self._scale = 1.0
        self._destroyed_connection = (
            owner.destroyed.connect(self._owner_destroyed) if isinstance(owner, QObject) else None
        )

    def show(self, pose: FigurePose) -> bool:
        if self._closed or not self._target_is_current():
            self.close()
            return False
        current = getattr(self._canvas, "_cascadeur_pose_preview", None)
        if current is not None and current is not self:
            return False
        if pose == self._pose:
            return True
        scene = build_scene(pose)
        self._scale = _scene_extent(scene) / self._original_extent
        self._scene, self._pose = scene, pose
        self._guide_revision += 1
        self._canvas._cascadeur_pose_preview = self
        self._refresh_view()
        return True

    def close(self) -> None:
        refresh = self._detach()
        if self._destroyed_connection is not None:
            QObject.disconnect(self._destroyed_connection)
            self._destroyed_connection = None
        if refresh:
            self._refresh_view()

    def is_showing(self, layer: Any) -> bool:
        return self._scene is not None and layer is self._layer and self._target_is_current()

    @property
    def scene(self) -> Scene3DDocument | None:
        return self._scene

    def pose_for(self, layer: Any) -> FigurePose | None:
        return self._pose if self.is_showing(layer) else None

    @property
    def guide_frame(self) -> tuple[object, int]:
        return self._guide_stream, self._guide_revision

    def projection_for(self, layer: Any) -> tuple[Scene3DDocument, OrbitCameraState] | None:
        if self._scene is None or not self.is_showing(layer):
            return None
        return self._scene, self._preview_camera(layer.camera_3d)

    def _preview_camera(self, camera_state: Any) -> OrbitCameraState:
        camera = orbit_camera_state(camera_state, self._original_scene)
        return replace(camera, zoom=camera.zoom * self._scale)

    def _owner_destroyed(self) -> None:
        self._destroyed_connection = None
        self._detach()

    def _detach(self) -> bool:
        self._closed = True
        self._scene = None
        self._pose = None
        if getattr(self._canvas, "_cascadeur_pose_preview", None) is not self:
            return False
        del self._canvas._cascadeur_pose_preview
        return True

    def _refresh_view(self) -> None:
        guides = getattr(self._canvas, "_figure_guide_sync", None)
        if guides is not None:
            guides.request()
        request_native = getattr(self._owner, "request_native_surface_refresh", None)
        if callable(request_native):
            request_native(force_full_recompose=False)
        else:
            self._owner.update()

    def apply_to_layers(
        self, layers: tuple[RenderLayerSnapshot, ...]
    ) -> tuple[RenderLayerSnapshot, ...]:
        if self._scene is None:
            return layers
        if not self._target_is_current():
            self.close()
            return layers
        return self._replace_layer(layers, self._scene) or layers

    def _replace_layer(
        self, layers: Sequence[RenderLayerSnapshot], scene: Scene3DDocument
    ) -> tuple[RenderLayerSnapshot, ...] | None:
        for index, layer in enumerate(layers):
            if layer.id == self._layer.id and layer.scene_3d is self._original_scene:
                updated = replace(
                    layer, scene_3d=scene, camera_3d=self._preview_camera(layer.camera_3d)
                )
                return (*layers[:index], updated, *layers[index + 1 :])
            if layer.children:
                children = self._replace_layer(layer.children, scene)
                if children is not None:
                    updated = replace(layer, children=list(children))
                    return (*layers[:index], updated, *layers[index + 1 :])
        return None
