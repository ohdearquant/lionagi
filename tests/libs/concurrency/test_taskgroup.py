import asyncio
import gc
import time
import weakref

import pytest

from lionagi.ln.concurrency import CancelScope, create_task_group, move_on_after, run_sync


@pytest.mark.slow
async def test_error_in_one_task_cancels_peers_promptly():
    started = asyncio.Event()
    seen_cancel = asyncio.Event()

    async def bad():
        started.set()
        await asyncio.sleep(0.005)
        raise ValueError("fail")

    async def peer():
        try:
            await started.wait()
            await asyncio.sleep(10)
        except BaseException:
            seen_cancel.set()
            raise

    # TaskGroup raises ExceptionGroup in Python 3.11+
    with pytest.raises((ValueError, ExceptionGroup)) as exc_info:
        async with create_task_group() as tg:
            tg.start_soon(bad, name="bad")
            tg.start_soon(peer, name="peer")

    # Check that ValueError was raised (either directly or in ExceptionGroup)
    if isinstance(exc_info.value, ExceptionGroup):
        assert any(isinstance(e, ValueError) for e in exc_info.value.exceptions)
    assert seen_cancel.is_set()


async def test_taskgroup_name_passthrough():
    executed = []

    async def noop():
        executed.append(True)

    async with create_task_group() as tg:
        tg.start_soon(noop, name="x")

    assert executed == [True]


async def test_taskgroup_happy_path_completion():
    results = []

    async def worker(n):
        await asyncio.sleep(0.01 * n)  # Varying completion times
        results.append(n)
        return n

    async with create_task_group() as tg:
        for i in range(5):
            tg.start_soon(worker, i)

    # After context exit, all tasks should be complete
    assert set(results) == {0, 1, 2, 3, 4}


async def test_taskgroup_mixed_success_and_cancellation():
    completed = []
    cancelled = []
    # the canceller waits for both fast workers by event, never by a clock, so a
    # stalled runner cannot let the cancel land before they finish
    finished = {1: asyncio.Event(), 2: asyncio.Event()}

    async def fast_worker(n):
        await asyncio.sleep(0.001)
        completed.append(n)
        finished[n].set()

    async def slow_worker(n):
        try:
            await asyncio.Event().wait()
        except BaseException:  # Catch all cancellations
            cancelled.append(n)
            raise

    async def canceller():
        for event in finished.values():
            await event.wait()
        tg.cancel_scope.cancel()

    async with create_task_group() as tg:
        # Fast tasks complete before cancellation
        tg.start_soon(fast_worker, 1)
        tg.start_soon(fast_worker, 2)

        # Slow tasks get cancelled
        tg.start_soon(slow_worker, 3)
        tg.start_soon(slow_worker, 4)

        # Trigger cancellation once both fast tasks have finished
        tg.start_soon(canceller)

    assert set(completed) == {1, 2}  # Fast tasks completed
    assert set(cancelled) == {3, 4}  # Slow tasks cancelled


async def test_taskgroup_cancel_scope_propagation():
    outer_cancelled = False
    inner_cancelled = False
    outer_started = asyncio.Event()

    async def inner_task():
        nonlocal inner_cancelled
        outer_started.set()
        try:
            await asyncio.Event().wait()
        except BaseException:
            inner_cancelled = True
            raise

    async def outer_task():
        nonlocal outer_cancelled
        try:
            async with create_task_group() as inner_tg:
                inner_tg.start_soon(inner_task)
                await asyncio.Event().wait()
        except BaseException:
            outer_cancelled = True
            raise

    async with create_task_group() as tg:
        tg.start_soon(outer_task)
        await outer_started.wait()  # deterministic: inner_task is running
        tg.cancel_scope.cancel()

    assert outer_cancelled
    assert inner_cancelled  # Cancellation propagated to nested task


