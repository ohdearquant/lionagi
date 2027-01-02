"""The bus: events are emitted, and no handler is awaited inline (ADR-0152/C2).

An in-process observer on one event loop. `emit` records the event, calls every matching handler,
and schedules any coroutine a handler returns as a task the bus tracks. A handler that raises is
recorded in `errors`, logged the first time, and never breaks the emitter. `log` holds the last `keep`
events and `errors` the last `keep` failures; a bus with `keep` 0 holds neither, and logs each failure.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

__all__ = (
    "Event",
    "Handler",
    "Bus",
)

_logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Event:
    kind: str
    payload: dict = field(default_factory=dict)
    at: float = field(default_factory=time.time)


Handler = Callable[[Event], "Awaitable[None] | None"]

# the buses whose handler the current context is in, or in a task that a handler started
_HANDLING: ContextVar[tuple[Bus, ...]] = ContextVar("lionagi_bus_handling", default=())


@dataclass(eq=False)
class _Subscription:
    """One registration of a handler; an equal one is another."""

    pattern: str
    handler: Handler
    told: bool = False  # whether the log has a failure of it


class Bus:
    def __init__(self, keep: int = 10_000):
        self._subs: list[_Subscription] = []
        self.log: list[Event] = []
        self.errors: list[tuple[Event, Handler, BaseException]] = []
        self.tasks: set[asyncio.Future] = set()
        self.keep = keep

    @staticmethod
    def matches(pattern: str, kind: str) -> bool:
        return (
            pattern == "*"
            or pattern == kind
            or (pattern.endswith(".") and kind.startswith(pattern))
        )

    def subscribe(self, pattern: str, handler: Handler) -> Callable[[], None]:
        sub = _Subscription(pattern, handler)
        self._subs.append(sub)

        def unsubscribe() -> None:
            if sub in self._subs:
                self._subs.remove(sub)

        return unsubscribe

    def on(self, pattern: str) -> Callable[[Handler], Handler]:
        def deco(fn: Handler) -> Handler:
            self.subscribe(pattern, fn)
            return fn

        return deco

    def emit(self, kind: str, **payload: Any) -> Event:
        event = Event(kind=kind, payload=payload)
        if self.keep:
            self.log.append(event)
            if len(self.log) > self.keep:
                del self.log[: len(self.log) - self.keep]
        # a task copies the context it is made in, also one the handler makes and returns
        token = _HANDLING.set((*_HANDLING.get(), self))
        try:
            for sub in list(self._subs):
                if not self.matches(sub.pattern, kind):
                    continue
                try:
                    result = sub.handler(event)
                except Exception as e:
                    self._failed(event, sub, e)
                    continue
                if inspect.isawaitable(result):
                    self._schedule(event, sub, result)
        finally:
            _HANDLING.reset(token)
        return event

    def _failed(self, event: Event, sub: _Subscription, error: BaseException) -> None:
        # one line for a handler, and not one for each event it fails on
        if not (sub.told and self.keep):
            sub.told = True
            _logger.warning(
                "%r raised on %r; what it raises again is in `errors` alone",
                sub.handler,
                event.kind,
                exc_info=error,
            )
        # bounded like the log: a subscriber failing on every event of a resident agent would
        # otherwise grow this, and each exception keeps its traceback's frames alive
        if self.keep:
            self.errors.append((event, sub.handler, error))
            if len(self.errors) > self.keep:
                del self.errors[: len(self.errors) - self.keep]

    def _schedule(self, event: Event, sub: _Subscription, awaitable: Awaitable[None]) -> None:
        # The awaitable itself is tracked, never a wrapper around it: cancelling a tracked task
        # cancels what the handler returned, and a coroutine cancelled before its first step is
        # closed, where a wrapper cancelled that early would never have awaited it.
        try:
            task = asyncio.ensure_future(awaitable, loop=asyncio.get_running_loop())
        except (
            ValueError
        ) as e:  # a future bound to another loop: recorded, as a handler that raised
            self._failed(event, sub, e)
            return

        def done(task: asyncio.Future) -> None:
            self.tasks.discard(task)
            if not task.cancelled() and isinstance(e := task.exception(), Exception):
                self._failed(event, sub, e)

        self.tasks.add(task)
        task.add_done_callback(done)

    async def drain(self) -> None:
        """Waits for the handlers under way. In one of them it waits for nothing: it would wait for itself."""
        if any(bus is self for bus in _HANDLING.get()):
            return
        while self.tasks:
            await asyncio.gather(*list(self.tasks), return_exceptions=True)
            # A task that finished before drain looked has its done callback queued, and gathering
            # finished tasks may return without yielding; one step lets that callback run.
            await asyncio.sleep(0)

    def events(self, pattern: str = "*") -> list[Event]:
        return [e for e in self.log if self.matches(pattern, e.kind)]
