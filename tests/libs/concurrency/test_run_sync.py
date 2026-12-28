"""Worker offload controls and callable argument boundaries."""

import asyncio
import inspect
import threading
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from functools import partial
from traceback import walk_tb

import pytest

from lionagi.ln.concurrency import (
    CancelScope,
    CapacityLimiter,
    create_task_group,
    move_on_after,
    run_sync,
)

_WAIT_SECONDS = 5


async def _wait_thread_event(event: threading.Event) -> None:
    async with asyncio.timeout(_WAIT_SECONDS):
        while not event.is_set():
            await asyncio.sleep(0.001)


async def _settle() -> None:
    """Let every task go on as far as it can without a thread."""
    for _ in range(10):
        await asyncio.sleep(0)


@pytest.mark.parametrize("use_kwargs", [False, True])
async def test_run_sync_preserves_arguments_result_and_context(use_kwargs):
    context = ContextVar("worker_context")
    caller_value = object()
    worker_value = object()
    result = object()
    argument = object()
    observed = []

    def worker(value, extra):
        observed.append((value, extra, context.get()))
        context.set(worker_value)
        return result

    token = context.set(caller_value)
    try:
        if use_kwargs:
            actual = await run_sync(worker, argument, extra=17)
        else:
            actual = await run_sync(worker, argument, 17)
        assert actual is result
        assert observed == [(argument, 17, caller_value)]
        assert context.get() is caller_value
    finally:
        context.reset(token)


class WorkerFailure(BaseException):
    pass


@pytest.mark.parametrize("error_type", [ValueError, WorkerFailure])
@pytest.mark.parametrize("abandon_on_cancel", [False, True])
async def test_run_sync_preserves_uncancelled_error_identity(error_type, abandon_on_cancel):
    error = error_type("worker failure")

    def worker():
        raise error

    with pytest.raises(error_type) as raised:
        await run_sync(worker, abandon_on_cancel=abandon_on_cancel)
    assert raised.value is error
    assert any(frame.f_code is worker.__code__ for frame, _ in walk_tb(error.__traceback__))


async def test_run_sync_partial_keeps_reserved_target_keywords():
    business_limiter = object()
    business_abandon = object()
    business_cancellable = object()

    def worker(value, *, limiter, abandon_on_cancel, cancellable):
        return value, limiter, abandon_on_cancel, cancellable

    bound = partial(
        worker,
        limiter=business_limiter,
        abandon_on_cancel=business_abandon,
    )
    actual = await run_sync(bound, 17, cancellable=business_cancellable)
    assert actual == (17, business_limiter, business_abandon, business_cancellable)


async def test_run_sync_controls_are_keyword_only():
    signature = inspect.signature(run_sync)
    for name, default in (("abandon_on_cancel", False), ("limiter", None)):
        parameter = signature.parameters[name]
        assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
        assert parameter.default is default


@pytest.mark.parametrize("setting", [None, False, True])
@pytest.mark.parametrize("raise_late", [False, True])
async def test_run_sync_scope_cancellation_orders_host_and_worker(setting, raise_late):
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    host_exited = asyncio.Event()
    scopes = []
    outcomes = []
    result = object()
    error = ValueError("late worker error")

    def worker():
        started.set()
        try:
            assert release.wait(_WAIT_SECONDS), "test did not release worker"
            if raise_late:
                raise error
            return result
        finally:
            finished.set()

    async def host():
        try:
            with CancelScope() as scope:
                scopes.append(scope)
                try:
                    options = {} if setting is None else {"abandon_on_cancel": setting}
                    outcomes.append(await run_sync(worker, **options))
                except ValueError as exc:
                    outcomes.append(exc)
        finally:
            host_exited.set()

    async with create_task_group() as group:
        group.start_soon(host)
        try:
            await _wait_thread_event(started)
            scopes[0].cancel()
            async with asyncio.timeout(_WAIT_SECONDS):
                await _settle()
            assert not finished.is_set()
            assert host_exited.is_set() is (setting is True)
        finally:
            release.set()
            if started.is_set():
                await _wait_thread_event(finished)
            async with asyncio.timeout(_WAIT_SECONDS):
                await host_exited.wait()

    assert outcomes == []
    assert scopes[0].cancelled_caught


