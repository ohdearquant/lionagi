"""What work in progress gives its program one item at a time, and how the two wait for each other."""

import asyncio
from contextlib import aclosing

import pytest

from lionagi.conversation._chat import Admission
from lionagi.conversation._operation import Feed, given

from ._programs import New, settle


async def test_the_work_goes_on_once_every_item_is_taken_and_the_next_is_asked_for():
    feed = Feed()
    feed.put("a")
    feed.put("b")
    taken = asyncio.create_task(feed.taken())
    assert await feed.next() == "a"
    assert await feed.next() == "b"
    await settle()
    assert not taken.done()
    asking = asyncio.create_task(feed.next())
    assert await asyncio.wait_for(taken, 5) is True
    feed.put("c")
    assert await asyncio.wait_for(asking, 5) == "c"


async def test_nobody_waits_for_a_program_that_left():
    feed = Feed()
    feed.put("a")
    waits = asyncio.create_task(feed.taken())
    await settle()
    feed.close()
    assert await asyncio.wait_for(waits, 5) is False
    feed.put("b")  # said on the way out
    assert await asyncio.wait_for(feed.taken(), 5) is False


@pytest.mark.parametrize("leaves", ["closes", "is cancelled"])
async def test_who_closes_tells_the_work_to_end_and_who_is_cancelled_cancels_it(leaves):
    feed, ended, told = Feed(), [], asyncio.Event()
    feed.admission = Admission(New().branch)

    async def work():
        feed.put("a")
        try:
            await told.wait()
            ended.append("told")
        except asyncio.CancelledError:
            ended.append("cancelled")
            raise

    async def reads():
        async with aclosing(given(feed, work, close=told.set)) as items:
            async for _ in items:
                if leaves == "closes":
                    return

    reader = asyncio.create_task(reads())
    await settle()
    if leaves == "is cancelled":
        reader.cancel()
    await asyncio.wait({reader}, timeout=5)
    assert ended == ["told" if leaves == "closes" else "cancelled"]
