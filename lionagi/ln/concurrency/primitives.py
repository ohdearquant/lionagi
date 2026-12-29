# Copyright (c) 2025-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Locks, semaphores, capacity limiters and events for tasks.

``asyncio``'s own lock and semaphore stay with the first event loop that had to wait on them. A `DataLogger` outlives an
``asyncio.run``, so these keep no loop: only a waiting task belongs to one.
"""

from __future__ import annotations

import asyncio
from collections import deque
from typing import Any

__all__ = (
    "Lock",
    "Semaphore",
    "CapacityLimiter",
    "Event",
)

Event = asyncio.Event


class _Places:
    """Places that tasks take, wait for in order, and give back."""

    __slots__ = ("_places", "_taken", "_waiting")

    def __init__(self, places: float) -> None:
        self._places = places
        self._taken = 0
        self._waiting: deque[asyncio.Future[None]] = deque()

    async def acquire(self) -> None:
        if self._places - self._taken >= 1:
            self._taken += 1
            try:
                # Tasks started together take turns, also when a place is free.
                await asyncio.sleep(0)
            except asyncio.CancelledError:
                self._give(1)
                raise
            return
        turn = asyncio.get_running_loop().create_future()
        self._waiting.append(turn)
        try:
            await turn
        except asyncio.CancelledError:
            if turn in self._waiting:
                self._waiting.remove(turn)
            elif not turn.cancelled():  # it was given the place, and leaves without it
                self._give(1)
            raise

    def release(self) -> None:
        self._give(1)

    def _give(self, places: int) -> None:
        self._taken -= places
        while self._waiting and self._places - self._taken >= 1:
            turn = self._waiting.popleft()
            if not turn.done():
                self._taken += 1
                turn.set_result(None)

    async def __aenter__(self) -> Any:
        await self.acquire()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()


class Lock(_Places):
    """A lock that one task holds at a time, and only that task releases."""

    __slots__ = ("_owner",)

    def __init__(self) -> None:
        super().__init__(1)
        self._owner: asyncio.Task[Any] | None = None

    async def acquire(self) -> None:
        task = asyncio.current_task()
        if self._owner is task:
            raise RuntimeError("this task already holds the lock")
        await super().acquire()
        self._owner = task

    def release(self) -> None:
        if self._owner is None or self._owner is not asyncio.current_task():
            raise RuntimeError("this task does not hold the lock")
        self._owner = None
        super().release()


class Semaphore(_Places):
    """``initial_value`` places. A release without an acquire adds one."""

    __slots__ = ()

    def __init__(self, initial_value: int) -> None:
        if initial_value < 0:
            raise ValueError("initial_value must be >= 0")
        super().__init__(initial_value)


class CapacityLimiter(_Places):
    """``total_tokens`` places, a number that can be changed while they are used."""

    __slots__ = ()

    def __init__(self, total_tokens: float) -> None:
        if total_tokens <= 0:
            raise ValueError("total_tokens must be > 0")
        super().__init__(total_tokens)

    def release(self) -> None:
        if not self._taken:
            raise RuntimeError("no token of this limiter is borrowed")
        super().release()

    @property
    def total_tokens(self) -> float:
        return self._places

    @total_tokens.setter
    def total_tokens(self, value: float) -> None:
        if value <= 0:
            raise ValueError("total_tokens must be > 0")
        self._places = value
        self._give(0)

    @property
    def borrowed_tokens(self) -> int:
        return self._taken

    @property
    def available_tokens(self) -> float:
        return self._places - self._taken
