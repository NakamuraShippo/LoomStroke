"""Compute a planned merge off the GUI thread while its caller waits.

Flatten All and Merge Visible stay synchronous calls. Their pixels are planned on the GUI
thread (`canvas_merge_plan`) and then only computed, so the computing can leave that thread.
It does when the caller is on the GUI thread and a waiter is installed for the call: the
work runs on a worker thread and the caller waits inside the waiter, which keeps the
application painting. The UI installs one around its own merge actions
(`ui/canvas/merge_progress.py`). Without a waiter the work runs on the calling thread.

While the caller waits, timers and other queued work still run and may change the canvas.
The work reads only its own copies, so it cannot be disturbed; `compute` compares the state
of the canvas before and after the wait and raises `Stale` when it differs, and the caller
merges again from what the layers are then.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Hashable, Iterator, Sequence
from contextlib import contextmanager
from typing import Any, Generic, TypeVar

from PySide6.QtCore import QCoreApplication, QThread

from loomstroke.core.canvas_merge_plan import Halted

Result = TypeVar("Result")
Halt = Callable[[], bool]


class Stale(Exception):
    """The canvas changed while the caller waited; the result is not that of its layers."""


class Job(Generic[Result]):
    """Work on a worker thread. `work` is given a callable to ask before each of its steps."""

    def __init__(self, work: Callable[[Halt], Result], steps: int) -> None:
        self._work = work
        self._steps = max(1, steps)
        self._asked = 0
        self._stop = threading.Event()
        self._result: Result | None = None
        self._error: BaseException | None = None
        self._thread = threading.Thread(target=self._run, name="loomstroke-merge", daemon=True)

    def _halted(self) -> bool:
        self._asked += 1
        return self._stop.is_set()

    def _run(self) -> None:
        try:
            self._result = self._work(self._halted)
        except BaseException as error:  # noqa: BLE001 - handed to the waiting thread
            self._error = error

    def start(self) -> None:
        self._thread.start()

    def wait(self, seconds: float | None = None) -> bool:
        """Wait up to `seconds` for the work; `True` once it has ended."""
        self._thread.join(seconds)
        return not self._thread.is_alive()

    def stop(self) -> None:
        """Ask the work to end before its next step. The caller gets `Halted`."""
        self._stop.set()

    def progress(self) -> tuple[int, int]:
        """Steps the work has begun, and how many it has."""
        return min(max(0, self._asked - 1), self._steps), self._steps

    def result(self) -> Result:
        if self._error is not None:
            raise self._error
        return self._result  # type: ignore[return-value]


Waiter = Callable[[Job[Any]], None]
_waiter: Waiter | None = None


@contextmanager
def waiting_with(waiter: Waiter | None) -> Iterator[None]:
    """Install `waiter` for the merges called inside the block (`None`: wait on the spot).

    A waiter returns when `job.wait(...)` is true, or after `job.stop()`.
    """
    global _waiter  # noqa: PLW0603 - one GUI thread, one merge at a time
    previous, _waiter = _waiter, waiter
    try:
        yield
    finally:
        _waiter = previous


def _on_gui_thread() -> bool:
    application = QCoreApplication.instance()
    return application is not None and QThread.currentThread() is application.thread()


def compute(
    work: Callable[[Halt | None], Result],
    steps: int,
    state: Callable[[], Hashable],
) -> Result:
    """Run `work` and return its result, on a worker thread when a waiter is installed.

    Raises `Halted` when the waiter stopped the work, and `Stale` when `state()` differs
    after the wait.
    """
    waiter = _waiter
    if waiter is None or not _on_gui_thread():
        return work(None)
    before = state()
    job: Job[Result] = Job(work, steps)
    # A merge started by something the waiter lets through waits on the spot.
    with waiting_with(None):
        job.start()
        try:
            waiter(job)
        finally:
            if not job.wait(0):
                # The waiter left early (a stop, or its own failure): never return with
                # the work still running under the caller.
                job.stop()
                job.wait()
    result = job.result()
    if state() != before:
        raise Stale
    return result


def layers_state(layers: Sequence[Any]) -> tuple[Any, ...]:
    """What the merge reads from a layer tree, to tell whether it changed meanwhile.

    A plan shares the buffers of the images, so every write to a layer's pixels detaches
    its image and changes `cacheKey`.
    """

    def key(image: Any) -> int | None:
        return None if image is None else image.cacheKey()

    def one(layer: Any) -> tuple[Any, ...]:
        return (
            id(layer),
            getattr(layer, "layer_type", None),
            getattr(layer, "visible", None),
            getattr(layer, "opacity", None),
            getattr(layer, "blend_mode", None),
            getattr(layer, "offset_x", None),
            getattr(layer, "offset_y", None),
            getattr(layer, "transform", None),
            getattr(layer, "_preview_transform", None),
            getattr(layer, "clipping", None),
            getattr(layer, "texture_version", None),
            getattr(layer, "transform_version", None),
            key(getattr(layer, "image", None)),
            key(getattr(layer, "layer_mask", None)),
            getattr(layer, "mask_enabled", None),
            getattr(layer, "filter_type", None),
            len(getattr(layer, "vector_objects", None) or ()),
            layers_state(getattr(layer, "children", None) or ()),
        )

    return tuple(one(layer) for layer in layers)


__all__ = ["Halted", "Job", "Stale", "compute", "layers_state", "waiting_with"]
