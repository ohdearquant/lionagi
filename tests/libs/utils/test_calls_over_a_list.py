"""`lcall` and `alcall`: one function called with each item of a list."""

import asyncio
import inspect
import threading
import time
from unittest.mock import AsyncMock, call, patch

import pytest
from pydantic import BaseModel

from lionagi.ln import AlcallParams, alcall, lcall
from lionagi.ln.concurrency import create_task_group


class Item(BaseModel):
    value: int


def _run_alcall(*args, **kwargs):
    return asyncio.run(alcall(*args, **kwargs))


def _same(x):
    return x


def _as_kind(function, is_async):
    if not is_async:
        return function

    async def called(*args, **kwargs):
        return function(*args, **kwargs)

    return called


EITHER = pytest.mark.parametrize("run", [lcall, _run_alcall], ids=["lcall", "alcall"])
BOTH_KINDS = pytest.mark.parametrize("is_async", [True, False], ids=["async", "sync"])


@EITHER
@pytest.mark.parametrize(
    ("given", "options", "items"),
    [
        ([], {}, []),
        ([[1], None], {}, [[1], None]),
        ((1, 2), {}, [1, 2]),
        (range(3), {}, [0, 1, 2]),
        (5, {}, [5]),
        (Item(value=5), {}, [Item(value=5)]),
        ([[1, 2], [3, [4]]], {"input_flatten": True}, [1, 2, 3, 4]),
        ([(1, 2)], {"input_flatten": True}, [(1, 2)]),
        ([(1, 2)], {"input_flatten": True, "input_flatten_tuple_set": True}, [1, 2]),
        ([(1, 2)], {"input_flatten_tuple_set": True}, [(1, 2)]),
        ([1, None, 2], {"input_dropna": True}, [1, 2]),
        ([[1, 2], [2]], {"input_flatten": True, "input_unique": True}, [1, 2]),
    ],
)
def test_what_the_function_is_called_with(run, given, options, items):
    assert run(given, _same, **options) == items


@EITHER
@pytest.mark.parametrize(
    ("options", "answer"),
    [
        ({}, [[1, None], (1, 2), None]),
        ({"output_flatten_tuple_set": True}, [[1, None], (1, 2), None]),
        ({"output_dropna": True}, [[1], (1, 2)]),
        ({"output_flatten": True}, [1, None, (1, 2), None]),
        ({"output_flatten": True, "output_flatten_tuple_set": True}, [1, None, 1, 2, None]),
        ({"output_flatten": True, "output_unique": True}, [1, None, (1, 2)]),
    ],
)
def test_what_becomes_of_the_results(run, options, answer):
    assert run([0, 1, 2], [[1, None], (1, 2), None].__getitem__, **options) == answer


@EITHER
def test_a_result_is_given_as_it_is(run):
    result = iter([1, 2])
    assert run([0], lambda _: result)[0] is result


@EITHER
@pytest.mark.parametrize("side", ["input", "output"])
def test_unique_needs_flatten_and_is_refused_before_the_first_call(run, side):
    called = []
    with pytest.raises(ValueError, match="unique=True requires flatten=True"):
        run([1, 1], called.append, **{f"{side}_unique": True, f"{side}_dropna": True})
    assert not called


@EITHER
def test_the_function_may_come_in_a_list_of_one(run):
    assert run([1, 2], [_same]) == run([1, 2], (_same,)) == [1, 2]


@EITHER
@pytest.mark.parametrize("func", [123, "no function", [], ["no function"], [_same, _same]])
def test_anything_else_is_no_function(run, func):
    with pytest.raises(ValueError, match="exactly one callable"):
        run([1], func)


def test_lcall_hands_on_its_arguments():
    assert lcall([1, 2], lambda x, add, times: (x + add) * times, 10, times=2) == [22, 24]


def test_lcall_can_take_the_values_of_a_mapping():
    assert lcall({"a": 1, "b": 2}, _same) == ["a", "b"]
    assert lcall({"a": 1, "b": 2}, _same, input_use_values=True) == [1, 2]


@EITHER
@pytest.mark.parametrize("error", [OSError("broken"), InterruptedError("broken")])
def test_an_error_ends_the_list_and_no_part_of_it_is_given(run, error):
    def function(x):
        if x == 2:
            raise error
        return [x]

    with pytest.raises(type(error), match="broken") as raised:
        run([1, 2, 3], function)
    assert raised.value is error


async def test_results_are_in_the_order_of_the_input():
    ended = [asyncio.Event() for _ in range(4)]
    ended[3].set()

    async def last_first(x):
        await ended[x + 1].wait()
        ended[x].set()
        return x

    assert await alcall([0, 1, 2], last_first) == [0, 1, 2]


