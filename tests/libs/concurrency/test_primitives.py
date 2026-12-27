import anyio
import pytest

from lionagi.ln.concurrency import CapacityLimiter, Event, Lock, Semaphore


@pytest.mark.anyio
async def test_capacity_limiter_one_token(anyio_backend):
    lim = CapacityLimiter(1)
    entered = 0
    max_conc = 0

    async def w():
        nonlocal entered, max_conc
        await lim.acquire()
        entered += 1
        max_conc = max(max_conc, entered)
        await anyio.sleep(0.01)
        entered -= 1
        lim.release()

    async with anyio.create_task_group() as tg:
        for _ in range(5):
            tg.start_soon(w)

    assert max_conc == 1


@pytest.mark.anyio
async def test_lock_is_a_context_manager(anyio_backend):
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


@pytest.mark.anyio
async def test_semaphore_limits_exactly(anyio_backend):
    sem = Semaphore(2)
    conc = 0
    maxc = 0

    async def w():
        nonlocal conc, maxc
        async with sem:
            conc += 1
            maxc = max(maxc, conc)
            await anyio.sleep(0.01)
            conc -= 1

    async with anyio.create_task_group() as tg:
        for _ in range(6):
            tg.start_soon(w)
    assert maxc <= 2


@pytest.mark.anyio
async def test_lock_mutual_exclusion(anyio_backend):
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
                await anyio.sleep(0)  # Force context switch
                counter = temp + 1

    async with anyio.create_task_group() as tg:
        for _ in range(TASKS):
            tg.start_soon(increment)

    # Without lock, we'd lose increments due to race conditions
    assert counter == TASKS * INCREMENTS


@pytest.mark.anyio
async def test_semaphore_strict_limit(anyio_backend):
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
            await anyio.sleep(0.001)  # Minimal sleep
            active -= 1

    async with anyio.create_task_group() as tg:
        for i in range(10):  # Reduced from 20
            tg.start_soon(worker, i)

    assert max_active == 3
    assert not violations, f"Semaphore violations: {violations}"


@pytest.mark.anyio
async def test_capacity_limiter_dynamic_adjustment(anyio_backend):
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
    async with anyio.create_task_group() as tg:
        for _ in range(3):
            tg.start_soon(acquire_and_hold)

    assert len(tokens_held) == 3
    # After all context managers exit, tokens should be released
    assert limiter.borrowed_tokens == 0
    assert limiter.available_tokens == 4


@pytest.mark.anyio
async def test_capacity_limiter_is_async_context_manager(anyio_backend):
    lim = CapacityLimiter(2)
    async with lim:
        assert lim.borrowed_tokens == 1
        assert lim.available_tokens == 1
    assert lim.borrowed_tokens == 0
    assert lim.available_tokens == 2


@pytest.mark.anyio
async def test_event_signaling(anyio_backend):
    event = Event()
    results = []

    async def waiter(n):
        await event.wait()
        results.append(n)

    # Start waiters
    async with anyio.create_task_group() as tg:
        for i in range(5):
            tg.start_soon(waiter, i)

        # Give waiters time to start waiting
        await anyio.sleep(0.01)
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


def test_capacity_limiter_remaining_tokens_property():
    limiter = CapacityLimiter(5)
    # remaining_tokens is deprecated but should return available_tokens
    assert limiter.remaining_tokens == 5
    assert limiter.remaining_tokens == limiter.available_tokens


def test_capacity_limiter_invalid_total_tokens_setter():
    limiter = CapacityLimiter(5)

    with pytest.raises(ValueError, match="total_tokens must be > 0"):
        limiter.total_tokens = 0

    with pytest.raises(ValueError, match="total_tokens must be > 0"):
        limiter.total_tokens = -1


@pytest.mark.anyio
async def test_capacity_limiter_acquire_on_behalf_of(anyio_backend):
    limiter = CapacityLimiter(2)

    class Borrower:
        pass

    borrower = Borrower()

    # Initially all tokens available
    assert limiter.available_tokens == 2
    assert limiter.borrowed_tokens == 0

    # Test the async acquire method
    await limiter.acquire_on_behalf_of(borrower)
    assert limiter.borrowed_tokens == 1
    assert limiter.available_tokens == 1

    # Release is synchronous
    limiter.release_on_behalf_of(borrower)
    assert limiter.borrowed_tokens == 0
    assert limiter.available_tokens == 2


@pytest.mark.anyio
async def test_capacity_limiter_release_on_behalf_of(anyio_backend):
    limiter = CapacityLimiter(3)

    borrower1 = object()
    borrower2 = object()

    # Test multiple acquire/release cycles
    await limiter.acquire_on_behalf_of(borrower1)
    assert limiter.borrowed_tokens == 1

    await limiter.acquire_on_behalf_of(borrower2)
    assert limiter.borrowed_tokens == 2

    # Release is synchronous
    limiter.release_on_behalf_of(borrower1)
    assert limiter.borrowed_tokens == 1

    limiter.release_on_behalf_of(borrower2)
    assert limiter.borrowed_tokens == 0


@pytest.mark.anyio
async def test_event_statistics(anyio_backend):
    event = Event()

    # Get statistics - should not raise
    stats = event.statistics()

    # Statistics should be an anyio.EventStatistics object
    assert hasattr(stats, "tasks_waiting")

    # Initially no tasks waiting
    assert stats.tasks_waiting == 0

    # Start some waiters
    async def waiter():
        await event.wait()

    async with anyio.create_task_group() as tg:
        for _ in range(3):
            tg.start_soon(waiter)

        # Give waiters time to start waiting
        await anyio.sleep(0.01)

        # Check statistics while tasks are waiting
        stats = event.statistics()
        assert stats.tasks_waiting == 3

        # Signal the event
        event.set()
