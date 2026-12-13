# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

import asyncio
from unittest.mock import patch

import pytest

from lionagi.protocols.generic.event import EventStatus
from lionagi.service.connections.api_calling import APICalling
from lionagi.service.imodel import iModel


class TestiModelRateLimitingEdgeCases:
    """Tests for rate limiting edge cases and boundary conditions."""

    def test_zero_rate_limits(self):
        imodel = iModel(
            provider="openai",
            model="gpt-4.1-mini",
            api_key="test-key",
            limit_requests=0,
            limit_tokens=0,
        )
        # Zero means unlimited
        assert imodel.executor.config["limit_requests"] == 0

    def test_negative_rate_limits(self):
        imodel = iModel(
            provider="openai",
            model="gpt-4.1-mini",
            api_key="test-key",
            limit_requests=-10,
        )
        # Negative values may be treated as unlimited
        assert imodel.executor.config["limit_requests"] == -10

    def test_extremely_high_rate_limits(self):
        imodel = iModel(
            provider="openai",
            model="gpt-4.1-mini",
            api_key="test-key",
            limit_requests=1000000,
            limit_tokens=100000000,
        )
        assert imodel.executor.config["limit_requests"] == 1000000

    def test_zero_queue_capacity(self):
        imodel = iModel(
            provider="openai",
            model="gpt-4.1-mini",
            api_key="test-key",
            queue_capacity=0,
        )
        # Zero may mean unlimited queue
        assert imodel.executor.config["queue_capacity"] == 0

    def test_capacity_refresh_time_boundary(self):
        # Very short refresh time
        imodel1 = iModel(
            provider="openai",
            model="gpt-4.1-mini",
            api_key="test-key",
            capacity_refresh_time=0.001,
        )
        assert imodel1.executor.config["capacity_refresh_time"] == 0.001

        # Very long refresh time
        imodel2 = iModel(
            provider="openai",
            model="gpt-4.1-mini",
            api_key="test-key",
            capacity_refresh_time=3600.0,
        )
        assert imodel2.executor.config["capacity_refresh_time"] == 3600.0

    def test_zero_concurrency_limit(self):
        imodel = iModel(
            provider="openai",
            model="gpt-4.1-mini",
            api_key="test-key",
            concurrency_limit=0,
        )
        # Zero gets converted to default (100)
        assert imodel.executor.concurrency_limit == 100

    def test_single_concurrency_limit(self):
        imodel = iModel(
            provider="openai",
            model="gpt-4.1-mini",
            api_key="test-key",
            concurrency_limit=1,
        )
        assert imodel.executor.concurrency_limit == 1

    @pytest.mark.asyncio
    async def test_rate_limit_token_counting(self, mock_response):
        imodel = iModel(
            provider="openai",
            model="gpt-4.1-mini",
            api_key="test-key",
            limit_requests=100,
            limit_tokens=10000,
        )

        # Create response with token usage
        response_with_tokens = {
            "choices": [{"message": {"content": "test"}}],
            "usage": {"total_tokens": 50},
        }

        with patch.object(imodel.endpoint, "call", return_value=response_with_tokens):
            result = await imodel.invoke(
                messages=[{"role": "user", "content": "test"}],
                include_token_usage_to_model=True,
            )

        assert result.status == EventStatus.COMPLETED

    @pytest.mark.asyncio
    async def test_burst_requests_rate_limiting(self, mock_response):
        """Fire exactly limit_requests so the burst all clears in one rate-limit window."""
        imodel = iModel(
            provider="openai",
            model="gpt-4.1-mini",
            api_key="test-key",
            limit_requests=5,
            capacity_refresh_time=0.2,
        )

        call_count = 0

        async def count_calls(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            await asyncio.sleep(0.005)
            return mock_response.json()

        with patch.object(imodel.endpoint, "call", side_effect=count_calls):
            # Fire exactly limit_requests so all clear in one window
            tasks = [
                asyncio.create_task(
                    imodel.invoke(messages=[{"role": "user", "content": f"Request {i}"}])
                )
                for i in range(5)
            ]

            results = await asyncio.gather(*tasks, return_exceptions=True)

        # All requests should complete within the single-window budget
        successful = [r for r in results if isinstance(r, APICalling)]
        assert len(successful) == 5
        assert call_count == 5

    @pytest.mark.asyncio
    async def test_over_budget_burst_completes_not_dropped(self, mock_response):
        """Regression: denied event was dequeued and left PENDING outside the queue — over-budget calls lost until 10s timeout.

        Fix re-enqueues deferred events; replenisher re-drives process() on each refresh so every over-budget call completes.
        """
        imodel = iModel(
            provider="openai",
            model="gpt-4.1-mini",
            api_key="test-key",
            limit_requests=3,
            capacity_refresh_time=0.1,
        )

        call_count = 0

        async def count_calls(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            await asyncio.sleep(0.005)
            return mock_response.json()

        with patch.object(imodel.endpoint, "call", side_effect=count_calls):
            # Fire well over the per-window budget (3) in one burst.
            tasks = [
                asyncio.create_task(
                    imodel.invoke(messages=[{"role": "user", "content": f"Request {i}"}])
                )
                for i in range(8)
            ]
            # Comfortably within invoke()'s 10s safety timeout, but spanning
            # several 0.1s refresh windows so deferred work is re-driven.
            results = await asyncio.wait_for(
                asyncio.gather(*tasks, return_exceptions=True), timeout=8.0
            )

        successful = [r for r in results if isinstance(r, APICalling)]
        completed = [r for r in successful if r.status == EventStatus.COMPLETED]
        # None dropped: all 8 over-budget calls eventually completed.
        assert len(completed) == 8
        assert call_count == 8


@pytest.mark.asyncio
async def test_unlimited_processor_does_not_deny_on_queue_occupancy():
    """An unlimited processor drains a queue larger than its capacity.

    ``queue_capacity`` bounds how many events one ``process()`` pass starts;
    it is not the queue's size. An unlimited processor must not refuse an
    event merely because more than that many events are waiting, or every
    event is re-enqueued and the first pass starts nothing.
    """
    from lionagi.protocols.generic.event import Event
    from lionagi.service.rate_limited_processor import RateLimitedAPIProcessor

    class _Call(Event):
        async def _invoke(self):
            return "ok"

    processor = RateLimitedAPIProcessor(
        queue_capacity=1,
        capacity_refresh_time=60,
    )
    events = [_Call() for _ in range(3)]
    for event in events:
        await processor.enqueue(event)

    await processor.process()
    assert events[0].status == EventStatus.COMPLETED, (
        "an unlimited processor denied every queued event"
    )

    for _ in range(len(events)):
        if processor.queue.empty():
            break
        await processor.process()

    assert processor.queue.empty()
    assert all(event.status == EventStatus.COMPLETED for event in events), (
        f"an unlimited processor left work pending: {[e.status for e in events]}"
    )


async def _close_waiters(model, tasks):
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    await model.close()


async def _invoke_through_first_pass(model, call, tasks):
    """Resume after admission runs or the call finishes, whichever comes first."""
    processor = model.executor.processor
    observed = asyncio.Event()
    process = processor.process

    async def observe():
        await process()
        observed.set()

    with patch.object(processor, "process", observe):
        task = asyncio.create_task(model.invoke(api_call=call))
        tasks.append(task)
        task.add_done_callback(lambda _: observed.set())
        await asyncio.wait_for(observed.wait(), timeout=3)
    return task


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True], ids=["live", "cancelled"])
async def test_deferred_calls_reach_the_endpoint_only_for_live_waiters(monkeypatch, cancel):
    model = iModel(provider="openai", model="gpt-4.1-mini", api_key="test-key", limit_requests=1)
    attempts = []
    tasks = []

    async def record(call):
        attempts.append(call.id)
        return {}

    monkeypatch.setattr(APICalling, "_core_invoke", record)
    try:
        first, other = [
            await model.create_event(messages=[{"role": "user", "content": text}])
            for text in ("first", "other")
        ]
        await model.executor.start()
        processor = model.executor.processor
        assert await processor.request_permission()  # Use this window's only permit.
        waiting = await _invoke_through_first_pass(model, first, tasks)
        assert not waiting.done() and processor.queue.qsize() == 1
        if cancel:
            waiting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiting
        retained = first.id in model.executor.pile
        queued = processor.queue.qsize()

        live = await _invoke_through_first_pass(model, other, tasks)
        assert not live.done() and not attempts
        # Advance up to two windows. Each can run exactly one call.
        for _ in range(2):
            if processor.queue.empty():
                break
            processor._available_requests = processor.limit_requests
            await processor.process()

        assert await asyncio.wait_for(live, timeout=3) is other
        assert other.status == EventStatus.COMPLETED
        if not cancel:
            assert await asyncio.wait_for(waiting, timeout=3) is first
        expected = ([other.id], False, 0) if cancel else ([first.id, other.id], True, 1)
        assert (attempts, retained, queued) == expected
        assert processor.queue.empty() and not model.executor.pile
        assert not model.executor.pending
    finally:
        await _close_waiters(model, tasks)


