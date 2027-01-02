"""Waiting for work that a cancel of the caller must not cut.

A cancel scope cancels its task again at every wait, so work that is awaited as it is would be cut however often
it is tried. A store may also go on with a write whose caller is gone, on a thread say, and the caller then never
hears that its row was written."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Iterator
from contextlib import contextmanager
from typing import Any, TypeVar

__all__ = ("seen_through", "finished", "loss_logged")

_logger = logging.getLogger(__name__)

_T = TypeVar("_T")


async def seen_through(work: Awaitable[Any]) -> asyncio.CancelledError | None:
    """Waits until `work` is over, whatever cancels the caller meanwhile. Raises what the work raised, and
    answers the last cancel for the caller to raise once it has done what is left to do."""
    task = asyncio.ensure_future(work)
    cancelled: asyncio.CancelledError | None = None
    while not task.done():
        try:
            # not a shield: the loop would report the task's later failure as nobody's (CPython 3.14.7)
            await asyncio.wait((task,))
        except asyncio.CancelledError as e:
            cancelled = e
    task.result()
    return cancelled


async def finished(work: Awaitable[_T]) -> _T:
    """What `work` gives. A cancel that comes before it is over is raised after it."""
    task = asyncio.ensure_future(work)
    cancelled = await seen_through(task)
    if cancelled is not None:
        raise cancelled
    return task.result()


@contextmanager
def loss_logged(what: str) -> Iterator[None]:
    """For the write of how `what` ended, where an error ended it: the caller hears that error, so what the store
    raises is logged. What the store never had, or has closed already, is nothing lost."""
    try:
        yield
    except Exception as e:
        if getattr(e, "kind", None) not in ("not_found", "conflict"):  # of a `StoreError`
            _logger.warning("the store does not say how %s ended", what, exc_info=True)
