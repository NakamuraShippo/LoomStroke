"""History of completed adjustments in a single Depth Wrap preview."""

from dataclasses import dataclass

from loomstroke.core.selection_depth_wrap import DepthWrap


@dataclass(frozen=True)
class DepthWrapStep:
    shape: DepthWrap
    duplicate: bool


class DepthWrapDraftHistory:
    def __init__(self) -> None:
        self._steps: list[DepthWrapStep] = []
        self._cursor = -1

    def record(self, step: DepthWrapStep) -> None:
        if self._cursor >= 0 and self._steps[self._cursor] == step:
            return
        # Steps share the immutable depth surface field.
        self._cursor += 1
        self._steps[self._cursor :] = [step]

    def can_step(self, delta: int) -> bool:
        return 0 <= self._cursor + delta < len(self._steps)

    def step(self, delta: int) -> DepthWrapStep | None:
        if not self.can_step(delta):
            return None
        self._cursor += delta
        return self._steps[self._cursor]

    def clear(self) -> None:
        self._steps.clear()
        self._cursor = -1