@pytest.mark.asyncio
async def test_call_larger_than_a_full_token_window_is_not_deferred(monkeypatch):
    model = iModel(
        provider="openai",
        model="gpt-4.1-mini",
        api_key="test-key",
        limit_tokens=10,
        limit_requests=1,
    )
    tasks = []

    async def unexpected(call):
        pytest.fail("an over-budget request reached the provider")

    monkeypatch.setattr(APICalling, "_core_invoke", unexpected)
    monkeypatch.setattr(APICalling, "required_tokens", property(lambda self: 11))
    try:
        call = await model.create_event(messages=[{"role": "user", "content": "hello"}])
        await model.executor.start()
        processor = model.executor.processor
        assert call.request["required_tokens"] > processor.limit_tokens
        task = await _invoke_through_first_pass(model, call, tasks)
        assert (processor._available_requests, processor._available_tokens) == (1, 10)
        assert processor.queue.empty(), "no refresh can grant this request"
        assert task.done() and not task.cancelled()
        from lionagi.service.rate_limited_processor import RequestExceedsTokenWindow

        assert isinstance(task.exception(), RequestExceedsTokenWindow)
        assert call.id not in model.executor.pile
    finally:
        await _close_waiters(model, tasks)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("limit", "estimate", "outcome"),
    [
        (10, 11, "refused"),
        (10, 10, "sent"),
        (10, None, "sent"),
        (None, 11, "sent"),
        (0, 11, "pending"),
        (-1, 11, "pending"),
    ],
)
async def test_full_window_boundary_and_public_error(monkeypatch, limit, estimate, outcome):
    model = iModel(
        provider="openai",
        model="gpt-4.1-mini",
        api_key="token-window-secret",
        limit_requests=1,
        limit_tokens=limit,
    )
    tasks = []
    attempts = []

    async def record(call):
        attempts.append(call.id)
        return {}

    monkeypatch.setattr(APICalling, "required_tokens", property(lambda self: estimate))
    monkeypatch.setattr(APICalling, "_core_invoke", record)
    try:
        call = await model.create_event(messages=[{"role": "user", "content": "private-message"}])
        await model.executor.start()
        processor = model.executor.processor
        task = await _invoke_through_first_pass(model, call, tasks)
        if outcome == "refused":
            from lionagi.service.rate_limited_processor import (
                AdmissionError,
                RequestExceedsTokenWindow,
            )

            assert issubclass(RequestExceedsTokenWindow, AdmissionError)
            assert issubclass(AdmissionError, RuntimeError)
            assert not issubclass(RequestExceedsTokenWindow, ValueError)
            assert task.done()
            with pytest.raises(RequestExceedsTokenWindow) as caught:
                await task
            message = str(caught.value)
            assert str(estimate) in message and str(limit) in message
            for private in ("token-window-secret", "private-message", str(call.id)):
                assert private not in message
            assert not attempts and model.calls_sent == 0
            assert call.status == EventStatus.PENDING and not call.completion_event.is_set()
            assert (processor._available_requests, processor._available_tokens) == (1, limit)
        elif outcome == "pending":
            assert not task.done() and not attempts
            assert call.status == EventStatus.PENDING and processor.queue.qsize() == 1
            assert (processor._available_requests, processor._available_tokens) == (1, limit)
            return
        else:
            assert await asyncio.wait_for(task, timeout=3) is call
            assert call.status == EventStatus.COMPLETED and attempts == [call.id]
            assert model.calls_sent == 1 and processor._available_requests == 0
            assert processor._available_tokens == (0 if limit and estimate else limit)
        assert processor.queue.empty() and not model.executor.pile and not model.executor.pending
    finally:
        await _close_waiters(model, tasks)


