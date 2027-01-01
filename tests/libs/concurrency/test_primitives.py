"""`Lock`, `Semaphore` and `CapacityLimiter`."""

import asyncio
import math

import pytest

from lionagi.ln.concurrency import CapacityLimiter, Lock, Semaphore


async def _settle():
    for _ in range(5):
        await asyncio.sleep(0)


@pytest.mark.parametrize(
    ("make", "places"),
    [(Lock, 1), (lambda: Semaphore(2), 2), (lambda: CapacityLimiter(2.5), 2)],
    ids=["lock", "semaphore", "limiter"],
)
async def test_as_many_as_there_are_places_are_inside_in_the_order_they_came(make, places):
    shared, inside, most, order = make(), set(), 0, []

    async def enter(n):
        nonlocal most
        async with shared:
            inside.add(n)
            order.append(n)
            most = max(most, len(inside))
            await _settle()
            inside.remove(n)

    await asyncio.gather(*(enter(n) for n in range(6)))
    assert most == places
    assert order == list(range(6))


def test_what_was_waited_for_in_one_loop_is_waited_for_in_another():
    lock, inside = Lock(), []

    async def hold(n):
        async with lock:
            await asyncio.sleep(0)
            inside.append(n)

    async def contend():
        await asyncio.gather(hold(1), hold(2))

    asyncio.run(contend())
    asyncio.run(contend())
    assert inside == [1, 2, 1, 2]


async def test_a_lock_refuses_the_task_that_holds_it_and_a_release_by_another():
    async def release():
        lock.release()

    lock = Lock()
    async with lock:
        with pytest.raises(RuntimeError, match="already holds"):
            await lock.acquire()
        with pytest.raises(RuntimeError, match="does not hold"):
            await asyncio.create_task(release())
    with pytest.raises(RuntimeError, match="does not hold"):
        lock.release()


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


async def test_a_cancelled_waiter_is_not_kept_while_the_place_is_held():
    semaphore = Semaphore(1)
    async with semaphore:
        waiting = asyncio.create_task(semaphore.acquire())
        await _settle()
        assert len(semaphore._waiting) == 1
        waiting.cancel()
        await asyncio.wait({waiting})
        assert not semaphore._waiting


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


async def test_a_limiter_that_grows_lets_the_waiting_in_and_one_that_shrinks_waits_for_its_tokens():
    limiter = CapacityLimiter(1)
    await limiter.acquire()
    waiting = [asyncio.create_task(limiter.acquire()) for _ in range(2)]
    await _settle()
    limiter.total_tokens = 3
    await asyncio.wait_for(asyncio.gather(*waiting), 1)
    assert (limiter.borrowed_tokens, limiter.available_tokens) == (3, 0)
    limiter.total_tokens = 1
    assert (limiter.total_tokens, limiter.available_tokens) == (1, -2)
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


async def test_a_limiter_may_have_no_limit_and_one_task_may_hold_more_than_one_token():
    limiter = CapacityLimiter(math.inf)
    async with limiter, limiter:
        assert (limiter.borrowed_tokens, limiter.available_tokens) == (2, math.inf)
        limiter.total_tokens = 3
        assert limiter.available_tokens == 1
        limiter.total_tokens = math.inf
    assert limiter.borrowed_tokens == 0


async def test_a_semaphore_grows_by_a_release_without_an_acquire():
    semaphore = Semaphore(0)
    waiting = asyncio.create_task(semaphore.acquire())
    await _settle()
    assert not waiting.done()
    semaphore.release()
    await asyncio.wait_for(waiting, 1)


def test_numbers_that_are_no_places_are_refused():
    limiter = CapacityLimiter(5)
    for number in (0, -1):
        with pytest.raises(ValueError, match="total_tokens must be > 0"):
            CapacityLimiter(number)
        with pytest.raises(ValueError, match="total_tokens must be > 0"):
            limiter.total_tokens = number
    assert limiter.total_tokens == 5
    with pytest.raises(ValueError, match="initial_value must be >= 0"):
        Semaphore(-1)
