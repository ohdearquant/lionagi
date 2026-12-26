"""Places taken one after another, in the order they were asked for: the calls one model has in flight at
once in the process (ADR-0158 D6), and the chats of one Branch, of which one runs at a time (D4)."""

from __future__ import annotations

import asyncio
import threading
from collections import deque
from collections.abc import Iterable

__all__ = ("Slots",)


class _Waiter:
    """A call that waits for the first place free among `places`."""

    __slots__ = ("given", "places", "turn")

    def __init__(self, places: tuple[Slots, ...]) -> None:
        self.places = places
        self.given: Slots | None = None
        self.turn = asyncio.get_running_loop().create_future()

    def leave(self) -> None:
        for place in self.places:
            if self in place._waiting:
                place._waiting.remove(self)


class Slots:
    """`limit` places. The callers may run on different event loops, which an `asyncio.Semaphore` does not
    allow."""

    def __init__(self, limit: int, of: Slots | None = None) -> None:
        self.limit = limit
        self.of = of  # what the one place of these was taken from, when it is lent
        self.whole: Slots = self if of is None else of.whole
        self._taken = 0
        self._waiting: deque[_Waiter] = deque()
        self._lock = threading.Lock() if of is None else of._lock  # a call may wait for both

    def lend(self) -> Slots:
        """The place a caller took here, for the calls it waits for, one at a time. `end` gives it back."""
        return Slots(1, of=self)

    def end(self) -> None:
        """The caller that lent this is done. A call that still has the place keeps it, and releases it for
        both."""
        with self._lock:
            self.limit = 0
            taken = self._taken
        if not taken:
            self.of.release()

    async def take(self, lent: Iterable[Slots] = ()) -> Slots:
        """The first of the `lent` places and these to be free, which the caller releases."""
        places = (*lent, self)
        with self._lock:
            for place in places:
                if place._taken < place.limit:
                    place._taken += 1
                    return place
            waiter = _Waiter(places)
            for place in places:
                place._waiting.append(waiter)
        try:
            await waiter.turn
        except asyncio.CancelledError:
            with self._lock:
                waiter.leave()
            if waiter.given is not None:  # the place was already on its way here
                waiter.given.release()
            raise
        return waiter.given

    def release(self) -> None:
        with self._lock:
            while self._waiting and self.limit:  # none once it is lent no more
                waiter = self._waiting[0]
                waiter.leave()
                try:
                    waiter.turn.get_loop().call_soon_threadsafe(_given, waiter.turn)
                except RuntimeError:  # its loop is closed, so nothing waits there any more
                    continue
                waiter.given = self
                return
            self._taken -= 1
            ended = not self.limit
        if ended:
            self.of.release()

    async def __aenter__(self) -> None:
        await self.take()

    async def __aexit__(self, *exc: object) -> None:
        self.release()


def _given(turn: asyncio.Future[None]) -> None:
    if not turn.done():
        turn.set_result(None)
