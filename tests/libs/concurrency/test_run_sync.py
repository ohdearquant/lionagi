"""`run_sync`: a callable in a worker thread, and what a cancelled caller leaves."""

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from functools import partial
from traceback import walk_tb

import pytest

from lionagi.ln.concurrency import CancelScope, CapacityLimiter, move_on_after, run_sync

_SECONDS = 5


async def _until(event: threading.Event) -> None:
    async with asyncio.timeout(_SECONDS):
        while not event.is_set():
            await asyncio.sleep(0.001)


async def _settle() -> None:
    """Let every task go on as far as it can without a thread."""
    for _ in range(10):
        await asyncio.sleep(0)


class _Work:
    """A callable that goes on until it is let go."""

    def __init__(self):
        self.begun, self.go, self.ended = (threading.Event() for _ in range(3))
        self.error = None

    def __call__(self):
        self.begun.set()
        assert self.go.wait(_SECONDS), "the test did not let it go"
        self.ended.set()
        if self.error is not None:
            raise self.error


@pytest.fixture
def work():
    work = _Work()
    yield work
    work.go.set()


async def test_the_callable_gets_its_arguments_and_a_copy_of_the_context():
    context = ContextVar("context", default="the caller's")

    def worker(*args, **kwargs):
        seen = context.get()
        context.set("the worker's")
        return threading.current_thread() is threading.main_thread(), seen, args, kwargs

    assert await run_sync(worker, 1, 2, c=3) == (False, "the caller's", (1, 2), {"c": 3})
    assert context.get() == "the caller's"
    named = {"limiter": 4, "abandon_on_cancel": 5}  # run_sync has these names too
    assert (await run_sync(partial(worker, **named), c=3))[3] == {**named, "c": 3}


class _Failure(BaseException):
    pass


@pytest.mark.parametrize("error", [ValueError("x"), _Failure("x")], ids=type)
@pytest.mark.parametrize("abandon_on_cancel", [False, True])
async def test_what_the_callable_raises_is_raised(error, abandon_on_cancel):
    def worker():
        raise error

    with pytest.raises(type(error)) as raised:
        await run_sync(worker, abandon_on_cancel=abandon_on_cancel)
    assert raised.value is error
    assert any(frame.f_code is worker.__code__ for frame, _ in walk_tb(error.__traceback__))


async def test_what_a_future_cannot_hold_is_raised_as_well():
    async with asyncio.timeout(_SECONDS):
        with pytest.raises(RuntimeError, match="StopIteration") as raised:
            await run_sync(next, iter(()))
    assert isinstance(raised.value.__cause__, StopIteration)


@pytest.mark.parametrize("limiter", [object(), asyncio.Semaphore(1)])
async def test_another_kind_of_limiter_is_refused(limiter):
    ran = []
    with pytest.raises(TypeError, match=r"must be a lionagi\.ln\.concurrency\.CapacityLimiter"):
        await run_sync(ran.append, 1, limiter=limiter)
    assert ran == []


@pytest.mark.parametrize("setting", [0, 1, None, "false"])
async def test_abandon_on_cancel_is_a_bool(setting):
    ran = []
    with pytest.raises(TypeError, match="abandon_on_cancel must be a bool"):
        await run_sync(ran.append, 1, abandon_on_cancel=setting)
    assert ran == []


@pytest.mark.parametrize("error", [None, ValueError("late")])
@pytest.mark.parametrize("how", ["task", "scope", "deadline"])
async def test_a_cancelled_caller_waits_for_the_callable_and_drops_what_it_gives(work, how, error):
    work.error = error
    limiter = CapacityLimiter(1)

    async def call():
        with scope:
            async with asyncio.timeout(0.05 if how == "deadline" else None):
                await run_sync(work, limiter=limiter)
            return "its result"
        return "ended by the scope"

    scope = CancelScope()
    task = asyncio.create_task(call())
    await _until(work.begun)
    following = asyncio.create_task(run_sync(lambda: "next", limiter=limiter))
    if how == "deadline":
        await asyncio.sleep(0.1)
    for _ in range(2):
        if how == "task":
            task.cancel()
        elif how == "scope":
            scope.cancel()
        await _settle()
    assert not task.done() and not following.done()
    assert limiter.borrowed_tokens == 1

    work.go.set()
    await asyncio.wait({task})
    assert work.ended.is_set()
    if how == "task":
        assert task.cancelled()
    elif how == "scope":
        assert task.result() == "ended by the scope"
    else:
        assert isinstance(task.exception(), TimeoutError)
    assert await following == "next"
    assert limiter.borrowed_tokens == 0


