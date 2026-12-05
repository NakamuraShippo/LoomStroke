"""Paths for user-named LoomStroke projects."""

from pathlib import Path

DOCUMENT_EXTENSION = ".lstroke"


def document_save_path(path: str | Path) -> Path:
    """Append the project extension while preserving the entire chosen name."""
    target = Path(path)
    if target.suffix.lower() == DOCUMENT_EXTENSION:
        return target
    return target.with_name(f"{target.name}{DOCUMENT_EXTENSION}")