@pytest.mark.asyncio
async def test_input_and_credential_checks_precede_the_full_window_refusal(monkeypatch):
    from lionagi._errors import CredentialMissingError, InputTokenCapError

    model = iModel(
        provider="anthropic",
        model="claude-haiku-5-5",
        api_key="test-key",
        max_tokens=64,
        max_input_tokens=200,
        limit_tokens=1,
    )

    async def unexpected(call):
        pytest.fail("a refused request reached the provider")

    monkeypatch.setattr(APICalling, "_core_invoke", unexpected)
    try:
        with pytest.raises(InputTokenCapError):
            await model.invoke(messages=[{"role": "user", "content": "word " * 1000}])
        # The first input-cap refusal persists until the caller clears it (ADR-0130).
        model.input_cap_refusal = None
        call = await model.create_event(messages=[{"role": "user", "content": "hello"}])
        monkeypatch.setattr(APICalling, "required_tokens", property(lambda self: 2))
        with patch.object(
            type(call.endpoint), "_require_api_key", side_effect=CredentialMissingError("TEST_KEY")
        ):
            with pytest.raises(CredentialMissingError):
                await model.invoke(api_call=call)
        assert model.calls_sent == 0 and not model.executor.pile and not model.executor.pending
    finally:
        await model.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("front", [True, False], ids=["checking", "middle"])
