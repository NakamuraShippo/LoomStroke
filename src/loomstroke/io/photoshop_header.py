"""Read Photoshop document dimensions without parsing layers or pixels."""

from pathlib import Path


def read_photoshop_dimensions(path: Path) -> tuple[int, int]:
    """Read and validate the fixed-size header of a PSD or PSB file."""
    from psd_tools.psd.header import FileHeader  # noqa: PLC0415

    with path.open("rb") as stream:
        header = FileHeader.read(stream)
    return header.width, header.height
