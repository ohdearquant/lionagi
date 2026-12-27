from contextlib import nullcontext

import anyio
import pytest

from lionagi.ln.concurrency import fail_after, gather, move_on_after


@pytest.mark.slow
@pytest.mark.anyio
async def test_gather_first_error_cancels_peers(anyio_backend):
    peer_ready = anyio.Event()
    failure_released = anyio.Event()
    cancellation_order: list[str] = []

    async def boom():
        await peer_ready.wait()
        failure_released.set()
        raise RuntimeError("x")

    async def peer():
        peer_ready.set()
        try:
            # Once boom releases the barrier and raises, gather has through the
            # next scheduler checkpoint to cancel this peer. A late/absent
            # cancellation lets the checkpoint complete and fails below.
            await failure_released.wait()
            await anyio.lowlevel.checkpoint()
        except BaseException:
            cancellation_order.append("cancelled_before_deadline")
            raise
        raise AssertionError("peer was not cancelled by the next checkpoint")

    with pytest.raises(RuntimeError):
        await gather(boom(), peer(), return_exceptions=False)

    assert cancellation_order == ["cancelled_before_deadline"]


@pytest.mark.anyio
async def test_gather_empty_returns_empty(anyio_backend):
    res = await gather()
    assert res == []


@pytest.mark.anyio
async def test_gather_return_exceptions_true(anyio_backend):
    async def success(x):
        await anyio.sleep(0.001 * x)  # Reduced timing
        return f"result_{x}"

    async def failure(x):
        await anyio.sleep(0.001 * x)  # Reduced timing
        raise ValueError(f"error_{x}")

    # Mix successes and failures
    results = await gather(success(1), failure(2), success(3), failure(4), return_exceptions=True)

    assert len(results) == 4
    assert results[0] == "result_1"
    assert isinstance(results[1], ValueError)
    assert str(results[1]) == "error_2"
    assert results[2] == "result_3"
    assert isinstance(results[3], ValueError)
    assert str(results[3]) == "error_4"


@pytest.mark.anyio
async def test_gather_return_exceptions_preserves_order(anyio_backend):
    async def task(i):
        # Reverse sleep times to test order preservation
        await anyio.sleep(0.001 * (6 - i))  # Much reduced timing
        if i % 2 == 0:
            return i
        raise RuntimeError(f"error_{i}")

    results = await gather(*[task(i) for i in range(6)], return_exceptions=True)

    assert len(results) == 6
    for i in range(6):
        if i % 2 == 0:
            assert results[i] == i
        else:
            assert isinstance(results[i], RuntimeError)
            assert str(results[i]) == f"error_{i}"


# NOTE: Lines 82 and 168 are defensive code for rare edge cases where
# an ExceptionGroup contains ONLY cancellation exceptions. These are
# extremely difficult to test reliably due to the nature of structured
# concurrency and cancellation propagation. They represent defensive
# programming for theoretical edge cases that are unlikely to occur in practice.