async def test_cancellation_wins_while_refresh_is_waiting_for_the_limiter(monkeypatch, front):
    model = iModel(
        provider="openai",
        model="gpt-4.1-mini",
        api_key="test-key",
        limit_requests=1,
        limit_tokens=8,
    )
    tasks = []
    attempts = []
    checking = asyncio.Event()
    release = asyncio.Event()
    refresh = None

    async def record(call):
        attempts.append(call.id)
        return {}

    monkeypatch.setattr(APICalling, "_core_invoke", record)
    monkeypatch.setattr(APICalling, "required_tokens", property(lambda self: 4))
    try:
        first, withdrawn, last = [
            await model.create_event(messages=[{"role": "user", "content": text}])
            for text in ("first", "withdrawn", "last")
        ]
        await model.executor.start()
        processor = model.executor.processor
        processor._available_tokens = 0
        waiters = (withdrawn, first, last) if front else (first, withdrawn, last)
        for call in waiters:
            await _invoke_through_first_pass(model, call, tasks)
        a, b, c = (tasks[1], tasks[0], tasks[2]) if front else tasks
        assert processor.queue.qsize() == 3 and not attempts
        assert processor._available_requests == 1
        model.provider_metadata["served_model"] = "stale"
        withdrawn.metadata["served_model"] = "stale"
        signal = withdrawn.completion_event
        lock = processor._lock

        class Checkpoint:
            async def __aenter__(self):
                if asyncio.current_task() is refresh:
                    checking.set()
                    await release.wait()
                return await lock.__aenter__()

            async def __aexit__(self, *exc):
                return await lock.__aexit__(*exc)

        monkeypatch.setattr(processor, "_lock", Checkpoint())
        processor._available_tokens = processor.limit_tokens
        refresh = asyncio.create_task(processor.process())
        tasks.append(refresh)
        await asyncio.wait_for(checking.wait(), timeout=3)
        b.cancel("withdraw")
        with pytest.raises(asyncio.CancelledError) as cancellation:
            await asyncio.wait_for(b, timeout=3)
        assert cancellation.value.args == ("withdraw",)
        assert withdrawn.status == EventStatus.CANCELLED and signal.is_set()
        assert (
            withdrawn.id not in model.executor.pile and withdrawn.id not in model.executor.pending
        )
        assert "served_model" not in withdrawn.metadata
        assert "served_model" not in model.provider_metadata
        assert processor.queue.qsize() == 2 and not attempts
        assert (processor._available_requests, processor._available_tokens) == (1, 8)
        release.set()
        await asyncio.wait_for(refresh, timeout=3)
        assert await asyncio.wait_for(a, timeout=3) is first
        assert attempts == [first.id] and processor.queue.qsize() == 1
        assert (processor._available_requests, processor._available_tokens) == (0, 4)
        processor._available_requests = 1
        await processor.process()
        assert await asyncio.wait_for(c, timeout=3) is last
        assert attempts == [first.id, last.id]
        assert (processor._available_requests, processor._available_tokens) == (0, 0)
        assert processor.queue.empty() and not model.executor.pile and not model.executor.pending
    finally:
        release.set()
        await _close_waiters(model, tasks)


