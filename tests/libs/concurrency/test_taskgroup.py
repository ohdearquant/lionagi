"""`TaskGroup`: tasks that end together, and what its host is left with."""

import asyncio
import gc
import time
import weakref

import pytest

from lionagi.ln.concurrency import CancelScope, create_task_group, move_on_after, run_sync


async def _forever():
    await asyncio.Event().wait()


async def _settle():
    for _ in range(5):
        await asyncio.sleep(0)


async def _fails(error):
    raise error


async def _fails_when_cancelled():
    try:
        await _forever()
    except asyncio.CancelledError:
        raise OSError("the cleanup failed") from None


async def _group_whose_cleanup_fails():
    async with create_task_group() as group:
        group.start_soon(_fails_when_cancelled)


async def test_a_group_waits_for_its_tasks():
    done = set()

    async def work(n):
        await asyncio.sleep(0.001 * n)
        done.add((n, asyncio.current_task().get_name()))

    async with create_task_group() as tg:
        for n in range(3):
            tg.start_soon(work, n, name=f"work {n}")
    assert done == {(0, "work 0"), (1, "work 1"), (2, "work 2")}
    with pytest.raises(RuntimeError, match="is over"):
        tg.start_soon(work, 3)
    tg.cancel_scope.cancel()
    await _settle()  # and the host is not cancelled by a group that is over
    assert not tg.cancel_scope.cancel_called


async def test_errors_end_the_others_are_raised_together_and_leave_the_host_uncancelled():
    ended, errors = [], [ValueError("one"), OSError("two")]

    async def waits():
        try:
            await _forever()
        finally:
            ended.append("cancelled")

    with pytest.raises(ExceptionGroup) as raised:
        async with create_task_group() as tg:
            tg.start_soon(waits)
            for error in errors:
                tg.start_soon(_fails, error)
            await _forever()
    assert list(raised.value.exceptions) == errors
    assert ended == ["cancelled"]
    assert asyncio.current_task().cancelling() == 0


async def test_the_blocks_error_and_a_tasks_error_are_raised_together():
    with pytest.raises(ExceptionGroup) as raised:
        async with create_task_group() as tg:
            tg.start_soon(_fails_when_cancelled)
            await asyncio.sleep(0)
            raise KeyError("block")
    assert [type(e) for e in raised.value.exceptions] == [KeyError, OSError]


async def test_cancelling_the_scope_ends_the_block_and_the_groups_inside():
    ended = []

    async def inner():
        try:
            await _forever()
        finally:
            ended.append("inner")

    async def outer():
        try:
            async with create_task_group() as group:
                group.start_soon(inner)
        finally:
            ended.append("outer")

    async with create_task_group() as tg:
        tg.start_soon(outer)
        await _settle()
        tg.cancel_scope.cancel()
        await _forever()
    assert ended == ["inner", "outer"]
    assert tg.cancel_scope.cancelled_caught


async def test_a_group_ends_with_a_task_that_was_cancelled_by_itself():
    """asyncio's own group goes on. What waits for the cancelled task's work would then run without it."""
    async with create_task_group() as tg:
        tg.start_soon(_forever)
        tg.start_soon(_fails, asyncio.CancelledError())
    assert tg.cancel_scope.cancelled_caught
    assert asyncio.current_task().cancelling() == 0


@pytest.mark.parametrize("how", ["cancelled", "failed", "block failed"])
async def test_a_task_started_in_a_group_that_ends_never_runs(how):
    ran = []

    async def late():
        ran.append("late")

    async def cleans_up():
        try:
            await _forever()
        finally:
            tg.start_soon(late)

    try:
        async with create_task_group() as tg:
            tg.start_soon(cleans_up)
            await asyncio.sleep(0)
            if how == "cancelled":
                tg.cancel_scope.cancel()
                tg.start_soon(late)
            elif how == "failed":
                tg.start_soon(_fails, ValueError("x"))
            else:
                raise ValueError("x")
    except ExceptionGroup as group:
        assert how != "cancelled"
        assert [str(e) for e in group.exceptions] == ["x"]
    else:
        assert how == "cancelled"
    assert ran == []


async def test_a_task_started_after_the_last_one_ended_is_still_waited_for():
    ran = []

    async def late():
        await asyncio.sleep(0)
        ran.append("late")

    async with create_task_group() as tg:
        tg.start_soon(asyncio.sleep, 0)
        task = next(iter(tg._tasks))
        task.add_done_callback(lambda _: tg.start_soon(late))
    assert ran == ["late"]


async def test_a_scope_around_a_failed_group_still_knows_its_own_cancellation():
    with CancelScope() as scope:
        with pytest.raises(ExceptionGroup):
            async with create_task_group() as tg:
                tg.start_soon(_fails, ValueError("x"))
        scope.cancel()
        await _forever()
    assert scope.cancelled_caught