@pytest.mark.parametrize("error", [None, ValueError("late")])
async def test_a_caller_that_abandons_the_callable_leaves_at_once_with_its_token(work, error):
    work.error = error
    reported, limiter = [], CapacityLimiter(1)
    asyncio.get_running_loop().set_exception_handler(lambda _, context: reported.append(context))
    task = asyncio.create_task(run_sync(work, abandon_on_cancel=True, limiter=limiter))
    await _until(work.begun)
    assert limiter.borrowed_tokens == 1
    task.cancel()
    await asyncio.wait({task}, timeout=_SECONDS)
    assert task.cancelled() and not work.ended.is_set()
    assert limiter.borrowed_tokens == 0
    work.go.set()
    await _until(work.ended)
    await asyncio.sleep(0.02)  # the thread's last act is to wake the caller
    assert reported == []


def test_the_loop_ends_without_the_thread_of_a_call_that_was_given_up(work, monkeypatch):
    threads, unhandled = [], []
    monkeypatch.setattr(threading, "excepthook", unhandled.append)

    def worker():
        threads.append(threading.current_thread())
        work()

    async def main():
        task = asyncio.create_task(run_sync(worker, abandon_on_cancel=True))
        await _until(work.begun)
        task.cancel()
        await asyncio.wait({task})

    asyncio.run(main())
    assert threads[0].is_alive()
    work.go.set()
    threads[0].join(_SECONDS)
    assert not threads[0].is_alive()
    assert unhandled == []


async def test_a_call_cancelled_while_it_waits_for_a_token_never_runs():
    limiter, ran = CapacityLimiter(1), []
    async with limiter:
        waiting = asyncio.create_task(run_sync(ran.append, 1, limiter=limiter))
        await _settle()
        waiting.cancel()
        await asyncio.wait({waiting}, timeout=_SECONDS)
        assert waiting.cancelled()
    await run_sync(ran.append, 2, limiter=limiter)
    assert ran == [2]


async def test_a_call_cancelled_before_a_thread_is_free_never_runs(work):
    ran, loop = [], asyncio.get_running_loop()
    before = loop._default_executor
    with ThreadPoolExecutor(1) as pool:
        loop.set_default_executor(pool)
        try:
            busy = asyncio.create_task(run_sync(work))
            await _until(work.begun)
            queued = asyncio.create_task(run_sync(ran.append, 1))
            await _settle()
            queued.cancel()
            await asyncio.wait({queued}, timeout=_SECONDS)
            assert queued.cancelled() and not busy.done()
            work.go.set()
            await busy
            await run_sync(ran.append, 2)
        finally:
            work.go.set()
            loop._default_executor = before
    assert ran == [2]


async def test_a_given_up_call_whose_thread_had_not_begun_never_runs(monkeypatch):
    begun, ran = [], []

    class Slow:
        def __init__(self, *, target, name):
            self.start = partial(begun.append, target)

    monkeypatch.setattr(threading, "Thread", Slow)
    call = asyncio.create_task(run_sync(ran.append, 1, abandon_on_cancel=True))
    await _settle()
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    (begin,) = begun
    begin()
    assert ran == []


@pytest.mark.parametrize("abandon_on_cancel", [False, True])
@pytest.mark.parametrize("seconds", [None, 0], ids=["cancelled", "expired"])
async def test_in_a_scope_that_is_over_the_callable_never_runs(seconds, abandon_on_cancel):
    ran = []
    for _ in range(5):
        with move_on_after(seconds) as scope:
            if seconds is None:
                scope.cancel()
            await run_sync(ran.append, 1, abandon_on_cancel=abandon_on_cancel)
        assert scope.cancelled_caught
        await asyncio.sleep(0.005)
    assert ran == []