@pytest.mark.parametrize(
    ("cancel_kind", "abandon_on_cancel"),
    [("native", False), ("scope", False), ("native", True)],
    ids=["native-shielded", "scope-shielded", "native-abandoned"],
)
async def test_run_sync_active_cancellation_orders_next_worker(cancel_kind, abandon_on_cancel):
    limiter = CapacityLimiter(1)
    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    successor_entered = threading.Event()
    scopes = []

    def worker():
        entered.set()
        try:
            assert release.wait(_WAIT_SECONDS), "test did not release worker"
            return "first"
        finally:
            finished.set()

    def successor():
        successor_entered.set()
        return "second"

    async def first_call():
        with CancelScope() as scope:
            scopes.append(scope)
            return await run_sync(worker, abandon_on_cancel=abandon_on_cancel, limiter=limiter)

    first = asyncio.create_task(first_call())
    tasks = [first]
    try:
        async with asyncio.timeout(_WAIT_SECONDS):
            await _wait_thread_event(entered)
            tasks.append(asyncio.create_task(run_sync(successor, limiter=limiter)))
            await _settle()
            assert limiter.borrowed_tokens == 1
            assert not successor_entered.is_set()

            if cancel_kind == "native":
                first.cancel()
            else:
                scopes[0].cancel()
            if abandon_on_cancel:
                await _wait_thread_event(successor_entered)
            else:
                await _settle()
                if cancel_kind == "native" and not first.done():
                    first.cancel()
                    await _settle()
                assert limiter.borrowed_tokens == 1
                assert not successor_entered.is_set()
            assert first.done() is abandon_on_cancel
            assert not finished.is_set()
    finally:
        release.set()
        async with asyncio.timeout(_WAIT_SECONDS):
            if entered.is_set():
                await _wait_thread_event(finished)
            await asyncio.gather(*tasks, return_exceptions=True)

    assert successor_entered.is_set()
    assert tasks[1].result() == "second"
    if cancel_kind == "native":
        assert first.cancelled()
    else:
        assert first.result() is None
        assert scopes[0].cancelled_caught
    assert limiter.borrowed_tokens == 0


@pytest.mark.parametrize("cancel_kind", ["native", "scope"])
async def test_run_sync_cancelled_admission_never_enters_worker(cancel_kind):
    limiter = CapacityLimiter(1)
    entered = threading.Event()
    scopes = []

    async def waiting_call():
        with CancelScope() as scope:
            scopes.append(scope)
            await run_sync(entered.set, limiter=limiter)

    async with limiter:
        waiting = asyncio.create_task(waiting_call())
        try:
            async with asyncio.timeout(_WAIT_SECONDS):
                await _settle()
                assert len(limiter._waiting) == 1
                if cancel_kind == "native":
                    waiting.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await waiting
                else:
                    scopes[0].cancel()
                    await waiting
                assert not entered.is_set()
                assert len(limiter._waiting) == 0
        finally:
            if not waiting.done():
                waiting.cancel()
                async with asyncio.timeout(_WAIT_SECONDS):
                    await asyncio.gather(waiting, return_exceptions=True)

    async with asyncio.timeout(_WAIT_SECONDS):
        assert await run_sync(lambda: "next", limiter=limiter) == "next"
    assert not entered.is_set()
    assert limiter.borrowed_tokens == 0


