"""Let through only the commands a deep colour document supports; refuse the rest aloud.

Most tools still write 8-bit pixels, and in a deep colour document `layer.image` is only
the display copy. A command that is not listed here would change that copy and leave the
16-bit pixels as they were, so it is refused instead of run. The pen, with or without a tip
image, and the eraser are drawn here by the engine, on the 16-bit pixels. The commands
that change the layer structure and the blend settings write no pixels; the 16-bit pixels
move with their layer. The fills and the gradient run as they are and paint the 16-bit
pixels themselves. A cut, a clear, a paste, a move and a free transform (scale, turn, flip) of
the selection are done here, on the 16-bit pixels (`deep_color.selection`). A layer moves by
whole pixels (`deep_color.layer_move`); scaled, turned or moved between pixels, it is
resampled (`deep_color.layer_transform`).

A 32-bit document is for viewing only and runs nothing but `_VIEWING` (Step 5-9).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from loomstroke.core import commands
from loomstroke.core.commands_layer_blend_mode import SetLayerBlendModeCommand
from loomstroke.core.commands_layer_metadata_key import SetLayerMetadataKeyCommand
from loomstroke.core.commands_layer_opacity import SetLayerOpacityCommand
from loomstroke.core.commands_layer_rename import RenameLayerCommand
from loomstroke.core.commands_page_view_state_key import SetPageViewStateKeyCommand
from loomstroke.core.eraser_tip import is_tip_erase
from loomstroke.core.fill.commands_fill import (
    FloodFillCommand,
    FloodFillToNewLayerCommand,
    PatternFillCommand,
)
from loomstroke.core.fill.prepared_fill_command import PreparedFillCommand
from loomstroke.core.fill.prepared_fill_to_new_layer_command import PreparedFillToNewLayerCommand
from loomstroke.core.fill.prepared_pattern_command import PreparedPatternFillCommand
from loomstroke.core.paste_new_layer_command import PasteToNewLayerCommand
from loomstroke.plugins.basic_gradient.gradient_command import GradientCommand

from . import layer_move, selection, stamp, stroke
from .edit_guard import is_deep_color_document, refuse, view_only_refused

# Exact types: a subclass may do more than its parent, so it has to be listed itself.
_SUPPORTED = frozenset(
    {
        commands.UpdateSelectionMaskCommand,
        commands.ApplySelectionMaskCommand,
        commands.ModifySelectionMaskCommand,
        commands.LayerVisibilityCommand,
        commands.SetActiveColorCommand,
        # Step 5-5b: the layer structure and how a layer is composited. They write no
        # pixels; a new raster layer gets transparent 16-bit pixels and a duplicate a copy
        # of its source's (`layer_creation_preparation`). The display still composites the
        # 8-bit display copies (design D4); merging stays refused until 5-5c.
        commands.AddLayerCommand,
        commands.DeleteLayerCommand,
        commands.DuplicateLayerCommand,
        commands.ReparentLayerCommand,
        commands.GroupLayersCommand,
        commands.UngroupLayerCommand,
        SetLayerOpacityCommand,
        SetLayerBlendModeCommand,
        commands.ToggleClippingCommand,
        # Step 5-6a: the bucket and pattern fills find their area on the 8-bit display
        # copy, like Photoshop, and lay the colour on the 16-bit pixels (`deep_color.fill`).
        FloodFillCommand,
        FloodFillToNewLayerCommand,
        PreparedFillCommand,
        PreparedFillToNewLayerCommand,
        PatternFillCommand,
        PreparedPatternFillCommand,
        # Step 5-6b: the gradient is drawn in 16 bits, inside the selection
        # (`deep_color.gradient`). Its drag preview stays on the 8-bit display copy.
        GradientCommand,
        RenameLayerCommand,
        SetLayerMetadataKeyCommand,
        SetPageViewStateKeyCommand,
    }
)

# They change neither the picture nor its layers.
_VIEWING = frozenset({commands.SetActiveColorCommand, SetPageViewStateKeyCommand})


class DeepColorCommandDispatcher:
    @staticmethod
    def submit(canvas: Any, command: Any) -> bool | None:
        """None: not a deep colour document, or a command the canvas runs as it is.

        True or False: a stroke drawn here, or a command that was refused.
        """
        if not is_deep_color_document(canvas):
            return None
        if type(command) not in _VIEWING and view_only_refused(canvas, type(command).__name__):
            return False
        if type(command) in _SUPPORTED:
            return None
        if type(command) is commands.EraseCommand:
            # An eraser with a tip or a flow presses dabs; the round one draws its line.
            erase = stamp.erase if is_tip_erase(command.brush) else stroke.erase
            return erase(canvas, command)
        # Exact types here too: a taper around a stroke is not that stroke.
        handler = _DRAWN_HERE.get(type(command))
        if handler is not None:
            return handler(canvas, command)
        refuse(canvas, type(command).__name__)
        return False


# Step 5-6c: a cut, a clear and a paste of the selection; 5-6d: a move of it by whole
# pixels; 5-7d-2: its scale, turn and flip. A tool that calls `CutSelectionCommand.apply`
# itself for its drag preview still changes the 8-bit display copy only, and puts it back
# before it submits the move.
_DRAWN_HERE: dict[type, Callable[[Any, Any], bool]] = {
    commands.PaintCommand: stroke.paint,
    commands.StampBrushCommand: stamp.stamp,
    commands.CutSelectionCommand: lambda canvas, command: selection.submit(
        canvas, command, cut=True
    ),
    commands.PasteSelectionCommand: lambda canvas, command: selection.submit(
        canvas, command, cut=False
    ),
    PasteToNewLayerCommand: selection.submit_to_new_layer,
    commands.TransformSelectionCommand: selection.submit_move,
    # Step 5-7c: a layer, or a group, moved by whole pixels; 5-7d-3: a layer scaled, turned or
    # moved between pixels is resampled.
    commands.MoveLayerCommand: layer_move.submit,
    commands.TransformLayerCommand: layer_move.submit,
}
