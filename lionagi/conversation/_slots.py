"""Places taken one after another, in the order they were asked for: the calls one model has in flight at
once in the process (ADR-0158 D6), and the chats of one Branch, of which one runs at a time (D4)."""

from __future__ import annotations

import asyncio
import threading
from collections import deque

__all__ = ("Slots",)


class Slots:
    """`limit` places. The callers may run on different event loops, which an `asyncio.Semaphore` does not
    allow."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self._taken = 0
        self._waiting: deque[asyncio.Future[None]] = deque()
        self._lock = threading.Lock()

    async def take(self) -> None:
        with self._lock:
            if self._taken < self.limit:
                self._taken += 1
                return
            turn = asyncio.get_running_loop().create_future()
            self._waiting.append(turn)
        try:
            await turn
        except asyncio.CancelledError:
            with self._lock:
                waiting = turn in self._waiting
                if waiting:
                    self._waiting.remove(turn)
            if not waiting:  # the place was already on its way here
                self.release()
            raise

    def release(self) -> None:
        with self._lock:
            while self._waiting:
                turn = self._waiting.popleft()
                try:
                    turn.get_loop().call_soon_threadsafe(_given, turn)
                except RuntimeError:  # its loop is closed, so nothing waits there any more
                    continue
                return
            self._taken -= 1

    async def __aenter__(self) -> None:
        await self.take()

    async def __aexit__(self, *exc: object) -> None:
        self.release()


def _given(turn: asyncio.Future[None]) -> None:
    if not turn.done():
        turn.set_result(None)
