"""The most calls a model has in flight at once, on any event loop (ADR-0158 D6)."""

import asyncio
import threading
import time

import pytest

from lionagi.conversation._slots import Slots


async def _hold(slots, seen, name, until):
    async with slots:
        seen.append(name)
        await until.wait()


@pytest.mark.asyncio
async def test_the_calls_over_the_limit_wait_and_go_in_the_order_they_came():
    slots, seen, until = Slots(2), [], asyncio.Event()
    calls = [asyncio.create_task(_hold(slots, seen, n, until)) for n in range(5)]
    await asyncio.sleep(0.01)
    assert seen == [0, 1]
    until.set()
    await asyncio.gather(*calls)
    assert seen == [0, 1, 2, 3, 4]
    async with slots, slots:  # every place came back
        pass


@pytest.mark.asyncio
async def test_a_call_cancelled_while_it_waits_takes_no_place():
    slots, seen, until = Slots(1), [], asyncio.Event()
    first = asyncio.create_task(_hold(slots, seen, "first", until))
    await asyncio.sleep(0)
    second = asyncio.create_task(_hold(slots, seen, "second", until))
    third = asyncio.create_task(_hold(slots, seen, "third", until))
    await asyncio.sleep(0)
    second.cancel()
    until.set()
    await asyncio.gather(first, third)
    assert seen == ["first", "third"]
    with pytest.raises(asyncio.CancelledError):
        await second


@pytest.mark.asyncio
async def test_a_call_cancelled_as_its_place_arrives_passes_the_place_on():
    slots, seen, until, failed = Slots(1), [], asyncio.Event(), []
    asyncio.get_running_loop().set_exception_handler(lambda _, said: failed.append(said))
    await slots.__aenter__()
    second = asyncio.create_task(_hold(slots, seen, "second", until))
    third = asyncio.create_task(_hold(slots, seen, "third", until))
    await asyncio.sleep(0)
    await slots.__aexit__()  # the place is on its way to the second, which has not run since
    second.cancel()
    until.set()
    await asyncio.wait_for(third, 1)
    assert seen == ["third"] and failed == []
    async with asyncio.timeout(1), slots:
        pass


async def test_a_place_that_is_lent_goes_to_one_call_at_a_time():
    slots = Slots(2)
    held = await slots.take()  # by a call that waits for others, and lends them its place
    lent = slots.lend()
    first, second = await slots.take([lent]), await slots.take([lent])
    assert (held, first, second) == (slots, lent, slots)
    third, fourth, other = (
        asyncio.create_task(slots.take(places)) for places in ([lent], [lent], [])
    )
    await asyncio.sleep(0.01)
    assert not (third.done() or fourth.done() or other.done())
    first.release()
    assert await asyncio.wait_for(third, 1) is lent and not other.done()
    second.release()  # whichever is free first, and those who wait have come in this order
    assert await asyncio.wait_for(fourth, 1) is slots and not other.done()
    fourth.result().release()
    assert await asyncio.wait_for(other, 1) is slots


async def test_a_call_that_outlives_the_one_that_lent_it_a_place_has_that_until_it_ends():
    slots = Slots(1)
    await slots.take()
    lent = slots.lend()
    first = await slots.take([lent])
    second = asyncio.create_task(slots.take([lent]))
    await asyncio.sleep(0)
    lent.end()
    await asyncio.sleep(0.01)
    assert not second.done()
    first.release()
    assert await asyncio.wait_for(second, 1) is slots
    second.result().release()
    assert slots._taken == lent._taken == 0
    assert await slots.take([lent]) is slots  # nothing is lent any more


async def test_a_lent_place_is_lent_on():
    slots = Slots(1)
    first = (await slots.take()).lend()
    second = (await slots.take([first])).lend()
    assert await slots.take([first, second]) is second and second.whole is slots
    for place in (second, first):
        assert slots._taken == 1
        place.end()
    second.release()  # the last to go returns it for all three
    assert slots._taken == first._taken == second._taken == 0


@pytest.mark.parametrize("arrives", [False, True])
async def test_a_call_that_waits_for_two_places_and_is_cancelled_has_neither(arrives):
    slots = Slots(1)
    await slots.take()
    lent = slots.lend()
    await slots.take([lent])
    second = asyncio.create_task(slots.take([lent]))
    await asyncio.sleep(0)
    if arrives:
        lent.release()  # its place is on the way
    second.cancel()
    with pytest.raises(asyncio.CancelledError):
        await second
    if not arrives:
        lent.release()
    slots.release()
    async with asyncio.timeout(1), slots, lent:  # both came back, once
        assert slots._taken == lent._taken == 1


def test_the_limit_holds_across_event_loops():
    slots, inside, most, lock = Slots(2), 0, 0, threading.Lock()

    async def call():
        nonlocal inside, most
        async with slots:
            with lock:
                inside += 1
                most = max(most, inside)
            await asyncio.sleep(0.005)
            with lock:
                inside -= 1

    async def several():
        await asyncio.gather(*(call() for _ in range(5)))

    threads = [threading.Thread(target=asyncio.run, args=(several(),)) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert not any(t.is_alive() for t in threads)
    assert most == 2


def test_a_place_is_not_given_to_a_loop_that_is_gone():
    slots = Slots(1)
    asyncio.run(slots.__aenter__())

    async def wait():
        async with slots:
            pass

    loop = asyncio.new_event_loop()
    task = loop.create_task(wait())
    loop.run_until_complete(asyncio.sleep(0))
    loop.close()  # with the call still waiting

    async def after():
        await slots.__aexit__()
        async with asyncio.timeout(1), slots:
            return time.monotonic()

    assert asyncio.run(after())
    task._log_destroy_pending = False
