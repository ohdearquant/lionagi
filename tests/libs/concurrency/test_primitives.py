import asyncio
import math

import pytest

from lionagi.ln.concurrency import CapacityLimiter, Lock, Semaphore, create_task_group


async def test_capacity_limiter_one_token():
    lim = CapacityLimiter(1)
    entered = 0
    max_conc = 0

    async def w():
        nonlocal entered, max_conc
        await lim.acquire()
        entered += 1
        max_conc = max(max_conc, entered)
        await asyncio.sleep(0.01)
        entered -= 1
        lim.release()

    async with create_task_group() as tg:
        for _ in range(5):
            tg.start_soon(w)

    assert max_conc == 1


async def test_lock_is_a_context_manager():
    lock = Lock()
    inside = []
    async with lock:
        inside.append(True)
    assert inside == [True], "Code inside lock context should have run"

    # Acquiring the lock again sequentially should succeed
    inside.clear()
    async with lock:
        inside.append(True)
    assert inside == [True]


async def test_semaphore_limits_exactly():
    sem = Semaphore(2)
    conc = 0
    maxc = 0

    async def w():
        nonlocal conc, maxc
        async with sem:
            conc += 1
            maxc = max(maxc, conc)
            await asyncio.sleep(0.01)
            conc -= 1

    async with create_task_group() as tg:
        for _ in range(6):
            tg.start_soon(w)
    assert maxc <= 2


async def test_lock_mutual_exclusion():
    lock = Lock()
    counter = 0
    TASKS = 10  # Further reduced
    INCREMENTS = 10  # Further reduced

    async def increment():
        nonlocal counter
        for _ in range(INCREMENTS):
            async with lock:
                # Critical section
                temp = counter
                await asyncio.sleep(0)  # Force context switch
                counter = temp + 1

    async with create_task_group() as tg:
        for _ in range(TASKS):
            tg.start_soon(increment)

    # Without lock, we'd lose increments due to race conditions
    assert counter == TASKS * INCREMENTS


async def test_semaphore_strict_limit():
    sem = Semaphore(3)
    active = 0
    max_active = 0
    violations = []

    async def worker(i):
        nonlocal active, max_active
        async with sem:
            active += 1
            max_active = max(max_active, active)
            if active > 3:
                violations.append(f"Task {i}: {active} concurrent")
            await asyncio.sleep(0.001)  # Minimal sleep
            active -= 1

    async with create_task_group() as tg:
        for i in range(10):  # Reduced from 20
            tg.start_soon(worker, i)

    assert max_active == 3
    assert not violations, f"Semaphore violations: {violations}"


async def test_capacity_limiter_dynamic_adjustment():
    limiter = CapacityLimiter(2)

    # Initially should allow 2 tokens
    assert limiter.total_tokens == 2
    assert limiter.available_tokens == 2
    assert limiter.borrowed_tokens == 0

    # Acquire one token using context manager
    async with limiter:
        assert limiter.available_tokens == 1
        assert limiter.borrowed_tokens == 1

        # Dynamically increase capacity while holding a token
        limiter.total_tokens = 4
        assert limiter.available_tokens == 3  # 4 total - 1 borrowed
        assert limiter.borrowed_tokens == 1

    # After release
    assert limiter.available_tokens == 4
    assert limiter.borrowed_tokens == 0

    # Test multiple acquisitions with increased capacity using context managers
    tokens_held = []

    async def acquire_and_hold():
        async with limiter:
            tokens_held.append(True)

    # Start multiple tasks to acquire tokens
    async with create_task_group() as tg:
        for _ in range(3):
            tg.start_soon(acquire_and_hold)

    assert len(tokens_held) == 3
    # After all context managers exit, tokens should be released
    assert limiter.borrowed_tokens == 0
    assert limiter.available_tokens == 4


async def test_capacity_limiter_is_async_context_manager():
    lim = CapacityLimiter(2)
    async with lim:
        assert lim.borrowed_tokens == 1
        assert lim.available_tokens == 1
    assert lim.borrowed_tokens == 0
    assert lim.available_tokens == 2


async def test_event_signaling():
    event = asyncio.Event()
    results = []

    async def waiter(n):
        await event.wait()
        results.append(n)

    # Start waiters
    async with create_task_group() as tg:
        for i in range(5):
            tg.start_soon(waiter, i)

        # Give waiters time to start waiting
        await asyncio.sleep(0.01)
        assert not event.is_set()
        assert results == []

        # Signal all waiters
        event.set()
        assert event.is_set()

    # All waiters should have been signaled
    assert set(results) == {0, 1, 2, 3, 4}


# Tests for missing coverage lines


def test_semaphore_negative_initial_value():
    with pytest.raises(ValueError, match="initial_value must be >= 0"):
        Semaphore(-1)


