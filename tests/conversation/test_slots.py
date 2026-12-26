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
