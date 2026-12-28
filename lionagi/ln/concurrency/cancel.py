# Copyright (c) 2025-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""A block of code that can be cancelled, by a call or by a deadline."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

__all__ = (
    "CancelScope",
    "fail_after",
    "move_on_after",
)


class CancelScope:
    """The code inside ``with CancelScope() as scope:``, which ``scope.cancel()`` or the deadline ends.

    The cancellation is the task's own (``asyncio.Task.cancel``), once: code inside that catches it and goes on
    is not cancelled again. The scope ends it on the way out, unless something else cancelled the task as well.
    ``deadline`` is a time of the event loop's clock, as ``current_time()`` gives it.
    """

    __slots__ = (
        "_deadline",
        "_task",
        "_before",
        "_timer",
        "_next",
        "_sent",
        "_over",
        "cancel_called",
        "cancelled_caught",
    )

    def __init__(self, *, deadline: float = math.inf) -> None:
        self._deadline = deadline
        self._task: asyncio.Task[Any] | None = None
        self._before = 0  # how often the task had been cancelled when it came in
        self._timer: asyncio.TimerHandle | None = None
        self._next: asyncio.Handle | None = None
        self._sent = False
        self._over = False
        self.cancel_called = False
        self.cancelled_caught = False

    @property
    def deadline(self) -> float:
        return self._deadline

    def cancel(self) -> None:
        """Cancel the code inside, at its next wait. Before the block it cancels what will be inside; after it, nothing."""
        if self.cancel_called or self._over:
            return
        self.cancel_called = True
        if self._task is None:
            return
        if self._task is asyncio.current_task():
            # A task that cancels itself is cancelled at its next wait even when that comes after the block. A
            # callback runs only while the task waits, and leaving the block drops it.
            self._next = self._task.get_loop().call_soon(self._send)
        else:
            self._send()

    def _send(self) -> None:
        self._sent = True
        self._task.cancel()

    def __enter__(self) -> CancelScope:
        if self._task is not None or self._over:
            raise RuntimeError("a CancelScope is entered once")
        task = asyncio.current_task()
        if task is None:
            raise RuntimeError("a CancelScope is entered inside a task")
        self._task = task
        self._before = task.cancelling()
        loop = task.get_loop()
        if self.cancel_called:
            self._next = loop.call_soon(self._send)
        elif self._deadline <= loop.time():
            self.cancel()
        elif self._deadline != math.inf:
            self._timer = loop.call_at(self._deadline, self._expire)
        return self

    def _expire(self) -> None:
        loop = self._task.get_loop()
        if loop.time() < self._deadline:  # a timer may run early, by the resolution of the clock
            self._timer = loop.call_at(self._deadline, self._expire)
        else:
            self.cancel()

    def __exit__(self, exc_type: type[BaseException] | None, exc: Any, tb: Any) -> bool:
        task, self._task, self._over = self._task, None, True
        for handle in (self._timer, self._next):
            if handle is not None:
                handle.cancel()
        self._timer = self._next = None
        if not self._sent:
            return False
        alone = task.uncancel() <= self._before
        if alone and exc_type is not None and issubclass(exc_type, asyncio.CancelledError):
            self.cancelled_caught = True
        return self.cancelled_caught


def _until(seconds: float | None) -> CancelScope:
    if seconds is None:
        return CancelScope()
    return CancelScope(deadline=asyncio.get_running_loop().time() + seconds)


@contextmanager
def fail_after(seconds: float | None) -> Iterator[CancelScope]:
    """Context manager that raises TimeoutError after seconds (None = no timeout, still cancellable)."""
    with _until(seconds) as scope:
        yield scope
    if scope.cancelled_caught and asyncio.get_running_loop().time() >= scope.deadline:
        raise TimeoutError


@contextmanager
def move_on_after(seconds: float | None) -> Iterator[CancelScope]:
    """Context manager that silently cancels after seconds; check scope.cancelled_caught on exit."""
    with _until(seconds) as scope:
        yield scope