async def test_a_group_cancelled_from_outside_passes_the_cancellation_on():
    async def host():
        async with create_task_group() as tg:
            tg.start_soon(_forever)

    task = asyncio.create_task(host())
    await _settle()
    task.cancel()
    await asyncio.wait({task})
    assert task.cancelled()


@pytest.mark.parametrize("timeout", [None, 0.01])
async def test_a_host_cancelled_from_outside_stays_cancelled_when_it_handles_the_groups_errors(
    timeout,
):
    went_on = []

    async def cleans_up():
        try:
            await _forever()
        except asyncio.CancelledError:
            if timeout:  # which has ended the group: this cancellation comes beside it
                task.cancel()
                await asyncio.sleep(0)
            raise OSError("the cleanup failed") from None

    async def host():
        with pytest.raises(BaseExceptionGroup) as raised:
            async with asyncio.timeout(timeout), create_task_group() as group:
                group.start_soon(cleans_up)
        assert raised.group_contains(OSError)
        went_on.append(asyncio.current_task().cancelling())
        await asyncio.sleep(0)
        went_on.append("unnoticed")

    task = asyncio.create_task(host())
    await _settle()
    if not timeout:
        task.cancel()
    await asyncio.wait({task})
    assert task.cancelled()
    assert went_on == [1]


async def _in_a_timeout():
    async with asyncio.timeout(0.01):
        await _group_whose_cleanup_fails()


async def _in_a_scope():
    with move_on_after(0.01):
        await _group_whose_cleanup_fails()


async def _in_a_group():
    async def fails():
        await _settle()
        raise ValueError("beside it")

    async with create_task_group() as group:
        group.start_soon(fails)
        await _group_whose_cleanup_fails()


@pytest.mark.parametrize("inside", [_in_a_timeout, _in_a_scope, _in_a_group])
async def test_a_cancellation_that_ended_with_its_block_is_not_sent_again(inside):
    async def host():
        with pytest.raises(BaseExceptionGroup) as caught:
            await inside()
        assert caught.group_contains(OSError)
        await _settle()
        return asyncio.current_task().cancelling()

    assert await asyncio.create_task(host()) == 0


async def _ended_the_group():
    with pytest.raises(asyncio.CancelledError):
        async with create_task_group() as tg:
            tg.start_soon(_forever)


async def _handled_in_the_block():
    with pytest.raises(ExceptionGroup):
        async with create_task_group():
            try:
                await _forever()
            except asyncio.CancelledError:
                raise ValueError("handled") from None


async def _handled_before_the_group():
    with pytest.raises(asyncio.CancelledError):
        await _forever()
    with pytest.raises(ExceptionGroup):
        async with create_task_group() as tg:
            tg.start_soon(_fails, ValueError("task"))
            await _forever()


async def _cancelled_once_more_before_it_waits():
    with pytest.raises(BaseExceptionGroup):
        await _group_whose_cleanup_fails()
    asyncio.current_task().cancel()
    with pytest.raises(asyncio.CancelledError):
        await _forever()


@pytest.mark.parametrize(
    "handles",
    [
        _ended_the_group,
        _handled_in_the_block,
        _handled_before_the_group,
        _cancelled_once_more_before_it_waits,
    ],
)
async def test_a_cancellation_the_host_was_told_of_is_not_sent_again(handles):
    async def host():
        await handles()
        await _settle()
        return "went on"

    task = asyncio.create_task(host())
    await _settle()
    task.cancel()
    assert await task == "went on"


class _Marked(Exception):
    pass


@pytest.mark.parametrize(
    "where",
    ["thread", "task", "block", "cancelled thread", "cancelled block", "cancelled tasks"],
)
async def test_an_error_is_freed_without_the_collector(where):
    """An error holds its traceback, whose frames hold what the task was working on."""

    async def fails():
        raise _Marked

    def worker():
        raise _Marked

    async def cancelled():
        try:
            if where == "cancelled thread":
                await run_sync(time.sleep, 0.02)
            async with create_task_group() as tg:
                if where == "cancelled block":
                    await _forever()
                tg.start_soon(_forever)
        except asyncio.CancelledError as error:
            seen.append(weakref.ref(error))
            raise

    async def caught():
        if where.startswith("cancelled"):
            task = asyncio.create_task(cancelled())
            await asyncio.sleep(0.01)
            task.cancel()
            await asyncio.wait({task})
            return seen.pop()
        try:
            if where == "thread":
                await run_sync(worker)
            async with create_task_group() as tg:
                if where == "block":
                    raise _Marked
                tg.start_soon(fails)
        except _Marked as error:
            return weakref.ref(error)
        except ExceptionGroup as group:
            return weakref.ref(group.exceptions[0])

    seen = []
    gc.collect()
    gc.disable()
    try:
        error = await caught()
        await _settle()
        assert error() is None
    finally:
        gc.enable()