async def test_a_group_ends_with_a_task_that_was_cancelled_by_itself():
    """asyncio's own group goes on. What waits for the cancelled task's work would then run without it."""
    done = []

    async def gone():
        raise asyncio.CancelledError

    async def slow():
        await asyncio.sleep(0.05)
        done.append("slow")

    async with create_task_group() as tg:
        tg.start_soon(slow)
        tg.start_soon(gone)
    assert done == []
    assert tg.cancel_scope.cancelled_caught
    assert asyncio.current_task().cancelling() == 0


@pytest.mark.parametrize("how", ["cancelled", "failed", "block failed"])
async def test_a_task_started_in_a_group_that_ends_never_runs(how):
    ran = []

    async def late():
        ran.append("late")

    async def cleans_up():
        try:
            await asyncio.Event().wait()
        finally:
            tg.start_soon(late)

    async def fails():
        raise ValueError("x")

    try:
        async with create_task_group() as tg:
            tg.start_soon(cleans_up)
            await asyncio.sleep(0)
            if how == "cancelled":
                tg.cancel_scope.cancel()
                tg.start_soon(late)
            elif how == "failed":
                tg.start_soon(fails)
            else:
                await fails()
    except ExceptionGroup as group:
        assert how != "cancelled"
        assert [str(e) for e in group.exceptions] == ["x"]
    else:
        assert how == "cancelled"
    assert ran == []


async def test_a_group_that_is_over_takes_no_task():
    async def late():
        pass

    async with create_task_group() as tg:
        pass
    with pytest.raises(RuntimeError):
        tg.start_soon(late)


@pytest.mark.parametrize("child_fails", [False, True])
async def test_a_group_cancelled_from_outside_passes_the_cancellation_on(child_fails):
    async def child():
        try:
            await asyncio.Event().wait()
        finally:
            if child_fails:
                raise ValueError("while cleaning up")

    async def host():
        async with create_task_group() as tg:
            tg.start_soon(child)

    task = asyncio.create_task(host())
    await asyncio.sleep(0.01)
    task.cancel()
    await asyncio.wait({task})
    if child_fails:
        assert [str(e) for e in task.exception().exceptions] == ["while cleaning up"]
    else:
        assert task.cancelled()


async def test_an_error_in_a_group_leaves_its_host_uncancelled():
    async def fails():
        raise ValueError("x")

    async def waits():
        await asyncio.Event().wait()

    with pytest.raises(ExceptionGroup):
        async with create_task_group() as tg:
            tg.start_soon(waits)
            tg.start_soon(fails)
    assert asyncio.current_task().cancelling() == 0
    await asyncio.sleep(0)


async def test_a_scope_around_a_failed_group_still_knows_its_own_cancellation():
    async def fails():
        raise ValueError("x")

    with CancelScope() as scope:
        with pytest.raises(ExceptionGroup):
            async with create_task_group() as tg:
                tg.start_soon(fails)
        scope.cancel()
        await asyncio.Event().wait()
    assert scope.cancelled_caught


async def test_a_host_cancelled_from_outside_stays_cancelled_when_it_handles_the_groups_errors():
    went_on = []

    async def child():
        try:
            await asyncio.Event().wait()
        finally:
            raise ValueError("while cleaning up")

    async def host():
        try:
            async with create_task_group() as tg:
                tg.start_soon(child)
        except ExceptionGroup:
            went_on.append(asyncio.current_task().cancelling())
        await asyncio.sleep(0)
        went_on.append("unnoticed")

    task = asyncio.create_task(host())
    await asyncio.sleep(0.01)
    task.cancel()
    await asyncio.wait({task})
    assert task.cancelled()
    assert went_on == [1]


async def test_the_blocks_error_and_a_tasks_error_are_raised_together():
    async def child():
        try:
            await asyncio.Event().wait()
        finally:
            raise ValueError("task")

    with pytest.raises(ExceptionGroup) as raised:
        async with create_task_group() as tg:
            tg.start_soon(child)
            await asyncio.sleep(0)
            raise KeyError("block")
    assert [type(e) for e in raised.value.exceptions] == [KeyError, ValueError]


