"""Feedback state scoped to one manual-save attempt."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from ..io.lstroke_paths import document_save_path


@dataclass
class ManualSaveFeedback:
    target: Path
    failure_notice_shown: bool = False

    def matches_path(self, path: Path | None) -> bool:
        """Match the final archive path reported by the built-in writer."""
        return path == document_save_path(self.target)
