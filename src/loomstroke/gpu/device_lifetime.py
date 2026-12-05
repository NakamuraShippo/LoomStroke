"""Dispose of a device after its owner and any active GPU work let it go."""

from collections.abc import Callable, Iterable
from concurrent.futures import Future
from typing import Any


def destroy_owned_device(device: Any) -> None:
    """Stop the poller and release a device created by the caller."""
    destroy = getattr(device, "destroy", None)
    if not callable(destroy):
        return
    try:
        destroy()
    finally:
        # In pinned wgpu-py 0.31.0, destroy() stops polling but the native
        # device and queue handles retain the D3D12 heaps until _release().
        # Both Python wrappers are cyclic and can outlive the presenter.
        if type(device).__module__ == "wgpu.backends.wgpu_native._api":
            release = getattr(device, "_release", None)
            if callable(release):
                release()


def release_after_compile(job: Future[None] | None, release: Callable[[], None]) -> None:
    """Do not interrupt an in-flight style compilation or block the UI."""
    if job is None:
        release()
    else:
        job.add_done_callback(lambda completed: release())


def release_after_compiles(
    jobs: Iterable[Future[None] | None], release: Callable[[], None]
) -> None:
    """Wait for every projection sharing the device without blocking the caller."""
    remaining = iter(jobs)

    def release_when_ready(_completed: Future[None] | None = None) -> None:
        for job in remaining:
            if job is not None and not job.done():
                job.add_done_callback(release_when_ready)
                return
        release()

    release_when_ready()
