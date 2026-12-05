"""PSD decoding and command publication without UI or save-format changes."""

import logging
from pathlib import Path

from loomstroke.io.psd_document_data import PsdDocumentData
from loomstroke.io.psd_document_reader import PsdDocumentReader
from loomstroke.io.psd_layer_effects import UsePsdMergedAppearance
from loomstroke.io.psd_layer_node import PsdLayerNode

from .psd_import_command import PsdImportCommand

logger = logging.getLogger(__name__)


class PsdImportService:
    def __init__(self, canvas, file_io):
        self._canvas, self._file_io = canvas, file_io

    def import_layers(self, path: Path) -> list[str] | None:
        from psd_tools import PSDImage  # noqa: PLC0415

        self._file_io._preflight_photoshop(path)
        psd = PSDImage.open(path)
        reader = PsdDocumentReader(
            self._file_io._validate_import_image,
            shape_mask_size=self._canvas.get_canvas_size(),
            allow_levels=self._canvas.native_cmyk().profile() is None,
        )
        try:
            document = reader.read_opened(path, psd)
        except UsePsdMergedAppearance as exc:
            if not psd.has_preview():
                raise
            decoded = self._file_io._read_opened_psd(path, psd)
            if decoded is None:
                raise
            rgba, _metadata = decoded
            document = PsdDocumentData(psd.width, psd.height, (PsdLayerNode(path.stem, rgba),))
            logger.warning("Imported PSD using the stored composite: %s", exc)
        command = PsdImportCommand(document, adjustment_group_name=path.stem)
        return command.created_ids if self._canvas.submit(command) else None
