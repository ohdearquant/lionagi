# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Writes abandoned before gather. Cancellation inside gather before a writer
first executes remains an open case outside these tests.
"""

import asyncio
import inspect

import pytest

import lionagi.session.observer as module
from lionagi.hooks import HookPoint, HookSignal
from lionagi.ln.types import Filter
from lionagi.session.observer import SessionObserver

pytestmark = pytest.mark.asyncio


class _Store:
    def __init__(self):
        self.attempts = self.writes = 0
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()

    async def insert_session_signal(self, *, session_id, kind, op_id, ts, payload):
        self.attempts += 1
        self.entered.set()
        await self.release.wait()
        self.writes += 1


@pytest.fixture
def returned(monkeypatch):
    """Observe the original result where dispatch classifies it. Never wrap a handler."""
    seen = []

    class Capture:
        def __getattr__(self, name):
            return getattr(inspect, name)

        def isawaitable(self, value):
            if inspect.iscoroutine(value):
                seen.append(value)
            return inspect.isawaitable(value)

    monkeypatch.setattr(module, "inspect", Capture())
    try:
        yield seen
    finally:
        for value in seen:
            if inspect.getcoroutinestate(value) == inspect.CORO_CREATED:
                value.close()


def _fact():
    return HookSignal(point=HookPoint.API_POST_CALL, kwargs={"flag": True})


def _counts(state):
    return state.in_flight, state.dropped, state.unconfirmed


@pytest.mark.parametrize("stage", ["inline", "filter", "cancel", "unbind", "replace", "before"])
async def test_dispatch_settles_the_creating_binding_on_inline_exit(stage, returned):
    observer = SessionObserver()
    old, new = _Store(), _Store()
    error = asyncio.CancelledError() if stage == "cancel" else LookupError(stage)
    owners = []

    def replace(*_):
        observer.bind_db_persistence("new", db=new)

    if stage == "before":
        observer.observe(HookSignal, handler=replace)
    observer.bind_db_persistence("old", db=old)
    original = observer._persist

    def fail(*_):
        owners.append(_counts(original))
        if stage == "replace":
            replace()
        if stage == "unbind":
            observer.unbind_db_persistence()
        raise error

    class BrokenFilter(Filter):
        def matches(self, payload):
            fail()

    key = BrokenFilter() if stage == "filter" else HookSignal
    observer.observe(key, handler=fail)
    with pytest.raises(type(error)) as caught:
        await observer.emit(_fact())

    assert caught.value is error
    assert owners == [(1, 0, 1)]
    assert len(returned) == 1
    writer = returned[0]
    closed = inspect.getcoroutinestate(writer)
    assert old.attempts == new.attempts == 0
    assert len(observer.flow.items) == 1
    after = _counts(original)
    replaced = stage in {"replace", "before"}
    assert observer.persist_dropped == int(not replaced)
    if replaced:
        assert observer._persist is not original
        assert _counts(observer._persist) == (0, 0, 0)

    observer.unobserve(fail)
    observer.unobserve(replace)
    result = await observer.emit(_fact())
    assert result == ([] if stage == "unbind" else [None])
    assert old.writes == int(not replaced and stage != "unbind")
    assert new.writes == int(replaced)
    observer.unbind_db_persistence()
    assert observer.persist_dropped == int(not replaced)
    assert (closed, after, _counts(original)) == (inspect.CORO_CLOSED, (0, 1, 1), (0, 1, 1))


async def test_abandoning_one_reservation_does_not_settle_a_running_write(returned):
    observer, store = SessionObserver(), _Store()
    observer.bind_db_persistence("old", db=store)
    store.release.clear()
    active = asyncio.create_task(observer.emit(_fact()))
    error = LookupError("second")

    def fail(*_):
        assert _counts(observer._persist) == (2, 0, 2)
        raise error

    try:
        await asyncio.wait_for(store.entered.wait(), timeout=5)
        observer.observe(HookSignal, handler=fail)
        with pytest.raises(LookupError) as caught:
            await observer.emit(_fact())
        assert caught.value is error
        assert store.attempts == 1 and not active.done()
        assert observer.persist_dropped == 2
        running, abandoned = returned
        assert inspect.getcoroutinestate(running) == inspect.CORO_SUSPENDED
        middle = _counts(observer._persist), inspect.getcoroutinestate(abandoned)
    finally:
        store.release.set()
        await asyncio.wait_for(active, timeout=5)
    assert active.result() == [None]
    assert store.attempts == store.writes == 1
    assert observer.persist_dropped == 1
    assert (middle, _counts(observer._persist)) == (((1, 1, 2), inspect.CORO_CLOSED), (0, 1, 1))


async def test_dispatch_does_not_take_ownership_of_an_unrelated_awaitable(returned):
    observer, store = SessionObserver(), _Store()
    observer.bind_db_persistence("old", db=store)
    error = LookupError("later")

    async def unused(*_):
        raise AssertionError("dispatch started a subscriber")

    def fail(*_):
        raise error

    observer.observe(HookSignal, handler=unused)
    observer.observe(HookSignal, handler=fail)
    with pytest.raises(LookupError) as caught:
        await observer.emit(_fact())
    assert caught.value is error
    writer, other = returned
    assert inspect.getcoroutinestate(other) == inspect.CORO_CREATED
    assert store.attempts == 0
    assert observer.persist_dropped == 1
    assert (inspect.getcoroutinestate(writer), _counts(observer._persist)) == (
        inspect.CORO_CLOSED,
        (0, 1, 1),
    )
