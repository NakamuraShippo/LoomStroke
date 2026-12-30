"""Export a 32-bit document: its values, or the picture as it is looked at (Step 5-9c).

The engine writes the file from its own pixels; only the path and small values pass here.
"""

from __future__ import annotations

import logging
from enum import Enum
from pathlib import Path
from typing import Any

from loomstroke.engine.files import write_float_image, write_view_png

from .atomic_export_writer import write_atomically
from .export_contract import ExportIssue
from .raster_export import RasterExportResult

logger = logging.getLogger(__name__)


class FloatExport(Enum):
    """What is written: a file format, and the bits of a channel."""

    EXR = ("exr", 32)
    TIFF = ("tiff", 32)
    HDR = ("hdr", 32)
    PNG_16 = ("png", 16)
    PNG_8 = ("png", 8)

    @property
    def format_id(self) -> str:
        return self.value[0]

    @property
    def bits(self) -> int:
        return self.value[1]

    @property
    def as_shown(self) -> bool:
        """The exposure is applied and light above 1.0 is cut."""
        return self.format_id == "png"


def export_float_image(
    layer: Any,
    destination: Path,
    choice: FloatExport,
    *,
    exposure: float,
    dpi: tuple[float, float] | None = None,
) -> RasterExportResult:
    """Write an "rgba32f" engine layer; a failure keeps the old file."""

    def encode(temporary: Path) -> None:
        if choice.as_shown:
            write_view_png(temporary, layer, choice.bits, exposure=exposure, dpi=dpi)
        else:
            write_float_image(temporary, layer, choice.format_id, dpi=dpi)

    try:
        written = write_atomically(Path(destination), encode)
    except Exception as error:
        logger.warning("Export of a 32-bit image failed", exc_info=True)
        issue = ExportIssue(code="encode_failed", message=str(error), severity="error")
        return RasterExportResult(status="failed", destination=None, issues=(issue,))
    return RasterExportResult(
        status="success", destination=Path(destination), issues=(), bytes_written=written
    )
