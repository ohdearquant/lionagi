"""One operation of a Branch, as one run that the program drives (ADR-0159 D2)."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import aclosing
from functools import partial
from typing import TYPE_CHECKING, Any

from lionagi.runtime.actor import Profile, RunRequest

from ._chat import Admission, actor_of, admitted, inside, lent, working
from ._turns import over, words

if TYPE_CHECKING:
    from .branch import Branch

__all__ = ("operation", "streamed")

_logger = logging.getLogger(__name__)
_END = object()


async def operation(
    branch: Branch,
    name: str,
    asked: Any,
    call: Callable[[], Awaitable[Any]],
    *,
    observed: bool = False,
) -> Any:
    """What `call` returns, as the output of a run of the profile `operation.<name>` that was `asked` this.

    The Branch is held until the call is over and its messages are recorded, and each model turn made in it
    is a step of the run. Inside another operation on the same Branch it is part of that one's run and opens
    none; inside a chat it is a step of the chat.
    With `observed`, the Session's observers hear it start and end.
    """
    async with admitted(branch) as admission:
        if observed:
            call = partial(_observed, branch, call)
        if admission.work is not None:
            return await call()
        profile, text = Profile(f"operation.{name}"), words(asked)
        request = RunRequest(inputs=(text,) if text else (), step=admission.step(profile.name))
        async with actor_of(branch).work(profile, request) as run:
            with working(admission, run) as admission:
                try:
                    run.output = await call()
                finally:  # the messages of a turn are on the Branch, whatever came after it
                    await over(branch, admission)
        return run.output


async def streamed(
    branch: Branch, name: str, asked: Any, make: Callable[[], AsyncGenerator[Any, None]]
) -> AsyncGenerator[Any, None]:
    """The items `make` gives, each as it comes, as an operation whose output is the last of them.

    The operation runs in a task of its own and goes on to the next item when that is asked for. It holds the
    Branch meanwhile, and what is called on the Branch as the program handles an item is part of it.
    Closing this before the end cancels the operation, and returns once that has ended.
    """
    items: asyncio.Queue[Any] = asyncio.Queue()
    more = asyncio.Semaphore(0)
    admission: Admission | None = None

    async def call() -> Any:
        nonlocal admission
        admission, item = inside(branch), None
        async with aclosing(make()) as made:
            async for item in made:
                items.put_nowait(item)
                await more.acquire()
        return item

    async def drive() -> None:
        try:
            await operation(branch, name, asked, call)
        finally:
            items.put_nowait(_END)

    task = asyncio.create_task(drive())
    try:
        while (item := await items.get()) is not _END:
            with lent(admission):
                yield item
            more.release()
        await task
    finally:
        if not task.done():
            task.cancel()
            await asyncio.wait({task})
            if not task.cancelled() and (error := task.exception()) is not None:
                raise error


async def _observed(branch: Branch, call: Callable[[], Awaitable[Any]]) -> Any:
    if branch._observer is None:
        return await call()
    from lionagi.session.signal import RunFailed, RunStart, build_run_end

    await _tell(branch, RunStart())
    started = time.monotonic()
    try:
        output = await call()
    except BaseException as e:
        await branch.drain_signals()
        await _tell(branch, RunFailed(data=e))
        raise
    await branch.drain_signals()
    took = (time.monotonic() - started) * 1000
    await _tell(branch, build_run_end(branch, duration_ms=took, result=output))
    return output


async def _tell(branch: Branch, signal: Any) -> None:
    """An observer that raises changes nothing of what it hears of."""
    try:
        await branch.emit(signal)
    except Exception:
        _logger.exception("an observer raised as it was told %s", type(signal).__name__)