async def test_a_task_started_after_the_last_one_ended_is_still_waited_for():
    ran = []

    async def one():
        pass

    async def late():
        await asyncio.sleep(0)
        ran.append("late")

    async with create_task_group() as tg:
        tg.start_soon(one)
        task = next(iter(tg._tasks))
        task.add_done_callback(lambda _: tg.start_soon(late))
    assert ran == ["late"]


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
                    await asyncio.Event().wait()
                tg.start_soon(asyncio.sleep, 30)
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
        for _ in range(3):
            await asyncio.sleep(0)
        assert error() is None
    finally:
        gc.enable()


async def _fails_when_cancelled():
    try:
        await asyncio.sleep(10)
    except asyncio.CancelledError:
        raise OSError("the cleanup failed") from None


async def _group_whose_cleanup_fails():
    async with create_task_group() as group:
        group.start_soon(_fails_when_cancelled)


async def _in_a_timeout():
    async with asyncio.timeout(0.01):
        await _group_whose_cleanup_fails()


async def _in_a_scope():
    with move_on_after(0.01):
        await _group_whose_cleanup_fails()


async def _in_a_group():
    async def fails():
        await asyncio.sleep(0.01)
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
        for _ in range(3):
            await asyncio.sleep(0)
        return asyncio.current_task().cancelling()

    assert await asyncio.create_task(host()) == 0


async def test_a_cancellation_from_outside_is_sent_again_after_a_timeout_that_also_ended():
    went_on = []

    async def host():
        with pytest.raises(BaseExceptionGroup):
            async with asyncio.timeout(0.01):
                async with create_task_group() as group:
                    group.start_soon(cleans_up_slowly)
        await asyncio.sleep(0)
        went_on.append(True)

    async def cleans_up_slowly():
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            task.cancel()
            await asyncio.sleep(0)
            raise OSError("the cleanup failed") from None

    task = asyncio.create_task(host())
    with pytest.raises(asyncio.CancelledError):
        await task
    assert went_on == []


async def test_a_host_cancelled_once_more_before_it_waits_is_cancelled_once():
    went_on = []

    async def host():
        with pytest.raises(BaseExceptionGroup):
            await _group_whose_cleanup_fails()
        asyncio.current_task().cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.Event().wait()
        await asyncio.sleep(0)
        went_on.append(True)

    task = asyncio.create_task(host())
    await asyncio.sleep(0.01)
    task.cancel()
    await asyncio.wait({task})
    assert went_on == [True]


async def test_a_cancellation_that_ends_a_group_is_not_sent_again():
    went_on = []

    async def host():
        try:
            async with create_task_group() as tg:
                tg.start_soon(asyncio.sleep, 30)
        except asyncio.CancelledError:
            await asyncio.sleep(0.01)
            went_on.append(1)

    task = asyncio.create_task(host())
    await asyncio.sleep(0)
    task.cancel()
    await task
    assert went_on == [1]


async def test_a_cancellation_the_block_handled_is_not_sent_again_after_an_error():
    went_on = []

    async def host():
        with pytest.raises(ExceptionGroup):
            async with create_task_group():
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    raise ValueError("handled") from None
        await asyncio.sleep(0.01)
        went_on.append(1)

    task = asyncio.create_task(host())
    await asyncio.sleep(0)
    task.cancel()
    await task
    assert went_on == [1]


async def test_a_cancellation_handled_before_a_group_is_not_sent_again_by_it():
    went_on = []

    async def fails():
        raise ValueError("task")

    async def host():
        with pytest.raises(asyncio.CancelledError):
            await asyncio.Event().wait()
        with pytest.raises(ExceptionGroup):
            async with create_task_group() as tg:
                tg.start_soon(fails)
                await asyncio.Event().wait()
        await asyncio.sleep(0.01)
        went_on.append(1)

    task = asyncio.create_task(host())
    await asyncio.sleep(0)
    task.cancel()
    await task
    assert went_on == [1]


async def test_cancelling_the_scope_of_a_group_that_is_over_does_nothing():
    async with create_task_group() as tg:
        pass
    tg.cancel_scope.cancel()
    await asyncio.sleep(0.01)
    assert not tg.cancel_scope.cancel_called