@BOTH_KINDS
async def test_keywords_reach_the_function_whatever_their_name(is_async):
    own = ["index", "item", "func", "timeout", "default", "backoff", "is_coro", "max_attempts"]
    of_the_thread = ["limiter", "abandon_on_cancel", "cancellable"]
    names = {name: object() for name in own + of_the_thread}

    def function(x, **kwargs):
        return x, kwargs

    assert await alcall([0], _as_kind(function, is_async), **names) == [(0, names)]


@BOTH_KINDS
async def test_an_error_is_raised_or_given_in_the_place_of_its_item(is_async):
    error = ValueError("two")

    def fails_at_two(x):
        if x == 2:
            raise error
        return x

    function = _as_kind(fails_at_two, is_async)
    with pytest.raises(ValueError, match="two") as raised:
        await alcall([1, 2, 3], function)
    assert raised.value is error
    answer = await alcall([1, 2, 3], function, return_exceptions=True, output_dropna=True)
    assert answer == [1, error, 3]


async def test_several_errors_are_raised_together_without_the_cancellations():
    ready = asyncio.Event()

    async def function(x):
        if x == 2:
            ready.set()
            await asyncio.Event().wait()
        await ready.wait()
        raise RuntimeError(x)

    with pytest.raises(ExceptionGroup) as raised:
        await alcall([0, 1, 2], function)
    assert sorted(error.args[0] for error in raised.value.exceptions) == [0, 1]


async def test_an_error_that_is_a_result_cancels_nothing():
    failed = asyncio.Event()

    async def function(x):
        if x == 0:
            failed.set()
            raise OSError
        await failed.wait()
        for _ in range(5):
            await asyncio.sleep(0)
        return x

    error, answer = await alcall([0, 1], function, return_exceptions=True)
    assert (type(error), answer) == (OSError, 1)


async def test_a_group_of_cancellations_alone_is_raised_as_it_is():
    group = BaseExceptionGroup("ended", [asyncio.CancelledError()])

    async def function(_):
        raise group

    with pytest.raises(BaseExceptionGroup) as raised:
        await alcall([0], function)
    assert raised.value.exceptions == (group,)


@BOTH_KINDS
@pytest.mark.parametrize("default", [0, None, "kept"])
async def test_a_call_is_tried_again_and_then_gives_its_default(is_async, default):
    tried = []

    def function(x):
        tried.append(x)
        if x == 1 and tried.count(x) < 3:
            raise OSError(x)
        if x == 2:
            raise OSError(x)
        return x

    function = _as_kind(function, is_async)
    answer = await alcall([1, 2], function, retry_attempts=2, retry_default=default)
    assert answer == [1, default]
    assert sorted(tried) == [1, 1, 1, 2, 2, 2]
    with pytest.raises(OSError, match="2"):
        await alcall([2], function, retry_attempts=1)


@pytest.fixture
def waits():
    with patch("asyncio.sleep", new_callable=AsyncMock) as sleep:
        yield sleep.await_args_list


async def _fails(_):
    raise OSError


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({}, []),
        ({"retry_initial_delay": 0.1}, [0.1, 0.1, 0.1]),
        ({"retry_initial_delay": 0.1, "retry_backoff": 2}, [0.1, 0.2, 0.4]),
    ],
)
async def test_the_wait_between_two_tries(waits, options, expected):
    await alcall([1], _fails, retry_attempts=3, retry_default=0, **options)
    assert waits == [call(delay) for delay in expected]


async def test_the_wait_before_the_first_call_and_between_two_starts(waits):
    await alcall([1, 2, 3], _as_kind(_same, True), delay_before_start=5, throttle_period=1)
    assert waits == [call(5), call(1), call(1)]


@pytest.mark.parametrize(("limit", "most"), [(1, 1), (2, 2), (None, 5)])
async def test_no_more_than_max_concurrent_run_at_a_time(limit, most):
    running = []
    seen = []

    async def function(x):
        running.append(x)
        seen.append(len(running))
        for _ in range(5):
            await asyncio.sleep(0)
        running.remove(x)

    await alcall(range(5), function, max_concurrent=limit)
    assert len(seen) == 5
    assert max(seen) == most


async def test_a_coroutine_ends_at_its_timeout():
    ended = []

    async def function(x):
        try:
            await asyncio.Event().wait()
        finally:
            ended.append(x)

    with pytest.raises(TimeoutError, match="timed out after 0s"):
        await alcall([1], function, retry_timeout=0)
    assert await alcall([1], function, retry_timeout=0, retry_default="late") == ["late"]
    assert ended == [1, 1]


