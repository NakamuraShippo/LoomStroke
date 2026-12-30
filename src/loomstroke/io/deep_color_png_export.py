"""Export the pixels of a deep colour document as a 16-bit PNG, by the export contract."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Literal

from loomstroke.core.deep_color.pixels import DeepColorPixels

from .atomic_export_writer import write_atomically
from .deep_color_png import write_png
from .export_contract import ExportIssue, resolve_export_metadata
from .raster_export import RasterExportResult

logger = logging.getLogger(__name__)

# The export wrote eight bits although the document holds sixteen.
EIGHT_BIT_ISSUE = ExportIssue(
    code="deep_color_written_as_8_bit",
    message="the document holds 16 bits a channel but this export wrote 8",
)


def export_deep_color_png(
    pixels: DeepColorPixels,
    destination: Path,
    *,
    canvas_dpi: tuple[float, float] | float | None = None,
    icc_bytes: bytes | None = None,
) -> RasterExportResult:
    """Write straight-alpha RGBA of sixteen bits a channel; a failure keeps the old file."""
    resolved = resolve_export_metadata(canvas_dpi=canvas_dpi, icc_bytes=icc_bytes)
    issues = list(resolved.issues)

    def encode(temporary: Path) -> None:
        write_png(temporary, pixels, dpi=resolved.dpi, icc=resolved.icc_bytes)

    try:
        written = write_atomically(Path(destination), encode)
    except Exception as error:
        logger.warning("16-bit PNG export failed", exc_info=True)
        issues.append(ExportIssue(code="encode_failed", message=str(error), severity="error"))
        return RasterExportResult(status="failed", destination=None, issues=tuple(issues))
    status: Literal["success", "warning"] = "warning" if issues else "success"
    return RasterExportResult(
        status=status, destination=Path(destination), issues=tuple(issues), bytes_written=written
    )