@pytest.mark.asyncio
@pytest.mark.parametrize("complete", [False, True], ids=["in-flight", "completed"])
async def test_refresh_winning_admission_keeps_the_single_charge_and_dispatch(
    monkeypatch, complete
):
    model = iModel(
        provider="openai",
        model="gpt-4.1-mini",
        api_key="test-key",
        limit_requests=1,
        limit_tokens=5,
    )
    tasks = []
    attempts = []
    deferred = asyncio.Event()
    started = asyncio.Event()
    release = asyncio.Event()
    returned = asyncio.Event()

    async def record(call):
        attempts.append(call.id)
        started.set()
        await release.wait()
        return {"model": "already-served"}

    monkeypatch.setattr(APICalling, "_core_invoke", record)
    monkeypatch.setattr(APICalling, "required_tokens", property(lambda self: 5))
    try:
        call = await model.create_event(messages=[{"role": "user", "content": "hello"}])
        await model.executor.start()
        processor = model.executor.processor
        processor._available_requests = 0
        process = processor.process

        async def park_caller():
            await process()
            deferred.set()
            await returned.wait()

        with patch.object(processor, "process", park_caller):
            caller = asyncio.create_task(model.invoke(api_call=call))
            tasks.append(caller)
            await asyncio.wait_for(deferred.wait(), timeout=3)
        assert processor.queue.qsize() == 1 and not attempts
        processor._available_requests = 1
        refresh = asyncio.create_task(process())
        tasks.append(refresh)
        await asyncio.wait_for(started.wait(), timeout=3)
        if complete:
            release.set()
            await asyncio.wait_for(refresh, timeout=3)
            assert call.status == EventStatus.COMPLETED
        caller.cancel("admitted")
        with pytest.raises(asyncio.CancelledError) as cancellation:
            await asyncio.wait_for(caller, timeout=3)
        assert cancellation.value.args == ("admitted",)
        assert processor.queue.empty()
        assert (processor._available_requests, processor._available_tokens) == (0, 0)
        release.set()
        await asyncio.wait_for(refresh, timeout=3)
        assert call.status == EventStatus.COMPLETED and call.completion_event.is_set()
        assert call.response == {"model": "already-served"}
        processor._available_requests, processor._available_tokens = 1, 5
        await process()
        assert attempts == [call.id]
        assert (processor._available_requests, processor._available_tokens) == (1, 5)
        assert processor.queue.empty() and not model.executor.pending
    finally:
        returned.set()
        release.set()
        await _close_waiters(model, tasks)


