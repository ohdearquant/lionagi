# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Async batch processing with retry, timeout, and concurrency control."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass
from functools import partial
from inspect import isawaitable, iscoroutine
from typing import Any

from ._list_call import _as_answer, _as_items, _one_function
from .concurrency import (
    Semaphore,
    create_task_group,
    is_coro_func,
    move_on_after,
    run_sync,
)
from .types import Params, T, Unset, not_sentinel

__all__ = (
    "alcall",
    "AlcallParams",
)


async def _call_with_timeout(
    func: Callable,
    item: Any,
    is_coro: bool,
    timeout: float | None,
) -> Any:
    """What the function gives for the item, within the timeout. What it returns to be awaited is awaited."""
    # What the thread did, also after the timeout.
    ended: list[tuple[Any, BaseException | None]] = []

    def call() -> None:
        try:
            ended.append((func(item), None))
        except BaseException as exc:  # noqa: BLE001 - raised below
            ended.append((None, exc))

    with move_on_after(timeout):
        if is_coro:
            return await func(item)
        await run_sync(call)
        result, error = ended[0]
        if error is None and isawaitable(result):
            return await result
    # The timeout cannot interrupt a thread. What it returned or raised late still counts, as alcall says.
    if ended:
        result, error = ended.pop()
        if error is not None:
            raise error
        if not isawaitable(result):
            return result
        if iscoroutine(result):
            result.close()  # the thread gave it after the timeout, and nothing has awaited it
    raise TimeoutError(f"Function call timed out after {timeout}s")


async def _execute_with_retry(
    func: Callable,
    item: Any,
    *,
    is_coro: bool,
    timeout: float | None,
    initial_delay: float,
    backoff: float,
    max_attempts: int,
    default: Any,
) -> Any:
    """Execute function with exponential backoff retry; returns the result or the
    default. Cancellation is never retried (respects structured concurrency)."""
    attempts = 0
    current_delay = initial_delay

    while True:
        try:
            return await _call_with_timeout(func, item, is_coro, timeout)

        except Exception:
            attempts += 1
            if attempts <= max_attempts:
                if current_delay:
                    await asyncio.sleep(current_delay)
                    current_delay *= backoff
            else:
                if not_sentinel(default):
                    return default
                raise


async def alcall(
    input_: list[Any],
    func: Callable[..., T],
    /,
    *,
    input_flatten: bool = False,
    input_dropna: bool = False,
    input_unique: bool = False,
    input_flatten_tuple_set: bool = False,
    output_flatten: bool = False,
    output_dropna: bool = False,
    output_unique: bool = False,
    output_flatten_tuple_set: bool = False,
    delay_before_start: float = 0,
    retry_initial_delay: float = 0,
    retry_backoff: float = 1,
    retry_default: Any = Unset,
    retry_timeout: float | None = None,
    retry_attempts: int = 0,
    max_concurrent: int | None = None,
    throttle_period: float | None = None,
    return_exceptions: bool = False,
    **kwargs: Any,
) -> list[T | BaseException]:
    """Apply func to each item concurrently with retry, timeout, and concurrency controls; return ordered results.

    ``retry_timeout`` ends a coroutine function's call when it expires. A synchronous
    ``func`` runs in a worker thread that the timeout cannot interrupt: the call ends
    when the thread returns, and returns that result or error even after the timeout.
    A coroutine that it returned is awaited within the same timeout.
    """
    func = _one_function(func)
    output = {
        "flatten": output_flatten,
        "dropna": output_dropna,
        "unique": output_unique,
        "flatten_tuple_set": output_flatten_tuple_set,
    }
    _as_answer([], **output)  # options that do not go together are refused before the first call
    input_ = _as_items(
        input_,
        flatten=input_flatten,
        dropna=input_dropna,
        unique=input_unique,
        flatten_tuple_set=input_flatten_tuple_set,
    )

    if delay_before_start:
        await asyncio.sleep(delay_before_start)

    semaphore = Semaphore(max_concurrent) if max_concurrent else None
    is_coro = is_coro_func(func)
    called = partial(func, **kwargs)  # bound here, so that no name of an argument is taken
    out: list[Any] = [None] * len(input_)
    failed: list[BaseException] = []

    async def task_wrapper(item: Any, idx: int) -> None:
        try:
            async with semaphore or nullcontext():
                result = await _execute_with_retry(
                    called,
                    item,
                    is_coro=is_coro,
                    timeout=retry_timeout,
                    initial_delay=retry_initial_delay,
                    backoff=retry_backoff,
                    max_attempts=retry_attempts or 0,
                    default=retry_default,
                )
            out[idx] = result
        except BaseException as exc:
            if not return_exceptions:
                failed.append(exc)
                raise
            out[idx] = exc

    try:
        async with create_task_group() as tg:
            for idx, item in enumerate(input_):
                tg.start_soon(task_wrapper, item, idx)
                if throttle_period and idx < len(input_) - 1:
                    await asyncio.sleep(throttle_period)
    except BaseExceptionGroup as eg:
        # With return_exceptions no call raises, and none comes here.
        _, rest = eg.split(asyncio.CancelledError)
        if rest is None:
            raise
        # Unwrap single-exception groups for ergonomic catching
        if len(rest.exceptions) == 1:
            raise rest.exceptions[0] from rest
        raise rest from eg
    if failed:  # a call was cancelled and this one was not, which ends the group without an error
        raise failed[0]

    return _as_answer(out, **output)


@dataclass(slots=True, init=False, frozen=True, eq=False)
class AlcallParams(Params):
    # input processing
    input_flatten: bool
    input_dropna: bool
    input_unique: bool
    input_flatten_tuple_set: bool

    # output processing
    output_flatten: bool
    output_dropna: bool
    output_unique: bool
    output_flatten_tuple_set: bool

    # retry and timeout
    delay_before_start: float
    retry_initial_delay: float
    retry_backoff: float
    retry_default: Any
    retry_timeout: float
    retry_attempts: int

    # concurrency and throttling
    max_concurrent: int
    throttle_period: float
    return_exceptions: bool

    kw: dict[str, Any] = Unset

    async def __call__(self, input_: list[Any], func: Callable[..., T], **kw) -> list[T]:
        kwargs = {**self.default_kw(), **kw}
        return await alcall(input_, func, **kwargs)