def test_capacity_limiter_invalid_total_tokens():
    with pytest.raises(ValueError, match="total_tokens must be > 0"):
        CapacityLimiter(0)

    with pytest.raises(ValueError, match="total_tokens must be > 0"):
        CapacityLimiter(-1)


def test_capacity_limiter_invalid_total_tokens_setter():
    limiter = CapacityLimiter(5)

    with pytest.raises(ValueError, match="total_tokens must be > 0"):
        limiter.total_tokens = 0

    with pytest.raises(ValueError, match="total_tokens must be > 0"):
        limiter.total_tokens = -1


async def _settle():
    for _ in range(5):
        await asyncio.sleep(0)


async def test_a_lock_refuses_the_task_that_holds_it_and_a_release_by_another():
    lock = Lock()
    async with lock:
        with pytest.raises(RuntimeError, match="already holds"):
            await lock.acquire()

        async def other():
            lock.release()

        with pytest.raises(RuntimeError, match="does not hold"):
            await asyncio.create_task(other())
    with pytest.raises(RuntimeError, match="does not hold"):
        lock.release()


def test_a_lock_that_was_waited_for_in_one_loop_is_waited_for_in_another():
    lock = Lock()

    async def contend():
        inside = []

        async def hold(n):
            async with lock:
                await asyncio.sleep(0)
                inside.append(n)

        await asyncio.gather(hold(1), hold(2))
        return inside

    assert asyncio.run(contend()) == [1, 2]
    assert asyncio.run(contend()) == [1, 2]


@pytest.mark.parametrize("given", [False, True], ids=["still-waiting", "just-given"])
async def test_a_cancelled_waiter_leaves_its_place_to_the_next(given):
    semaphore = Semaphore(1)
    await semaphore.acquire()
    first = asyncio.create_task(semaphore.acquire())
    second = asyncio.create_task(semaphore.acquire())
    await _settle()
    if given:
        semaphore.release()  # the place is the first's now, which has not run yet
        first.cancel()
    else:
        first.cancel()
        semaphore.release()
    await asyncio.wait_for(second, 1)
    assert first.cancelled()
    third = asyncio.create_task(semaphore.acquire())
    await _settle()
    assert not third.done()
    semaphore.release()
    await asyncio.wait_for(third, 1)


async def test_places_are_given_in_the_order_they_were_asked_for():
    semaphore = Semaphore(1)
    order = []

    async def ask(n):
        async with semaphore:
            order.append(n)
            await asyncio.sleep(0)

    await asyncio.gather(*(ask(n) for n in range(5)))
    assert order == list(range(5))


async def test_a_limiter_that_grows_lets_the_waiting_in_and_one_that_shrinks_waits_for_its_tokens():
    limiter = CapacityLimiter(1)
    await limiter.acquire()
    waiting = [asyncio.create_task(limiter.acquire()) for _ in range(2)]
    await _settle()
    limiter.total_tokens = 3
    await asyncio.wait_for(asyncio.gather(*waiting), 1)
    assert limiter.borrowed_tokens == 3
    limiter.total_tokens = 1
    assert limiter.available_tokens == -2
    late = asyncio.create_task(limiter.acquire())
    for _ in range(2):
        limiter.release()
        await _settle()
        assert not late.done()
    limiter.release()
    await asyncio.wait_for(late, 1)
    limiter.release()
    with pytest.raises(RuntimeError, match="no token"):
        limiter.release()


async def test_tasks_that_find_a_place_take_turns_and_one_cancelled_there_gives_it_back():
    order = []

    async def one(n):
        async with Lock():
            order.append(n)
            async with Semaphore(1):
                order.append(n)

    await asyncio.gather(one(1), one(2))
    assert order == [1, 2, 1, 2]

    limiter = CapacityLimiter(1)
    task = asyncio.create_task(limiter.acquire())
    await asyncio.sleep(0)
    assert limiter.borrowed_tokens == 1
    task.cancel()
    await asyncio.wait({task})
    assert task.cancelled()
    assert limiter.borrowed_tokens == 0


@pytest.mark.parametrize("total", [2, math.inf])
async def test_a_limiter_without_a_limit_may_be_given_one(total):
    limiter = CapacityLimiter(math.inf)
    await limiter.acquire()
    assert limiter.borrowed_tokens == 1
    limiter.total_tokens = total
    assert (limiter.borrowed_tokens, limiter.available_tokens) == (1, total - 1)
    async with asyncio.timeout(1):
        await limiter.acquire()
    assert limiter.borrowed_tokens == 2
    limiter.total_tokens = math.inf
    limiter.release()
    limiter.release()
    with pytest.raises(RuntimeError, match="no token"):
        limiter.release()


async def test_a_task_that_acquires_a_limiter_twice_holds_two_tokens():
    limiter = CapacityLimiter(2)
    async with limiter, limiter:
        assert limiter.borrowed_tokens == 2
    assert limiter.borrowed_tokens == 0
