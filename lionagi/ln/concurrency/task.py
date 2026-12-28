# Copyright (c) 2025-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Tasks that end together, inside a scope that cancels them.

Not ``asyncio.TaskGroup``, for two reasons. On Python 3.11 and 3.12 a failure in it leaves its host counted as
cancelled, and a timeout around it then no longer knows its own cancellation. And it goes on when one of its tasks
is cancelled by itself, so whatever waits for that task's work would run without it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from typing import Any

from .cancel import CancelScope

__all__ = (
    "TaskGroup",
    "create_task_group",
)


class TaskGroup:
    """Structured concurrency task group; obtain via create_task_group(), not directly."""

    __slots__ = (
        "_tasks",
        "_errors",
        "_joined",
        "_stopping",
        "_over",
        "_cancelled",
        "_before",
        "cancel_scope",
    )

    def __init__(self) -> None:
        self._tasks: set[asyncio.Task[Any]] = set()
        self._errors: list[BaseException] = []
        self._joined: asyncio.Future[None] | None = None  # while the block waits for its tasks
        self._stopping = False
        self._over = False
        self._cancelled = False  # the block was cancelled, by the scope or from outside
        self._before = 0  # how often the host had been cancelled when it came in
        self.cancel_scope = CancelScope()  # .cancel() ends the block and every task of the group

    async def __aenter__(self) -> TaskGroup:
        self.cancel_scope.__enter__()
        self._before = asyncio.current_task().cancelling()
        return self

    # Written out, not with contextlib: its frame holds the block's error, and only the collector would free that.
    async def __aexit__(self, exc_type: Any, error: BaseException | None, traceback: Any) -> bool:
        try:
            await self._end(error)
        except BaseException as exc:
            if self.cancel_scope.__exit__(type(exc), exc, None):
                return True
            host = asyncio.current_task()
            if (
                self._cancelled
                and isinstance(exc, BaseExceptionGroup)
                and host.cancelling() > self._before
            ):
                # Something outside cancelled the host as well, and the errors are raised in place of that. It is
                # cancelled again, at its next wait, or code that handles the errors would go on for good.
                host.get_loop().call_soon(_cancel_again, host, self._before)
            if exc is not error:
                raise
            exc.__traceback__ = traceback
            return False
        finally:
            host = None  # as in _end: the host keeps what it was cancelled with
        self.cancel_scope.__exit__(None, None, None)
        return False

    def start_soon(
        self,
        func: Callable[..., Coroutine[Any, Any, Any]],
        *args: Any,
        name: str | None = None,
    ) -> None:
        """Schedule a task without waiting for it to start. In a group that is ending it never starts."""
        if self._over:
            raise RuntimeError("this task group is over")
        if self._stopping or self.cancel_scope.cancel_called:
            return
        task = asyncio.get_running_loop().create_task(func(*args), name=name)
        self._tasks.add(task)
        task.add_done_callback(self._ended)

    def _ended(self, task: asyncio.Task[Any]) -> None:
        self._tasks.discard(task)
        if not self._tasks and self._joined is not None and not self._joined.done():
            self._joined.set_result(None)
        if not task.cancelled():
            error = task.exception()
            if error is None:
                return
            self._errors.append(error)
        if not self._stopping:
            self._stop()
            self.cancel_scope.cancel()

    def _stop(self) -> None:
        self._stopping = True
        for task in self._tasks:
            task.cancel()

    async def _end(self, error: BaseException | None) -> None:
        """Wait for the tasks after the block, which ended with *error*, and raise what the group ended with."""
        cancelled = error if isinstance(error, asyncio.CancelledError) else None
        if error is not None:
            if cancelled is None:
                self._errors.append(error)
            if not self._stopping:
                self._stop()
        while self._tasks:
            self._joined = asyncio.get_running_loop().create_future()
            try:
                await self._joined
            except asyncio.CancelledError as exc:
                cancelled = cancelled or exc
                if not self._stopping:
                    self._stop()
        self._over = True
        self._cancelled = cancelled is not None
        errors, self._errors = self._errors, []
        try:
            if errors:
                raise BaseExceptionGroup("unhandled errors in a TaskGroup", errors) from None
            if cancelled is not None:
                raise cancelled
        finally:
            # An exception that a frame of its own traceback holds is freed only by the collector.
            del cancelled


def _cancel_again(host: asyncio.Task[Any], before: int) -> None:
    """Runs while the host waits. A timeout or a scope around the group has taken its own cancellation back by then."""
    if host.cancelling() > before:
        host.uncancel()
        host.cancel()


def create_task_group() -> TaskGroup:
    """Async context manager yielding a TaskGroup; all tasks complete before exit."""
    return TaskGroup()
