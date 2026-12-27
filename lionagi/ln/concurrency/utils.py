# Copyright (c) 2025-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Callable
from functools import partial
from typing import Any, TypeVar, cast

import anyio
import anyio.to_thread
from sniffio import current_async_library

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


class _WorkerAdmission:
    """Shield the caller's scope after the worker has borrowed a real token.

    This works because AnyIO's to_thread.run_sync uses its limiter only as an
    async context manager, a contract guarded by the native-cancellation test.
    """

    def __init__(
        self,
        limiter: anyio.CapacityLimiter,
        borrower: object,
        caller_scope: anyio.CancelScope,
    ):
        self.limiter = limiter
        self.borrower = borrower
        self.caller_scope = caller_scope

    async def __aenter__(self) -> None:
        await anyio.lowlevel.checkpoint_if_cancelled()
        try:
            self.limiter.acquire_on_behalf_of_nowait(self.borrower)
        except anyio.WouldBlock:
            await self.limiter.acquire_on_behalf_of(self.borrower)
        self.caller_scope.shield = True

    async def __aexit__(self, *_exc: object) -> None:
        self.limiter.release_on_behalf_of(self.borrower)


async def _run_sync_shielded(
    func: Callable[..., R], args: tuple[Any, ...], limiter: anyio.CapacityLimiter | None
) -> R:
    actual_limiter = (
        limiter if limiter is not None else anyio.to_thread.current_default_thread_limiter()
    )
    settled = anyio.Event()
    results: list[R] = []
    errors: list[BaseException] = []

    async with anyio.create_task_group() as group:
        with anyio.CancelScope() as caller_scope:
            admission = cast(
                anyio.CapacityLimiter,
                _WorkerAdmission(actual_limiter, asyncio.current_task(), caller_scope),
            )

            async def invoke() -> None:
                try:
                    results.append(await anyio.to_thread.run_sync(func, *args, limiter=admission))
                except BaseException as exc:
                    errors.append(exc)
                finally:
                    if caller_scope.shield:
                        # Shield group teardown after an active call. While running,
                        # the worker can still see enclosing scope cancellation.
                        group.cancel_scope.shield = True
                    settled.set()

            # The child inherits the group's scope, independently of the caller's
            # admission shield. Native task cancellation unwinds the group and cancels
            # the child through AnyIO, which shields the active worker's token.
            group.start_soon(invoke)
            await settled.wait()

    if errors:
        raise errors[0]
    return results[0]


async def run_sync(
    func: Callable[..., R],
    *args: Any,
    abandon_on_cancel: bool = False,
    limiter: CapacityLimiter | None = None,
    **kwargs: Any,
) -> R:
    """Run a synchronous callable in an AnyIO worker thread.

    Other keyword arguments belong to the callable. Prebind them with
    ``functools.partial`` when the callable itself needs a keyword named
    ``abandon_on_cancel`` or ``limiter``.

    The default shields the active worker wait through settlement. Native asyncio
    task cancellation propagates after the worker finishes. AnyIO scope cancellation
    still leaves an active worker's result or error available to the caller.
    Waiting for admission can be cancelled before the callable starts.
    With ``abandon_on_cancel=True``, cancellation stops waiting but leaves the
    thread running, discarding its eventual result or error. ``limiter`` selects an
    ln capacity limiter instead of AnyIO's default. On asyncio, abandoning the
    wait releases its token; on Trio, the token stays borrowed until the worker
    finishes.
    """
    if limiter is not None and not isinstance(limiter, CapacityLimiter):
        raise TypeError("limiter must be a lionagi.ln.concurrency.CapacityLimiter or None")
    if type(abandon_on_cancel) is not bool:
        raise TypeError("abandon_on_cancel must be a bool")
    if kwargs:
        func = partial(func, **kwargs)
    backend_limiter = limiter._lim if limiter is not None else None
    if not abandon_on_cancel and current_async_library() == "asyncio":
        return await _run_sync_shielded(func, args, backend_limiter)
    return await anyio.to_thread.run_sync(
        func,
        *args,
        abandon_on_cancel=abandon_on_cancel,
        limiter=backend_limiter,
    )


async def maybe_await(result: Any, *, classifier: Callable[[Any], bool] | None = None) -> Any:
    """Await one result if the selected classifier accepts it; otherwise return it unchanged."""
    predicate = inspect.isawaitable if classifier is None else classifier
    if predicate(result):
        return await result
    return result


async def sleep(seconds: float) -> None:
    await anyio.sleep(seconds)


def current_time() -> float:
    return anyio.current_time()
