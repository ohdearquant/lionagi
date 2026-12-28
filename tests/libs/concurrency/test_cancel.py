import asyncio

import pytest

from lionagi.ln.concurrency import (
    CancelScope,
    create_task_group,
    current_time,
    fail_after,
    move_on_after,
)


async def test_fail_after_zero_deadline_raises_fast():
    completed = False
    with pytest.raises(TimeoutError):
        with fail_after(0):
            await asyncio.sleep(0)
            completed = True
    assert completed is False


async def test_move_on_after_zero_deadline_sets_flag():
    with move_on_after(0) as scope:
        await asyncio.sleep(0.001)
    assert scope.cancelled_caught is True


async def test_nested_scopes_fail_after_inside_move_on_after():
    # Outer move_on_after should swallow, inner fail_after should raise within block.
    with move_on_after(0.1) as outer:
        with pytest.raises(TimeoutError):
            with fail_after(0.01):
                await asyncio.sleep(0.05)
    assert outer.cancelled_caught is False  # inner raised before outer deadline


async def test_none_timeout_still_cancellable():
    cancelled = False
    work_started = asyncio.Event()

    async def work():
        nonlocal cancelled
        try:
            with fail_after(None):  # No timeout
                work_started.set()
                await asyncio.sleep(1.0)
        except BaseException:
            cancelled = True
            raise

    async with create_task_group() as tg:
        tg.start_soon(work)
        await work_started.wait()  # deterministic: work is inside fail_after
        tg.cancel_scope.cancel()

    assert cancelled is True


async def test_none_move_on_after_still_cancellable():
    cancelled = False
    work_started = asyncio.Event()

    async def work():
        nonlocal cancelled
        try:
            with move_on_after(None) as scope:  # noqa: F841
                work_started.set()
                await asyncio.sleep(1.0)
        except BaseException:
            cancelled = True
            raise
        # Should not reach here due to outer cancellation
        assert False, "Should have been cancelled"

    async with create_task_group() as tg:
        tg.start_soon(work)
        await work_started.wait()  # deterministic: work is inside move_on_after
        tg.cancel_scope.cancel()

    assert cancelled is True


async def test_fail_after_none_completes_successfully():
    completed = False
    with fail_after(None) as scope:
        await asyncio.sleep(0.001)
        completed = True
    assert completed is True
    assert scope is not None


async def test_move_on_after_none_completes_successfully():
    completed = False
    with move_on_after(None) as scope:
        await asyncio.sleep(0.001)
        completed = True
    assert completed is True
    assert scope.cancelled_caught is False


async def test_a_scope_ends_only_the_cancellation_it_sent():
    started = asyncio.Event()
    seen = []

    async def work():
        with CancelScope() as scope:
            scopes.append(scope)
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                seen.append(asyncio.current_task().cancelling())
        seen.append("after")

    for from_outside in (False, True):
        scopes = []
        started.clear()
        seen.clear()
        task = asyncio.create_task(work())
        await started.wait()
        scopes[0].cancel()
        if from_outside:
            task.cancel()
        await asyncio.wait({task})
        assert task.cancelled() is from_outside
        assert scopes[0].cancelled_caught is not from_outside
        assert seen == ([2] if from_outside else [1, "after"])


async def test_the_outer_of_two_cancelled_scopes_catches_it():
    with CancelScope() as outer:
        with CancelScope() as inner:
            inner.cancel()
            outer.cancel()
            await asyncio.Event().wait()
        pytest.fail("the outer scope was cancelled as well")
    assert (inner.cancelled_caught, outer.cancelled_caught) == (False, True)
    assert asyncio.current_task().cancelling() == 0


async def test_a_scope_that_cancels_itself_leaves_nothing_behind():
    loop, errors = asyncio.get_running_loop(), []
    loop.set_exception_handler(lambda _, context: errors.append(context))
    with CancelScope() as scope:
        scope.cancel()
    assert scope.cancel_called and not scope.cancelled_caught
    await asyncio.sleep(0)
    assert asyncio.current_task().cancelling() == 0
    scope.cancel()  # it is over
    await asyncio.sleep(0)
    assert errors == []


async def test_a_scope_that_is_cancelled_twice_sends_one_cancellation():
    loop = asyncio.get_running_loop()
    with CancelScope() as scope:
        loop.call_soon(scope.cancel)
        loop.call_soon(scope.cancel)
        await asyncio.Event().wait()
    assert scope.cancelled_caught
    assert asyncio.current_task().cancelling() == 0


async def test_a_scope_knows_its_cancellation_in_a_task_that_was_cancelled_before():
    async def cleans_up():
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            with move_on_after(0.01) as scope:
                await asyncio.Event().wait()
            return scope.cancelled_caught

    task = asyncio.create_task(cleans_up())
    await asyncio.sleep(0)
    task.cancel()
    assert await task is True


async def test_a_scope_cancelled_before_it_is_entered_ends_at_the_first_wait():
    scope = CancelScope()
    scope.cancel()
    reached = []
    with scope:
        reached.append("inside")
        await asyncio.Event().wait()
    assert reached == ["inside"] and scope.cancelled_caught
    with pytest.raises(RuntimeError, match="entered once"):
        scope.__enter__()


async def test_code_that_catches_the_cancellation_goes_on():
    with CancelScope() as scope:
        scope.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.Event().wait()
        await asyncio.sleep(0)
    assert not scope.cancelled_caught
    assert asyncio.current_task().cancelling() == 0


async def test_an_error_beside_the_cancellation_is_raised():
    with pytest.raises(ValueError, match="while cleaning up"):
        with CancelScope() as scope:
            scope.cancel()
            try:
                await asyncio.Event().wait()
            finally:
                raise ValueError("while cleaning up")
    assert asyncio.current_task().cancelling() == 0


async def test_fail_after_raises_no_timeout_for_a_scope_that_was_cancelled_by_hand():
    with fail_after(60) as scope:
        scope.cancel()
        await asyncio.Event().wait()
    assert scope.cancelled_caught


async def test_a_deadline_is_a_time_of_the_loops_clock():
    with CancelScope(deadline=current_time() + 0.01) as scope:
        await asyncio.Event().wait()
    assert scope.cancelled_caught and current_time() >= scope.deadline


async def test_a_timer_of_a_scope_that_ended_in_time_does_nothing():
    with move_on_after(0.01) as scope:
        pass
    await asyncio.sleep(0.03)
    assert not scope.cancel_called


def test_a_scope_needs_a_task():
    with pytest.raises(RuntimeError):
        CancelScope().__enter__()


class _EarlyTimers(asyncio.SelectorEventLoop):
    """Its timers may run up to 15.6 ms early, as asyncio's do where the clock is that coarse."""

    def __init__(self):
        super().__init__()
        self._clock_resolution = 0.015625


def test_a_deadline_ends_nothing_before_its_time():
    async def main():
        async def busy():
            while True:
                await asyncio.sleep(0.001)

        beside = asyncio.create_task(busy())
        for _ in range(5):
            with pytest.raises(TimeoutError):
                with fail_after(0.03) as scope:
                    await asyncio.sleep(1)
            assert current_time() >= scope.deadline
        beside.cancel()

    with asyncio.Runner(loop_factory=_EarlyTimers) as runner:
        runner.run(main())
