"""One operation of a Branch, as one run that the program drives (ADR-0159 D2)."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import AsyncGenerator, Awaitable, Callable, Coroutine
from contextlib import aclosing, nullcontext
from functools import partial
from typing import TYPE_CHECKING, Any

from lionagi.runtime.actor import Profile, RunRequest

from ._chat import Admission, actor_of, admitted, inside, lent, working
from ._turns import over, words

if TYPE_CHECKING:
    from .branch import Branch

__all__ = ("Feed", "announced", "given", "named_operation", "operation", "streamed")

_logger = logging.getLogger(__name__)
_END = object()
_UNFIT = re.compile(r"[^A-Za-z0-9_.-]|\.(?=\.)")  # for a profile's name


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
            call = partial(announced, branch, call)
        if admission.work is not None:
            return await call()
        actor, text = actor_of(branch, runs=True), words(asked)
        # what the Branch may do, each operation of it may
        profile = Profile(f"operation.{name}", privileges=actor.privileges)
        request = RunRequest(inputs=(text,) if text else (), step=admission.step(profile.name))
        async with actor.work(profile, request) as run:
            with working(admission, run) as admission:
                try:
                    run.output = await call()
                finally:  # the messages of a turn are on the Branch, whatever came after it
                    await over(branch, admission)
        return run.output


def named_operation(
    branch: Branch, name: str, asked: Any, call: Callable[[], Awaitable[Any]]
) -> Coroutine[Any, Any, Any]:
    """`operation` under a name a program chose."""
    return operation(branch, _UNFIT.sub("_", name), asked, call)


class Feed:
    """What work in progress gives its program, one item after the other."""

    __slots__ = ("_idle", "_items", "admission", "closed", "heed")

    def __init__(self) -> None:
        self.admission: Admission | None = None  # a call the program makes meanwhile is part of it
        self.closed = False
        self.heed: Callable[[], None] | None = (
            None  # reads an order to stop, and closes this for one
        )
        self._items: asyncio.Queue[Any] = asyncio.Queue()
        self._idle = asyncio.Event()

    def put(self, item: Any) -> None:
        if not self.over():
            self._idle.clear()
            self._items.put_nowait(item)

    async def taken(self) -> bool:
        """Waits until the program asks for what comes after the last item. False when it asked for no more."""
        await self._idle.wait()
        return not self.over()

    async def next(self) -> Any:
        if self._items.empty():
            self._idle.set()
        return await self._items.get()

    def over(self) -> bool:
        """Whether the program wants no more: it closed this, or an order to stop was left."""
        if not self.closed and self.heed is not None:
            self.heed()
        return self.closed

    def close(self) -> None:
        self.closed = True
        self._idle.set()

    def end(self) -> None:
        self._items.put_nowait(_END)


async def given(
    feed: Feed,
    work: Callable[[], Coroutine[Any, Any, Any]],
    *,
    close: Callable[[], None] | None = None,
) -> AsyncGenerator[Any, None]:
    """The items of `feed`, each as it comes, while `work` runs in a task of its own. What is called on the
    Branch as the program handles one is part of the work, which holds the Branch until it is over, when the
    feed has its admission.

    Closing this before the end calls `close`, which tells the work to end, and without one the work is
    cancelled. Either way this returns once it has ended, and raises what it raised."""
    task = asyncio.create_task(work())
    task.add_done_callback(lambda _: feed.end())
    try:
        while (item := await feed.next()) is not _END:
            with nullcontext() if feed.admission is None else lent(feed.admission):
                yield item
        await task
    except BaseException as left:
        if not task.done():
            if close is not None and isinstance(left, GeneratorExit):
                close()
            else:
                task.cancel()
            await asyncio.wait({task})
        if not task.cancelled() and (error := task.exception()) is not None:
            raise error  # noqa: B904 -- its own cause is the one to read
        raise


def streamed(
    branch: Branch, name: str, asked: Any, make: Callable[[], AsyncGenerator[Any, None]]
) -> AsyncGenerator[Any, None]:
    """The items `make` gives, as an operation whose output is the last of them. It goes on to the next item
    when that is asked for, and closing this before the end cancels it."""
    feed = Feed()

    async def call() -> Any:
        feed.admission, item = inside(branch), None
        async with aclosing(make()) as made:
            async for item in made:
                feed.put(item)
                await feed.taken()
        return item

    return given(feed, lambda: operation(branch, name, asked, call))


async def announced(branch: Branch, call: Callable[[], Awaitable[Any]]) -> Any:
    """What `call` returns. The Session's observers hear it start and end."""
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
