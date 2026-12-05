"""Create and select a directly projected OpenPose image with one history entry."""

from typing import Any

from ..add_generated_image_layer_command import AddGeneratedImageLayerCommand
from .add_command import select_created_layer
from .guide_links import guide_metadata


class AddFigureOpenPoseLayerCommand(AddGeneratedImageLayerCommand):
    def __init__(self, pixels: Any, source_id: str | None = None) -> None:
        metadata = (
            guide_metadata(source_id, "openpose")
            if source_id
            else {"source": "drawing_figure_openpose"}
        )
        super().__init__(pixels, "OpenPose", metadata, locked=source_id is not None)

    def apply(self, canvas: Any) -> bool:
        previous = canvas.current_layer()
        succeeded = super().apply(canvas)
        if succeeded:
            select_created_layer(canvas, canvas._get_layer_by_id(self.layer_id), previous)
        return succeeded
