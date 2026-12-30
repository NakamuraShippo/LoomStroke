"""Layer content mutation helpers for ``SimpleCanvasService``."""

from __future__ import annotations

import logging
from typing import Any

from loomstroke.core.deep_color.edit_guard import refused

from .clear_layer_content_command import ClearLayerContentCommand

logger = logging.getLogger("loomstroke.core.canvas_service_simple")


class CanvasLayerContentMutationService:
    """Coordinate undoable layer content mutations."""

    def __init__(self, owner: Any) -> None:
        self._owner = owner

    def clear_layer(self, layer_id: str | None = None) -> None:
        """Clear a layer or the active layer."""

        target_layer = None

        if layer_id:
            # Root-level lookup only; pinned by
            # test_clear_layer_explicit_id_preserves_top_level_only_lookup.
            for layer in self._owner._layers:
                if layer.id == layer_id:
                    target_layer = layer
                    break
        elif self._owner._layers:
            # The active layer, not the root entry at _active_index -- for a
            # nested active layer the index addresses its ancestor group, so
            # indexing here would write pixels into the group instead.
            target_layer = self._owner._get_active_layer()

        if not target_layer or refused(self._owner, "Clear Layer"):
            return
        if target_layer.locked or target_layer.alpha_lock:
            logger.info("Layer %s is locked; clear skipped", target_layer.name)
            return
        if getattr(target_layer, "native_cmyk", None) is not None:
            self._owner.native_cmyk().clear(target_layer.id)
        elif target_layer.layer_type == "vector" or target_layer.image:
            command = ClearLayerContentCommand(target_layer)
            if self._owner._simple_layer_command_submit().submit(command, "Clear Layer"):
                logger.info("Layer cleared: %s", target_layer.name)
