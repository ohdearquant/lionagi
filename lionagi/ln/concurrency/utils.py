# Copyright (c) 2025-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import inspect
import threading
from collections.abc import Callable
from functools import partial
from typing import Any, TypeVar

from .primitives import CapacityLimiter

R = TypeVar("R")
__all__ = (
    "is_coro_func",
    "maybe_await",
    "run_sync",
    "sleep",
    "current_time",
)


def is_coro_func(func: Callable[..., Any]) -> bool:
    """Recognize coroutine functions, methods and async callable instances."""
    # Not cached: a cache keyed on a bound method or a closure keeps its owner alive.
    while isinstance(func, partial):
        func = func.func
    if inspect.iscoroutinefunction(func):
        return True
    return callable(func) and inspect.iscoroutinefunction(
        getattr(type(func), "__call__", None)  # noqa: B004 - inspect the call slot after callable().
    )


async def _in_thread(call: Callable[[], R], abandon_on_cancel: bool) -> R:
    # A scope that is over already cancels at the first wait, and that comes before the callable starts.
    await asyncio.sleep(0)
    loop = asyncio.get_running_loop()
    context = contextvars.copy_context()
    # Taken once: by the worker when it starts, or by a cancelled caller, and then it never does.
    start = threading.Lock()
    outcomes: list[tuple[Any, BaseException | None]] = []
    waiter: asyncio.Future[None] | None = None

    def wake() -> None:
        if waiter is not None and not waiter.done():
            waiter.set_result(None)

    def work() -> None:
        if not start.acquire(blocking=False):
            return
        try:
            outcomes.append((context.run(call), None))
        except BaseException as exc:  # noqa: BLE001 - the caller raises it
            outcomes.append((None, exc))
        with contextlib.suppress(RuntimeError):  # the caller did not wait, and its loop is closed
            loop.call_soon_threadsafe(wake)

    if abandon_on_cancel:
        # Not of the executor: when the loop ends it waits for those threads.
        threading.Thread(target=work, name="lionagi-run-sync").start()
    else:
        loop.run_in_executor(None, work)
    cancelled = error = None
    try:
        while not outcomes:
            # Not asyncio.wait: on Python 3.14 its frame holds the task, and the task what it was cancelled with.
            waiter = loop.create_future()
            try:
                await waiter
            except asyncio.CancelledError as exc:
                never_started = start.acquire(blocking=False)  # and now it never will
                if never_started or abandon_on_cancel:
                    raise
                cancelled = cancelled or exc
        if cancelled is not None:
            raise cancelled
        value, error = outcomes.pop()
        if error is not None:
            raise error
        return value
    finally:
        # An exception that a frame of its own traceback holds is freed only by the collector.
        del cancelled, error


async def run_sync(
    func: Callable[..., R],
    *args: Any,
    abandon_on_cancel: bool = False,
    limiter: CapacityLimiter | None = None,
    **kwargs: Any,
) -> R:
    """Run a synchronous callable in a worker thread of the event loop's default executor.

    Other keyword arguments belong to the callable. Prebind them with
    ``functools.partial`` when the callable itself needs a keyword named
    ``abandon_on_cancel`` or ``limiter``.

    A thread cannot be interrupted. A caller cancelled before the callable starts
    leaves at once, and the callable never runs. After that it waits for the callable
    to end and is then cancelled: what the callable returned or raised is dropped.
    With ``abandon_on_cancel=True`` the callable has a thread of its own: the caller
    leaves at once and the thread runs on.
    ``limiter`` holds one of its tokens while the caller waits.
    """
    if limiter is not None and not isinstance(limiter, CapacityLimiter):
        raise TypeError("limiter must be a lionagi.ln.concurrency.CapacityLimiter or None")
    if type(abandon_on_cancel) is not bool:
        raise TypeError("abandon_on_cancel must be a bool")
    async with contextlib.nullcontext() if limiter is None else limiter:
        return await _in_thread(partial(func, *args, **kwargs), abandon_on_cancel)


async def maybe_await(result: Any, *, classifier: Callable[[Any], bool] | None = None) -> Any:
    """Await one result if the selected classifier accepts it; otherwise return it unchanged."""
    predicate = inspect.isawaitable if classifier is None else classifier
    if predicate(result):
        return await result
    return result


async def sleep(seconds: float) -> None:
    await asyncio.sleep(seconds)


def current_time() -> float:
    """The running event loop's clock, in seconds."""
    return asyncio.get_running_loop().time()