@pytest.mark.parametrize("abandon_on_cancel", [False, True], ids=["default", "abandon-control"])
async def test_wait_for_run_sync_times_out_only_after_the_worker_returns(abandon_on_cancel):
    """A deadline around the default call waits for the worker; the abandon control does not."""
    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    finished_at_timeout = []

    def worker():
        entered.set()
        try:
            assert release.wait(_WAIT_SECONDS), "test did not release worker"
        finally:
            finished.set()

    async def bounded():
        try:
            await asyncio.wait_for(
                run_sync(worker, abandon_on_cancel=abandon_on_cancel), timeout=0.05
            )
        except TimeoutError:
            finished_at_timeout.append(finished.is_set())
            raise

    call = asyncio.create_task(bounded())
    try:
        async with asyncio.timeout(_WAIT_SECONDS):
            await _wait_thread_event(entered)
            await asyncio.sleep(0.2)
            assert call.done() is abandon_on_cancel
            release.set()
            with pytest.raises(asyncio.TimeoutError):
                await call
    finally:
        release.set()
        async with asyncio.timeout(_WAIT_SECONDS):
            await _wait_thread_event(finished)
            await asyncio.gather(call, return_exceptions=True)

    assert finished_at_timeout == [not abandon_on_cancel]


async def test_run_sync_ln_limiter_serializes_real_workers():
    limiter = CapacityLimiter(1)
    started = {name: threading.Event() for name in ("first", "second")}
    release = {name: threading.Event() for name in started}
    finished = {name: threading.Event() for name in started}
    counter_lock = threading.Lock()
    active = 0
    peak = 0
    results = []

    def worker(name):
        nonlocal active, peak
        with counter_lock:
            active += 1
            peak = max(peak, active)
        started[name].set()
        try:
            assert release[name].wait(_WAIT_SECONDS), "test did not release worker"
            return name
        finally:
            with counter_lock:
                active -= 1
            finished[name].set()

    async def call(name):
        results.append(await run_sync(worker, name, limiter=limiter))

    async with create_task_group() as group:
        try:
            group.start_soon(call, "first")
            await _wait_thread_event(started["first"])
            group.start_soon(call, "second")
            async with asyncio.timeout(_WAIT_SECONDS):
                await _settle()
            assert not started["second"].is_set()
            assert limiter.borrowed_tokens == 1
            release["first"].set()
            await _wait_thread_event(started["second"])
            assert finished["first"].is_set()
        finally:
            for event in release.values():
                event.set()
            for name in started:
                if started[name].is_set():
                    await _wait_thread_event(finished[name])

    assert results == ["first", "second"]
    assert peak == 1
    assert limiter.borrowed_tokens == 0


async def test_an_abandoned_wait_gives_its_token_back():
    limiter = CapacityLimiter(1)
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    host_exited = asyncio.Event()
    scopes = []

    def worker():
        started.set()
        try:
            assert release.wait(_WAIT_SECONDS), "test did not release worker"
        finally:
            finished.set()

    async def host():
        try:
            with CancelScope() as scope:
                scopes.append(scope)
                await run_sync(worker, abandon_on_cancel=True, limiter=limiter)
        finally:
            host_exited.set()

    async with create_task_group() as group:
        group.start_soon(host)
        try:
            await _wait_thread_event(started)
            scopes[0].cancel()
            async with asyncio.timeout(_WAIT_SECONDS):
                await host_exited.wait()
            assert not finished.is_set()
            assert limiter.borrowed_tokens == 0
        finally:
            release.set()
            for scope in scopes:
                scope.cancel()
            async with asyncio.timeout(_WAIT_SECONDS):
                await host_exited.wait()
            if started.is_set():
                await _wait_thread_event(finished)
            async with asyncio.timeout(_WAIT_SECONDS):
                await limiter.acquire()
            limiter.release()

    assert limiter.borrowed_tokens == 0


