# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

import asyncio
import logging
from collections import OrderedDict
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from typing_extensions import Self, override

from lionagi.ln.concurrency import Lock, get_cancelled_exc_class, sleep
from lionagi.protocols.generic.event import EventStatus
from lionagi.protocols.types import Executor, Processor

from .connections.api_calling import APICalling

__all__ = (
    "RateLimitedAPIProcessor",
    "RateLimitedAPIExecutor",
    "AdmissionError",
    "RequestExceedsTokenWindow",
)


class AdmissionError(RuntimeError):
    """A request was refused before dispatch."""


class RequestExceedsTokenWindow(AdmissionError):  # noqa: N818
    """The request needs more tokens than a full window provides."""


class _CallQueue(asyncio.Queue):
    """Unbounded FIFO with direct withdrawal by object identity.

    asyncio owns waiting and task accounting. Its _init, _put and _get
    hooks are private, so the queue tests check that it still calls them.
    """

    def _init(self, maxsize: int) -> None:
        if maxsize:
            raise ValueError("The rate limiter requires an unbounded queue")
        self._waiting: OrderedDict[tuple[int, int], APICalling] = OrderedDict()
        self._last: dict[int, int] = {}
        self._queue = self._waiting.values()

    def _put(self, item: APICalling) -> None:
        key = id(item)
        ticket = self._last.get(key, -1) + 1
        self._last[key] = ticket
        self._waiting[key, ticket] = item

    def _get(self) -> APICalling:
        (key, ticket), item = self._waiting.popitem(last=False)
        if ticket == self._last[key]:
            del self._last[key]
        return item

    def _discard(self, item: APICalling) -> bool:
        key = id(item)
        ticket = self._last.pop(key, None)
        if ticket is None:
            return False
        # FIFO gets remove the oldest occurrence, so the remaining tickets
        # for this object are consecutive. Other calls keep their positions.
        while (key, ticket) in self._waiting:
            del self._waiting[key, ticket]
            self.task_done()
            ticket -= 1
        return True


class RateLimitedAPIProcessor(Processor):
    event_type = APICalling

    def __init__(
        self,
        queue_capacity: int,
        capacity_refresh_time: float,
        interval: float | None = None,
        limit_requests: int | None = None,
        limit_tokens: int | None = None,
        concurrency_limit: int | None = None,
    ):
        super().__init__(
            queue_capacity=queue_capacity,
            capacity_refresh_time=capacity_refresh_time,
            concurrency_limit=concurrency_limit,
        )
        self.limit_tokens = limit_tokens
        self.limit_requests = limit_requests
        self.interval = interval or self.capacity_refresh_time
        self._available_requests = self.limit_requests
        self._available_tokens = self.limit_tokens
        self._rate_limit_replenisher_task: asyncio.Task | None = None
        self.queue = _CallQueue()
        self._lock = Lock()
        self._deciding: asyncio.Task | None = None

    async def start_replenishing(self):
        """Start replenishing rate limit capacities at regular intervals. See
        docs/internals/runtime.md for the cancellation-handling rationale."""
        try:
            await self.start()
            while not self.is_stopped():
                await sleep(self.interval)

                # Reset available counters to their configured limits
                async with self._lock:
                    if self.limit_requests is not None:
                        self._available_requests = self.limit_requests
                    if self.limit_tokens is not None:
                        self._available_tokens = self.limit_tokens

                # Re-drive deferred work — forward() is one-shot, so without this drain
                # rate-limited events would sit PENDING until invoke()'s safety timeout.
                if not self.queue.empty():
                    await self.process()

        except get_cancelled_exc_class():
            logging.debug("Rate limit replenisher task cancelled.")
        except Exception as e:
            logging.error(f"Error in rate limit replenisher: {e}")

    @override
    async def stop(self) -> None:
        """Stop the replenishment task; swallows the Python 3.11+ re-raised
        ``CancelledError`` so callers closing multiple iModels don't abort early."""
        if self._rate_limit_replenisher_task:
            self._rate_limit_replenisher_task.cancel()
            try:
                await self._rate_limit_replenisher_task
            except get_cancelled_exc_class():
                pass
            finally:
                self._rate_limit_replenisher_task = None
        await super().stop()

    @override
    @classmethod
    async def create(
        cls,
        queue_capacity: int,
        capacity_refresh_time: float,
        interval: float | None = None,
        limit_requests: int | None = None,
        limit_tokens: int | None = None,
        concurrency_limit: int | None = None,
    ) -> Self:
        self = cls(
            interval=interval,
            queue_capacity=queue_capacity,
            capacity_refresh_time=capacity_refresh_time,
            limit_requests=limit_requests,
            limit_tokens=limit_tokens,
            concurrency_limit=concurrency_limit,
        )
        # TODO: migrate to anyio task group (structured concurrency)
        self._rate_limit_replenisher_task = asyncio.create_task(self.start_replenishing())
        return self

    @override
    @asynccontextmanager
    async def _admission_scope(self) -> AsyncIterator[None]:
        # process() calls the same public permission check as standalone callers.
        # Only the task already deciding this event can reuse its lock.
        task = asyncio.current_task()
        if self._deciding is task:
            yield
            return
        async with self._lock:
            self._deciding = task
            try:
                yield
            finally:
                self._deciding = None

    async def _withdraw(self, call: APICalling) -> bool:
        """Remove only a still-queued call. An admitted call belongs to dispatch."""
        async with self._lock:
            removed = self.queue._discard(call)
            if removed and call.status == EventStatus.PENDING:
                call.status = EventStatus.CANCELLED
            return removed

    @override
    async def request_permission(self, required_tokens: int | None = None, **kwargs: Any) -> bool:
        # No request or token limit is configured, so every event may run. Queue
        # occupancy is not a limit: process() bounds each pass by
        # available_capacity, and a caller can enqueue more than queue_capacity
        # events before that pass begins.
        if self._available_requests is None and self._available_tokens is None:
            return True

        async with self._admission_scope():
            # Check both limits before decrementing either to avoid
            # leaking request budget when token check fails.
            if self._available_requests is not None:
                if self._available_requests < 1:
                    return False

            if self._available_tokens is not None and required_tokens:
                if self._available_tokens < required_tokens:
                    return False

            # Both checks passed — now decrement.
            if self._available_requests is not None:
                self._available_requests -= 1
            if self._available_tokens is not None and required_tokens:
                self._available_tokens -= required_tokens

        return True

    @override
    async def handle_denied(self, event: Any) -> bool:
        """Rate-limit denial is a DEFERRAL, not a rejection: returns ``False`` so
        ``process()`` re-enqueues the event (stays ``PENDING``) instead of terminalizing it."""
        return False


class RateLimitedAPIExecutor(Executor):
    processor_type = RateLimitedAPIProcessor

    def __init__(
        self,
        queue_capacity: int,
        capacity_refresh_time: float,
        interval: float | None = None,
        limit_requests: int | None = None,
        limit_tokens: int | None = None,
        strict_event_type: bool = False,
        concurrency_limit: int | None = None,
    ):
        config = {
            "queue_capacity": queue_capacity,
            "capacity_refresh_time": capacity_refresh_time,
            "interval": interval,
            "limit_requests": limit_requests,
            "limit_tokens": limit_tokens,
            "concurrency_limit": concurrency_limit,
        }
        super().__init__(processor_config=config, strict_event_type=strict_event_type)
        self.config = config
        self.interval = interval
        self.limit_requests = limit_requests
        self.limit_tokens = limit_tokens
        self.concurrency_limit = concurrency_limit or queue_capacity
