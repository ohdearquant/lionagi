import asyncio
import contextlib
import gc

import anyio
import pytest

from lionagi.ln.concurrency import fail_after, is_cancelled


@pytest.mark.anyio
async def test_is_cancelled_true_for_backend_exception(anyio_backend):
    caught = {}
    victim_started = anyio.Event()

    async def victim():
        try:
            victim_started.set()
            await anyio.sleep(0.1)
        except BaseException as e:
            caught["e"] = e
            raise

    async with anyio.create_task_group() as tg:
        tg.start_soon(victim)
        await victim_started.wait()  # deterministic: victim is sleeping
        tg.cancel_scope.cancel()

    assert "e" in caught and is_cancelled(caught["e"])


# shield_quietly keeps asyncio.shield's behaviour for the caller and never hands the
# inner's failure to the loop's exception handler.


@contextlib.contextmanager
def _recording_loop_handler():
    """Replace the running loop's exception handler with one that records its calls."""
    loop = asyncio.get_running_loop()
    previous = loop.get_exception_handler()
    calls = []
    loop.set_exception_handler(lambda _loop, context: calls.append(context))
    try:
        yield calls
    finally:
        loop.set_exception_handler(previous)


async def _settle():
    """Let the loop run the callbacks that a finished task has queued."""
    for _ in range(10):
        await asyncio.sleep(0)


async def _await_shielded(shield_fn, arg):
    return await shield_fn(arg)


def _callback_count(fut):
    """Done callbacks on *fut*, counted as the standard library's own repr reads them."""
    return len(fut._callbacks or ())


async def _cancelled_wait(shield_fn, inner):
    """Wait on *inner* through *shield_fn* and cancel the wait while *inner* is pending."""
    caller = asyncio.ensure_future(_await_shielded(shield_fn, inner))
    await _settle()
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller
    await _settle()
