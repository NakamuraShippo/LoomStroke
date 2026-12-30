"""Finish one acquired job's stop request before releasing its generation slot."""

from __future__ import annotations

import asyncio
import contextlib
import logging

from .gateway_protocol import JobHandle

logger = logging.getLogger(__name__)
_STOP_TIMEOUT_SECONDS = 5.0


async def _cancel_acquired_job(handle: JobHandle, *, timeout_s: float | None = None) -> None:
    """Give one best-effort stop request a bounded time to finish.

    The caller still owns its semaphore/lock and re-raises its original
    CancelledError afterwards. Repeated caller cancellations do not shorten
    the deadline or cancel the stop request early.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + (_STOP_TIMEOUT_SECONDS if timeout_s is None else timeout_s)
    stop = asyncio.create_task(handle.cancel())
    while not stop.done():
        remaining = deadline - loop.time()
        if remaining <= 0:
            break
        try:
            # wait() does not cancel its child or wait for it to acknowledge a timeout.
            await asyncio.wait({stop}, timeout=remaining)
        except asyncio.CancelledError:
            continue
        break
    if not stop.done():
        stop.add_done_callback(_observe_timed_out_stop)
        stop.cancel()
        logger.warning("AI Effect job stop request timed out")
        # Let the hung stop request receive its cancellation once; do not
        # wait for it to finish (it may ignore the cancellation).
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.sleep(0)
        return
    _report_stop_failure(stop)


def _observe_timed_out_stop(stop: asyncio.Task[None]) -> None:
    if not stop.cancelled():
        _report_stop_failure(stop)


def _report_stop_failure(stop: asyncio.Task[None]) -> None:
    try:
        stop.result()
    except (Exception, asyncio.CancelledError):
        # Backend exception text may contain request or credential details.
        logger.warning("AI Effect job stop request did not complete successfully")