@pytest.mark.asyncio
async def test_rate_limited_queue_uses_the_expected_asyncio_storage_hooks():
    """Fail explicitly if asyncio stops delegating storage to these private hooks."""
    from lionagi.service.rate_limited_processor import RateLimitedAPIProcessor

    processor = RateLimitedAPIProcessor(queue_capacity=1, capacity_refresh_time=60)
    calls = []

    class Probe(type(processor.queue)):
        def _init(self, maxsize):
            calls.append(("init", maxsize))
            super()._init(maxsize)

        def _put(self, item):
            calls.append(("put", item))
            super()._put(item)

        def _get(self):
            item = super()._get()
            calls.append(("get", item))
            return item

    queue = Probe()
    assert isinstance(queue, asyncio.Queue)
    first, second = object(), object()
    await queue.put(first)
    queue.put_nowait(second)
    assert queue.qsize() == 2 and not queue.full()
    assert await queue.get() is first
    assert queue.get_nowait() is second
    assert calls == [("init", 0), ("put", first), ("put", second), ("get", first), ("get", second)]
    queue.task_done()
    queue.task_done()
    await asyncio.wait_for(queue.join(), timeout=3)


@pytest.mark.asyncio
@pytest.mark.parametrize("depth", [1, 1024])
async def test_withdraw_does_not_rotate_or_retain_waiting_calls(monkeypatch, depth):
    import weakref

    from lionagi.service.rate_limited_processor import RateLimitedAPIProcessor

    class Waiting:
        status = EventStatus.PENDING

    processor = RateLimitedAPIProcessor(queue_capacity=1, capacity_refresh_time=60)
    queue = processor.queue
    live = [Waiting() for _ in range(depth)]
    cancelled = Waiting()
    ref = weakref.ref(cancelled)
    middle = depth // 2
    for item in live[:middle]:
        await processor.enqueue(item)
    await processor.enqueue(cancelled)
    for item in live[middle:]:
        assert processor.try_enqueue(item)

    def rotated(*args):
        pytest.fail("withdrawal dequeued or re-enqueued an event")

    with monkeypatch.context() as scoped:
        scoped.setattr(queue, "_put", rotated)
        scoped.setattr(queue, "_get", rotated)
        assert await processor._withdraw(cancelled)
        assert not await processor._withdraw(cancelled)
    assert cancelled.status == EventStatus.CANCELLED and queue.qsize() == depth
    del cancelled
    assert ref() is None
    for item in live:
        assert queue.get_nowait() is item
        queue.task_done()
    assert queue.empty()
    await asyncio.wait_for(queue.join(), timeout=3)


@pytest.mark.asyncio
async def test_withdraw_removes_only_queued_occurrences_of_the_same_object():
    from types import SimpleNamespace

    from lionagi.service.rate_limited_processor import RateLimitedAPIProcessor

    processor = RateLimitedAPIProcessor(queue_capacity=2, capacity_refresh_time=60)
    queue = processor.queue
    target = SimpleNamespace(id="same", status=EventStatus.PENDING)
    other = SimpleNamespace(id="same", status=EventStatus.PENDING)
    assert target == other and target is not other
    for item in (target, other, target, target):
        await processor.enqueue(item)
    assert await processor.dequeue() is target
    queue.task_done()
    # Requeue a deferred occurrence after the oldest ticket has left the queue.
    await processor.enqueue(target)
    assert await processor._withdraw(target)
    assert target.status == EventStatus.CANCELLED
    assert queue.qsize() == 1 and await processor.dequeue() is other
    assert not await processor._withdraw(other) and other.status == EventStatus.PENDING
    assert queue.empty()
    queue.task_done()
    await asyncio.wait_for(queue.join(), timeout=3)
