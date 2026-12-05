"""Keep AI Effect slot bindings coherent through an atomic panel image replacement."""

from dataclasses import replace

from loomstroke.core.command_types import Command

from .models import PanelFrameError


def image_reference_commands(layers_for_references, replacements):
    if not replacements:
        return []
    if layers_for_references is None:
        raise PanelFrameError("image replacement requires the page's AI Effect input bindings")
    commands = []
    # Saved slot_refs are authoritative even before the runtime reverse index is populated.
    for layer in layers_for_references():
        state = getattr(layer, "ai_effect", None)
        if state is None:
            continue
        slots = {}
        for slot, ref in state.slot_refs.items():
            source = getattr(ref, "layer_id", None)
            if source not in replacements:
                continue
            target = replacements[source]
            if target is None:
                raise PanelFrameError(
                    "a placed image is an AI Effect input; replace one existing image with "
                    "one new image in its panel to preserve the connection"
                )
            slots[slot] = (source, target)
        if slots:
            commands.append(_TransferImageInputs(layer.id, slots))
    return commands


class _TransferImageInputs(Command):
    def __init__(self, effect, slots):
        super().__init__()
        self.effect = effect
        self.slots = slots
        self.last_error = ""

    def _set(self, canvas, *, undo):
        layer = canvas._get_layer_by_id(self.effect)
        state = getattr(layer, "ai_effect", None)
        if state is None:
            self.last_error = "AI Effect input owner is missing"
            return False
        refs = dict(state.slot_refs)
        for slot, (old, new) in self.slots.items():
            expected, target = (new, old) if undo else (old, new)
            ref = refs.get(slot)
            if getattr(ref, "layer_id", None) != expected:
                self.last_error = "AI Effect input changed during panel image replacement"
                return False
            refs[slot] = replace(ref, layer_id=target)
        # The canvas setter also updates reverse references and notifies the effect.
        return canvas.set_ai_effect_layer_state(
            self.effect, param_values=state.param_values, slot_refs=refs
        )

    def apply(self, canvas):
        self._executed = self._set(canvas, undo=False)
        return self._executed

    def revert(self, canvas):
        if not self._executed or not self._set(canvas, undo=True):
            return False
        self._executed = False
        return True