@pytest.mark.parametrize("kind", ["object", "asyncio"])
async def test_run_sync_rejects_wrong_limiter_type_before_worker_starts(kind):
    entered = threading.Event()
    limiter = object() if kind == "object" else asyncio.Semaphore(1)
    with pytest.raises(
        TypeError,
        match=r"limiter must be a lionagi\.ln\.concurrency\.CapacityLimiter or None",
    ):
        await run_sync(entered.set, limiter=limiter)
    assert not entered.is_set()


class _TruthinessTrap:
    def __bool__(self) -> bool:
        raise AssertionError("abandon_on_cancel must not be coerced to bool")


@pytest.mark.parametrize(
    "setting",
    [
        pytest.param(0, id="zero"),
        pytest.param(1, id="one"),
        pytest.param(None, id="none"),
        pytest.param(1.0, id="float"),
        pytest.param("false", id="string"),
        pytest.param([], id="empty-list"),
        pytest.param(object(), id="object"),
        pytest.param(_TruthinessTrap(), id="truthiness-trap"),
    ],
)
async def test_run_sync_rejects_non_bool_abandon_before_worker_starts(setting):
    entered = threading.Event()
    with pytest.raises(TypeError, match=r"abandon_on_cancel.*bool"):
        await run_sync(entered.set, abandon_on_cancel=setting)
    assert not entered.is_set()


async def test_run_sync_raises_what_a_future_cannot_hold():
    def worker():
        raise StopIteration("end")

    async with asyncio.timeout(_WAIT_SECONDS):
        with pytest.raises(RuntimeError, match="StopIteration") as raised:
            await run_sync(worker)
    assert raised.value.__cause__.value == "end"


async def test_a_call_cancelled_before_a_thread_is_free_never_runs():
    release, entered = threading.Event(), threading.Event()
    with ThreadPoolExecutor(1) as pool:
        loop = asyncio.get_running_loop()
        before = loop._default_executor
        loop.set_default_executor(pool)
        try:
            busy = asyncio.create_task(run_sync(release.wait, _WAIT_SECONDS))
            await _settle()
            queued = asyncio.create_task(run_sync(entered.set))
            await _settle()
            queued.cancel()
            async with asyncio.timeout(_WAIT_SECONDS):
                with pytest.raises(asyncio.CancelledError):
                    await queued
            assert not busy.done()
            release.set()
            assert await busy
            assert await run_sync(lambda: "next") == "next"
        finally:
            release.set()
            loop._default_executor = before
    assert not entered.is_set()


def test_the_loop_ends_without_the_thread_of_a_call_that_was_given_up():
    entered, release, threads, unhandled = threading.Event(), threading.Event(), [], []
    previous, threading.excepthook = threading.excepthook, unhandled.append

    def worker():
        threads.append(threading.current_thread())
        entered.set()
        release.wait(_WAIT_SECONDS)

    async def main():
        with CancelScope() as scope:
            async with create_task_group() as group:
                group.start_soon(partial(run_sync, worker, abandon_on_cancel=True))
                await _wait_thread_event(entered)
                scope.cancel()

    try:
        asyncio.run(main())
        assert threads[0].is_alive()
        release.set()
        threads[0].join(_WAIT_SECONDS)
        assert not threads[0].is_alive()
    finally:
        release.set()
        threading.excepthook = previous
    assert unhandled == []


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


async def test_a_thread_that_ends_after_its_caller_left_reports_no_error():
    reported = []
    asyncio.get_running_loop().set_exception_handler(lambda _, context: reported.append(context))
    begun, go, ended = threading.Event(), threading.Event(), threading.Event()

    def work():
        begun.set()
        go.wait(5)
        ended.set()

    task = asyncio.create_task(run_sync(work, abandon_on_cancel=True))
    while not begun.is_set():
        await asyncio.sleep(0.001)
    task.cancel()
    await asyncio.wait({task})
    assert task.cancelled()
    go.set()
    while not ended.is_set():
        await asyncio.sleep(0.001)
    await asyncio.sleep(0.02)  # the thread's last act is to wake the caller
    assert reported == []
