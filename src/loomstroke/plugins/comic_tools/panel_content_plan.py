"""Image insertion into existing clip groups, preserving loaded original pixels."""

from __future__ import annotations

import re
import uuid
from collections import Counter

from loomstroke.core.comic_panels.content_delete_command import PanelContentDeleteCommand
from loomstroke.core.comic_panels.edit_draft import PanelEditCommand
from loomstroke.core.comic_panels.image_placement import (
    PLACEMENT_KEY,
    PLACEMENT_ORIGIN_KEY,
    fit_image,
)
from loomstroke.core.comic_panels.image_reference_commands import image_reference_commands
from loomstroke.core.comic_panels.membership import PART_KEY, SHARED_KEY, UNIT_KEY
from loomstroke.core.comic_panels.metadata import read_frame_layer
from loomstroke.core.comic_panels.models import PanelFrameError
from loomstroke.core.comic_panels.part_structure_command import PanelLayerInsertCommand

from .panel_edit_gate import require_editable_parts
from .panel_source_guard import source_guard


def _inserted_artwork(child, metadata):
    placement = metadata.get(PLACEMENT_KEY)
    if not isinstance(placement, dict) or {UNIT_KEY, PART_KEY, SHARED_KEY} & metadata.keys():
        return False
    # Legacy inserted pictures have a generated panel-image ID. Fitting a hand-drawn
    # raster also writes placement metadata, but never gives it that ID or origin.
    return child.values["layer_type"] == "raster" and (
        metadata.get(PLACEMENT_ORIGIN_KEY) == "panel_image"
        or (
            PLACEMENT_ORIGIN_KEY not in metadata
            and re.fullmatch(r"panel-image-[0-9a-f]{32}", child.layer_id) is not None
        )
    )


def _placement_stack(state, content_group_id, *, replace_existing, below_balloons):
    """Return removable artwork and the insertion index among the surviving children."""
    if not (replace_existing or below_balloons):
        return [], -1
    group = state.panel_parts.get(content_group_id)
    removed = []
    remaining = 0
    first_balloon = None
    old_position = None
    for child_id in group.children if group else ():
        child = state.panel_parts.get(child_id)
        metadata = (child.values["metadata"] or {}) if child else {}
        if replace_existing and child and _inserted_artwork(child, metadata):
            removed.append(child_id)
            old_position = remaining
            continue
        if first_balloon is None and (metadata.get(UNIT_KEY) or {}).get("balloon_id"):
            first_balloon = remaining
        remaining += 1
    require_editable_parts(state, removed)
    # Preserve foreground annotations above the replaced artwork. Explicitly requesting
    # foreground placement still puts new images at the very front.
    position = remaining
    if below_balloons:
        position = min(n for n in (remaining, old_position, first_balloon) if n is not None)
    return removed, position if position < remaining else -1


def place_images_command(
    state,
    sources,
    *,
    panel_ids,
    policy="cover",
    guarded=True,
    insert_below_balloons=False,
    replace_existing=False,
    focals=None,
    layers_for_references=None,
):
    """Sources are (name, detached QImage). Explicit target order supports batch distribution.

    ``insert_below_balloons`` keeps existing balloons readable: each image goes directly
    behind the panel's back-most balloon instead of on top of the panel's content.
    """
    if not sources or len(sources) != len(panel_ids):
        raise PanelFrameError("each image requires an explicit target panel")
    commands = []
    replacements = {}
    counts = Counter(panel_ids) if replace_existing else {}
    next_positions = {}
    if focals is None:
        focals = [(0.5, 0.5)] * len(sources)
    for (name, image), panel_id, focal in zip(sources, panel_ids, focals, strict=True):
        if panel_id not in state.panel_records or image.isNull():
            raise PanelFrameError("image or target panel is missing")
        frame = read_frame_layer(state.panel_records[panel_id].metadata)
        if frame is None:
            raise PanelFrameError("image insertion requires a materialized target")
        x, y, w, h = state.panel_rects[panel_id]
        inset = frame.clip_inset_px
        placement = fit_image(
            (image.width(), image.height()),
            (x + inset, y + inset, w - 2 * inset, h - 2 * inset),
            policy=policy,
            focal=focal,
        )
        group_id = frame.content_group_id
        layer_id = f"panel-image-{uuid.uuid4().hex}"
        if group_id not in next_positions:
            removed, next_positions[group_id] = _placement_stack(
                state,
                group_id,
                replace_existing=replace_existing,
                below_balloons=insert_below_balloons,
            )
            if removed:
                target_id = layer_id if len(removed) == counts[panel_id] == 1 else None
                replacements.update(dict.fromkeys(removed, target_id))
            commands.extend(PanelContentDeleteCommand(layer_id) for layer_id in removed)
        position = next_positions[group_id]
        if position >= 0:
            next_positions[group_id] += 1
        commands.append(
            PanelLayerInsertCommand(
                layer_id,
                parent_id=frame.content_group_id,
                position=position,
                attributes={
                    "name": name,
                    "layer_type": "raster",
                    "image": image,
                    "transform": placement.transform,
                    "metadata": {
                        PLACEMENT_ORIGIN_KEY: "panel_image",
                        PLACEMENT_KEY: {
                            "version": 1,
                            "fit_policy": policy,
                            "source_size": list(placement.source_size),
                        },
                    },
                },
            )
        )
    guards = [source_guard(state)] if guarded else []
    # Transfer bindings before removal can clear them. PanelEditCommand rolls this
    # back after restoring the original layers and publishes only coherent states.
    transfers = image_reference_commands(layers_for_references, replacements)
    return PanelEditCommand(
        [*guards, *transfers, *commands],
        label="Place panel images",
        active_replacements=replacements,
    )
