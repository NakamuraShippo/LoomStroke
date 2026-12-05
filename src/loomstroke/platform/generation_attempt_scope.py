"""Scope provider retries to the number approved by a batch caller."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

_single_attempt = ContextVar("single_provider_attempt", default=False)


@contextmanager
def single_provider_attempt() -> Iterator[None]:
    """The caller handles retries. Child asyncio tasks inherit this limit."""
    scope = _single_attempt.set(True)
    try:
        yield
    finally:
        _single_attempt.reset(scope)


def provider_retries_allowed() -> bool:
    return not _single_attempt.get()