async def test_a_timed_out_call_whose_cleanup_fails_gives_its_default():
    async def fails_when_cancelled():
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            raise OSError("the cleanup failed") from None

    async def function(_):
        async with create_task_group() as group:
            group.start_soon(fails_when_cancelled)

    assert await alcall([0], function, retry_timeout=0.02, retry_default="default") == ["default"]


@pytest.mark.parametrize("fails", [False, True])
async def test_a_thread_that_outlives_its_timeout_still_gives_its_outcome(fails):
    started = threading.Event()

    def late(x):
        started.set()
        time.sleep(0.1)
        if fails:
            raise ValueError(x)
        return x

    called = alcall([1], late, retry_timeout=0.02)
    if fails:
        with pytest.raises(ValueError, match="1"):
            await called
    else:
        assert await called == [1]
    assert started.is_set()


async def _ten_times(x):
    await asyncio.sleep(0)
    return x * 10


async def test_what_a_function_returns_to_be_awaited_is_awaited():
    assert await alcall([1, 2], lambda x: _ten_times(x)) == [10, 20]


async def test_an_awaited_result_is_tried_again_and_timed_like_any_call():
    tried = []

    async def fails_once(x):
        tried.append(x)
        if len(tried) == 1:
            raise OSError
        return x

    async def never(x):
        await asyncio.Event().wait()

    assert await alcall([1], lambda x: fails_once(x), retry_attempts=1) == [1]
    assert tried == [1, 1]
    with pytest.raises(TimeoutError, match="timed out after 0.05s"):
        await alcall([1], lambda x: never(x), retry_timeout=0.05)


@pytest.mark.filterwarnings("error")
async def test_a_coroutine_that_came_after_the_timeout_is_closed():
    given = []

    def late(x):
        time.sleep(0.1)
        given.append(_ten_times(x))
        return given[0]

    with pytest.raises(TimeoutError, match="timed out after 0.02s"):
        await alcall([1], late, retry_timeout=0.02)
    assert inspect.getcoroutinestate(given[0]) == inspect.CORO_CLOSED


async def test_a_sync_call_that_never_started_is_timed_out(monkeypatch):
    async def no_thread_is_free(*args, **kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr("lionagi.ln._async_call.run_sync", no_thread_is_free)
    with pytest.raises(TimeoutError, match="timed out after 0s"):
        await alcall([1], _same, retry_timeout=0)


def _with_a_waiting_peer(first):
    """Item 0 does `first` once item 1 waits. The list holds 1 when that one was cancelled."""
    waiting = asyncio.Event()
    cancelled = []

    async def function(x):
        if x == 0:
            await waiting.wait()
            return await first()
        waiting.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(x)
            raise

    return function, cancelled, waiting


async def test_an_error_cancels_the_calls_that_still_run():
    async def first():
        raise ValueError("broken")

    function, cancelled, _ = _with_a_waiting_peer(first)
    with pytest.raises(ValueError, match="broken"):
        await alcall([0, 1], function)
    assert cancelled == [1]


async def test_a_call_that_cancels_itself_cancels_the_others():
    async def first():
        raise asyncio.CancelledError("by itself")

    function, cancelled, _ = _with_a_waiting_peer(first)
    with pytest.raises(asyncio.CancelledError, match="by itself"):
        await alcall([0, 1], function)
    assert not asyncio.current_task().cancelling()
    assert cancelled == [1]


async def test_a_call_that_cancels_itself_is_a_result_with_return_exceptions():
    async def function(x):
        raise asyncio.CancelledError("by itself")

    (error,) = await alcall([0], function, return_exceptions=True)
    assert type(error) is asyncio.CancelledError
    assert error.args == ("by itself",)


@pytest.mark.parametrize("return_exceptions", [False, True])
async def test_cancelling_alcall_cancels_its_calls(return_exceptions):
    function, cancelled, waiting = _with_a_waiting_peer(asyncio.Event().wait)
    task = asyncio.ensure_future(alcall([0, 1], function, return_exceptions=return_exceptions))
    await waiting.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cancelled == [1]


async def test_params_hold_arguments_for_later_and_those_of_the_call_win():
    params = AlcallParams(retry_default="kept", retry_timeout=None, kw={"add": 1})
    assert params.to_dict() == {"retry_default": "kept", "retry_timeout": None, "kw": {"add": 1}}

    async def function(x, add):
        if x == 2:
            raise OSError
        return x + add

    assert await params([1, 2], function) == [2, "kept"]
    assert await params([1, 2], function, add=5, retry_default=0) == [6, 0]


async def test_params_that_are_none_are_handed_on():
    options = dict.fromkeys(AlcallParams.field_names()) | {"kw": {}}
    assert await AlcallParams(**options)([1, 2], _fails) == [None, None]
