"""The pen's brush swatches, read without changing them, as tips for the eraser.

The eraser picks a tip from the same list as the pen, like Photoshop's eraser, and keeps
its own choice. Only swatches whose tip image exists are offered.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from ...platform.user_dirs import plugin_data_dir


@dataclass(frozen=True)
class EraserTip:
    id: str
    label: str
    path: Path
    hardness_mode: str


def pen_tips(root: Path | None = None) -> list[EraserTip]:
    """The swatches of the pen that have a tip image, in the pen's order."""
    root = root if root is not None else plugin_data_dir("basic_pen", create=False)
    manager = root / "brush_manager"
    try:
        data = json.loads((manager / "brushes.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    swatches = data.get("swatches") if isinstance(data, dict) else None
    if not isinstance(swatches, list):
        return []
    tips: list[EraserTip] = []
    for swatch in swatches:
        if not isinstance(swatch, dict):
            continue
        swatch_id, tip_path = swatch.get("id"), swatch.get("tip_path")
        if not isinstance(swatch_id, str) or not isinstance(tip_path, str) or not tip_path:
            continue
        path = (manager / tip_path).resolve()
        if not path.is_file():
            continue
        label = swatch.get("label")
        tips.append(
            EraserTip(
                swatch_id,
                label if isinstance(label, str) and label else path.stem,
                path,
                _hardness_mode(swatch_id, swatch.get("meta")),
            )
        )
    return tips


def find_tip(tip_id: str, root: Path | None = None) -> EraserTip | None:
    if not tip_id:
        return None
    return next((tip for tip in pen_tips(root) if tip.id == tip_id), None)


def _hardness_mode(swatch_id: str, meta: object) -> str:
    """The pen's reading of a swatch: an imported tip keeps its own soft edge."""
    mode = meta.get("hardness_mode") if isinstance(meta, dict) else None
    if isinstance(mode, str) and mode:
        return mode
    source = meta.get("source") if isinstance(meta, dict) else None
    if source in {"abr", "import"} or swatch_id.startswith(("abr_", "img_")):
        return "texture"
    return "radial"
