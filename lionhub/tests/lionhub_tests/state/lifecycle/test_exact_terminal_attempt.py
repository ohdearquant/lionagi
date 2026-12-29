# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Offline exact-event kernel and shared replay admission contracts."""

from __future__ import annotations

import asyncio
import os
import threading
import time
import uuid

import pytest
import pytest_asyncio

from lionhub.state.db import StateDB
from lionhub.state.lifecycle import reconciler as reconciliation
from lionhub.state.lifecycle.deliveries import is_acknowledged, register_consumer, retire_consumer
from lionhub.state.lifecycle.reconciler import DeliveryOutcome, PreparedDelivery, TerminalReconciler
from tests._offline_effects import forbid_external_effects


def _forbid(*_args, **_kwargs):
    raise AssertionError("offline test forbids processes, signals and network")


@pytest.fixture(autouse=True)
def no_external_effects(monkeypatch):
    forbid_external_effects(monkeypatch, _forbid)


async def _seed(db):
    sid, progression = str(uuid.uuid4()), str(uuid.uuid4())
    await db.create_progression(progression)
    await db.create_session({"id": sid, "progression_id": progression, "status": "running"})
    assert await db.update_status(
        "session",
        sid,
        new_status="failed",
        reason_code="session.stale.no_heartbeat",
        source="system",
        actor="test",
    )
    row = await db.fetch_one(
        "SELECT id FROM status_transitions WHERE entity_type = ? AND entity_id = ? AND status = ?",
        ("session", sid, "failed"),
    )
    return row["id"]


@pytest.mark.asyncio
async def test_exact_attempt_never_registers_or_drains_another_event(tmp_path):
    calls = []

    async def prepare(row, _db):
        async def deliver():
            calls.append(row["transition_id"])
            return DeliveryOutcome.SUCCESS

        return PreparedDelivery(deliver)

    async with StateDB(tmp_path / "state.db") as db:
        target, other = await _seed(db), await _seed(db)
        reconciler = TerminalReconciler("exact", prepare)
        assert (await reconciler.attempt_exact(db, target)).status == "not_owed"
        assert not await db.fetch_all("SELECT * FROM terminal_consumers")
        assert not calls
        await register_consumer(db, "exact", start="all")
        result = await reconciler.attempt_exact(db, target)
        assert result.status == "acknowledged" and result.attempted
        assert calls == [target]
        assert await is_acknowledged(db, target, "exact")
        assert not await is_acknowledged(db, other, "exact")
        assert (await reconciler.attempt_exact(db, target)).status == "not_owed"
        assert await retire_consumer(db, "exact")
        assert (await reconciler.attempt_exact(db, other)).status == "not_owed"
        assert calls == [target]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("leader", "contender"),
    [("attempt_exact", "attempt_replay"), ("attempt_replay", "attempt_exact")],
)
async def test_exact_and_replay_share_admission_before_async_effect(tmp_path, leader, contender):
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def prepare(row, _db):
        async def deliver():
            calls.append(row["transition_id"])
            entered.set()
            await release.wait()
            return DeliveryOutcome.SUCCESS

        return PreparedDelivery(deliver)

    async with StateDB(tmp_path / "state.db") as db:
        event_id, other = await _seed(db), await _seed(db)
        await register_consumer(db, "shared", start="all")
        first = getattr(TerminalReconciler("shared", prepare, batch_size=1), leader)
        second = getattr(TerminalReconciler("shared", prepare, batch_size=2), contender)
        task = asyncio.create_task(first(db, event_id))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            result = await second(db, event_id)
            assert result == reconciliation.AttemptResult("busy")
            assert await second(db, other) == reconciliation.AttemptResult("busy")
            assert calls == [event_id]
            release.set()
            assert (await task).status == "acknowledged"
            assert await is_acknowledged(db, event_id, "shared")
            assert (await second(db, event_id)).status == "not_owed"
            assert (await second(db, other)).status == "acknowledged"
            assert calls == [event_id, other]
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_cancel_during_ack_keeps_admission_until_transaction_finishes(tmp_path, monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []
    original_ack = reconciliation.ack_delivery

    async def slow_ack(db, transition_id, consumer):
        entered.set()
        await release.wait()
        await original_ack(db, transition_id, consumer)

    async def prepare(row, _db):
        async def deliver():
            calls.append(row["transition_id"])
            return DeliveryOutcome.SUCCESS

        return PreparedDelivery(deliver)

    monkeypatch.setattr(reconciliation, "ack_delivery", slow_ack)
    async with StateDB(tmp_path / "state.db") as db:
        event_id = await _seed(db)
        await register_consumer(db, "ack-owner", start="all")
        first = TerminalReconciler("ack-owner", prepare, batch_size=1)
        second = TerminalReconciler("ack-owner", prepare, batch_size=1)
        task = asyncio.create_task(first.attempt_exact(db, event_id))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert (await second.attempt_exact(db, event_id)).status == "busy"
            assert not await is_acknowledged(db, event_id, "ack-owner")
            release.set()

            async def wait_for_ack_and_admission():
                while not await is_acknowledged(db, event_id, "ack-owner"):
                    await asyncio.sleep(0)
                while (await second.attempt_exact(db, event_id)).status == "busy":
                    await asyncio.sleep(0)

            await asyncio.wait_for(wait_for_ack_and_admission(), 2)
            assert calls == [event_id]
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("committed", [True, False])
async def test_ack_response_error_is_resolved_from_ledger(tmp_path, monkeypatch, committed):
    original_ack = reconciliation.ack_delivery

    async def ambiguous_ack(db, transition_id, consumer):
        if committed:
            await original_ack(db, transition_id, consumer)
        raise RuntimeError("ambiguous response")

    async def prepare(_row, _db):
        return DeliveryOutcome.SUCCESS

    monkeypatch.setattr(reconciliation, "ack_delivery", ambiguous_ack)
    async with StateDB(tmp_path / "state.db") as db:
        event_id = await _seed(db)
        await register_consumer(db, "ambiguous", start="all")
        result = await TerminalReconciler("ambiguous", prepare).attempt_exact(db, event_id)
        assert result == reconciliation.AttemptResult(
            "acknowledged" if committed else "failed", DeliveryOutcome.SUCCESS, True
        )
        assert await is_acknowledged(db, event_id, "ambiguous") is committed


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", [DeliveryOutcome.NO_SESSION, DeliveryOutcome.AMBIGUOUS_PROJECT])
async def test_context_diagnostic_does_not_ack_exact_attempt(tmp_path, outcome):
    async def prepare(_row, _db):
        return outcome

    async with StateDB(tmp_path / "state.db") as db:
        event_id = await _seed(db)
        await register_consumer(db, "context", start="all")
        result = await TerminalReconciler("context", prepare).attempt_exact(db, event_id)
        assert result.status == "failed" and result.outcome is outcome
        assert not await is_acknowledged(db, event_id, "context")


@pytest.mark.asyncio
async def test_timed_out_sync_effect_stays_reserved_and_late_success_acks(tmp_path):
    started, release = threading.Event(), threading.Event()
    calls = []

    def deliver():
        calls.append("effect")
        started.set()
        return DeliveryOutcome.SUCCESS if release.wait(3) else DeliveryOutcome.FAILURE

    async def prepare(_row, _db):
        return PreparedDelivery(deliver)

    async with StateDB(tmp_path / "state.db") as db:
        event_id = await _seed(db)
        await register_consumer(db, "late", start="all")
        key = (reconciliation._store_identity(db), "late", event_id)
        # Allow database setup to finish before timing out the blocked effect.
        first = TerminalReconciler("late", prepare, batch_size=1, timeout=1.0)
        second = TerminalReconciler("late", prepare, batch_size=1, timeout=0.05)
        try:
            result = await _first_attempt(first, "attempt_exact", db, event_id, key, started)
            assert started.is_set() and result.status == "failed"
            assert (await second.attempt_exact(db, event_id)).status == "busy"
            assert calls == ["effect"]
            release.set()

            async def wait_for_late_ack():
                while not await is_acknowledged(db, event_id, "late"):
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(wait_for_late_ack(), 2)
            assert calls == ["effect"]
        finally:
            release.set()


@pytest.mark.asyncio
async def test_failed_effect_remains_owed(tmp_path):
    async def prepare(_row, _db):
        async def deliver():
            return DeliveryOutcome.FAILURE

        return PreparedDelivery(deliver)

    async with StateDB(tmp_path / "state.db") as db:
        event_id = await _seed(db)
        await register_consumer(db, "failure", start="all")
        result = await TerminalReconciler("failure", prepare).attempt_exact(db, event_id)
        assert result.status == "failed" and result.attempted
        assert not await is_acknowledged(db, event_id, "failure")


@pytest.mark.asyncio
@pytest.mark.parametrize("adapter", ["attempt_exact", "attempt_replay"])
@pytest.mark.parametrize("delivery_kind", ["async", "sync-returning-awaitable"])
@pytest.mark.parametrize(
    ("late_outcome", "acknowledged"),
    [
        (DeliveryOutcome.SUCCESS, True),
        (DeliveryOutcome.NOT_APPLICABLE, True),
        (DeliveryOutcome.FAILURE, False),
        (DeliveryOutcome.NO_SESSION, False),
        (DeliveryOutcome.AMBIGUOUS_PROJECT, False),
    ],
)
async def test_cancel_resistant_async_effect_keeps_event_admission_until_finished(
    tmp_path, adapter, delivery_kind, late_outcome, acknowledged
):
    entered, release, second_started = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls = []

    async def prepare(_row, _db):
        async def deliver():
            calls.append("effect")
            if len(calls) > 1:
                second_started.set()
            entered.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                await release.wait()
            return late_outcome

        if delivery_kind == "async":
            return PreparedDelivery(deliver)
        return PreparedDelivery(lambda: deliver())

    async with StateDB(tmp_path / "state.db") as db:
        event_id = await _seed(db)
        await register_consumer(db, "async-late", start="all")
        key = (reconciliation._store_identity(db), "async-late", event_id)
        first = TerminalReconciler("async-late", prepare, batch_size=1, timeout=1.0)
        second = TerminalReconciler("async-late", prepare, batch_size=1, timeout=1.0)
        try:
            result = await _first_attempt(first, adapter, db, event_id, key, entered)
            assert result.status == "failed" and result.attempted is True
            await entered.wait()
            assert (await second.attempt_exact(db, event_id)).status == "busy"
            assert calls == ["effect"]
            release.set()

            await _wait_for_attempt_release(key)
            assert await is_acknowledged(db, event_id, "async-late") is acknowledged
            next_result = await getattr(second, adapter)(db, event_id)
            assert next_result.status == ("not_owed" if acknowledged else "failed")
            if not acknowledged:
                await asyncio.wait_for(second_started.wait(), 2)
            assert len(calls) == (1 if acknowledged else 2)
        finally:
            release.set()


@pytest.mark.asyncio
async def test_unreadable_ledger_after_ambiguous_ack_reports_uncertain(tmp_path, monkeypatch):
    original_ack = reconciliation.ack_delivery

    async def committed_then_error(db, transition_id, consumer):
        await original_ack(db, transition_id, consumer)
        raise RuntimeError("response lost")

    async def unavailable(*_args):
        raise OSError("ledger unavailable")

    async def prepare(_row, _db):
        return DeliveryOutcome.SUCCESS

    monkeypatch.setattr(reconciliation, "ack_delivery", committed_then_error)
    monkeypatch.setattr(reconciliation, "is_acknowledged", unavailable)
    async with StateDB(tmp_path / "state.db") as db:
        event_id = await _seed(db)
        await register_consumer(db, "unknown-ack", start="all")
        result = await TerminalReconciler("unknown-ack", prepare).attempt_exact(db, event_id)
        assert result.status == "uncertain" and result.attempted
        assert await is_acknowledged(db, event_id, "unknown-ack")


@pytest.mark.asyncio
@pytest.mark.parametrize("adapter", ["attempt_exact", "attempt_replay"])
@pytest.mark.parametrize(
    ("late_outcome", "acknowledged"),
    [
        (DeliveryOutcome.NO_SESSION, False),
        (DeliveryOutcome.AMBIGUOUS_PROJECT, False),
        (DeliveryOutcome.SUCCESS, True),
    ],
)
async def test_late_sync_outcome_obeys_exact_policy(tmp_path, adapter, late_outcome, acknowledged):
    started, release = threading.Event(), threading.Event()

    def deliver():
        started.set()
        release.wait()
        return late_outcome

    async def prepare(_row, _db):
        return PreparedDelivery(deliver)

    async with StateDB(tmp_path / "state.db") as db:
        event_id = await _seed(db)
        await register_consumer(db, "late-policy", start="all")
        key = (reconciliation._store_identity(db), "late-policy", event_id)
        reconciler = TerminalReconciler("late-policy", prepare, batch_size=1, timeout=1.0)
        try:
            result = await _first_attempt(reconciler, adapter, db, event_id, key, started)
            assert result.status == "failed" and result.attempted is True
            # The delivery thread was launched before the budget ended; wait
            # for it to reach the effect instead of assuming it already has.
            while not started.is_set():
                await asyncio.sleep(0.005)
            with reconciliation._workers_lock:
                assert key in reconciliation._workers
            release.set()

            async def wait_for_worker_release():
                while True:
                    with reconciliation._workers_lock:
                        active = key in reconciliation._workers
                    if not active:
                        return
                    await asyncio.sleep(0.01)

            await wait_for_worker_release()
            assert await is_acknowledged(db, event_id, "late-policy") is acknowledged
        finally:
            release.set()


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["timeout", "direct-cancel"])
@pytest.mark.parametrize("ack_succeeds", [False, True])
async def test_late_async_success_retains_admission_until_ack_settles(
    tmp_path, monkeypatch, caplog, origin, ack_succeeds
):
    effect_entered, release_effect = asyncio.Event(), asyncio.Event()
    ack_entered, release_ack = asyncio.Event(), asyncio.Event()
    calls = []
    original_ack = reconciliation.ack_delivery
    secret = "private-late-ack-failure"

    async def blocked_ack(db, transition_id, consumer):
        ack_entered.set()
        await release_ack.wait()
        if not ack_succeeds:
            raise OSError(secret)
        await original_ack(db, transition_id, consumer)

    async def prepare(_row, _db):
        async def deliver():
            calls.append("effect")
            effect_entered.set()
            try:
                await release_effect.wait()
            except asyncio.CancelledError:
                await release_effect.wait()
            return DeliveryOutcome.SUCCESS

        return PreparedDelivery(deliver)

    monkeypatch.setattr(reconciliation, "ack_delivery", blocked_ack)
    async with StateDB(tmp_path / "state.db") as db:
        event_id = await _seed(db)
        await register_consumer(db, "async-late-ack", start="all")
        key = (reconciliation._store_identity(db), "async-late-ack", event_id)
        first = TerminalReconciler("async-late-ack", prepare, batch_size=1, timeout=1.0)
        second = TerminalReconciler("async-late-ack", prepare, batch_size=1, timeout=1.0)
        task = asyncio.create_task(
            _first_attempt(first, "attempt_exact", db, event_id, key, effect_entered)
        )
        try:
            # A first attempt that expired before the effect began is repeated with a wider
            # budget, so the effect can begin later than one budget after the attempt starts.
            await asyncio.wait_for(effect_entered.wait(), 10)
            if origin == "direct-cancel":
                task.cancel("caller cancellation")
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 3)
            else:
                assert (await asyncio.wait_for(task, 10)).status == "failed"
            assert (await second.attempt_exact(db, event_id)).status == "busy"
            assert calls == ["effect"]
            release_effect.set()
            with caplog.at_level("INFO", logger=reconciliation.logger.name):
                await asyncio.wait_for(ack_entered.wait(), 1)
                assert (await second.attempt_exact(db, event_id)).status == "busy"
                assert not await is_acknowledged(db, event_id, "async-late-ack")
                release_ack.set()

                async def wait_for_admission_release():
                    while True:
                        with reconciliation._workers_lock:
                            active = key in reconciliation._attempts
                        if not active:
                            return
                        await asyncio.sleep(0)

                await asyncio.wait_for(wait_for_admission_release(), 2)
            assert await is_acknowledged(db, event_id, "async-late-ack") is ack_succeeds
            assert secret not in caplog.text
            if not ack_succeeds:
                assert f"Detached ACK failed for {event_id}: OSError" in caplog.text
            result = await second.attempt_exact(db, event_id)
            assert result.status == ("not_owed" if ack_succeeds else "failed")
            assert len(calls) == (1 if ack_succeeds else 2)
        finally:
            release_effect.set()
            release_ack.set()
            await asyncio.gather(task, return_exceptions=True)


async def _wait_for_attempt_release(key):
    """Wait until the event's admission is released; only the per-test timeout bounds it."""
    while True:
        with reconciliation._workers_lock:
            if key not in reconciliation._attempts and key not in reconciliation._workers:
                return
        await asyncio.sleep(0.01)


async def _first_attempt(runner, adapter, db, event_id, key, started, tries=3):
    """Run the first attempt, repeating it only while the delivery hook never began.

    One time budget covers the state reads before the hook as well as the hook, so a
    loaded runner can spend all of it before the hook starts; the attempt is then
    correctly reported as not attempted. Repeating it is valid only for that case:
    ``started`` is unset and the attempt ran for nearly its whole budget, so the budget
    expired rather than the attempt failing at once. The slot is released before the
    repeat, and the repeat runs with twice the previous budget, because the same budget
    would be spent the same way on a runner that is still slow. The runner's own budget
    is restored before returning. An attempt whose hook ran but is reported as not
    attempted, one that fails before the hook without spending its budget, and one that
    never begins within ``tries`` attempts are returned unchanged, so the caller's
    assertion still fails.

    On a private in-memory store each read before the hook runs to its end even when the
    budget expires inside it, and a repeat first waits for those reads, for at most the
    budget just spent. An interrupted read makes SQLAlchemy discard the store's only
    connection, and the database goes with it, so the repeat would find no schema.
    """
    loop = asyncio.get_running_loop()
    bound = runner.timeout
    begun = loop.time()
    reads: list[asyncio.Task] = []
    replaced = {}
    if str(key[0]).startswith("sqlite-memory:private:"):
        for name in _PRE_HOOK_READS:
            replaced[name] = getattr(reconciliation, name)
            setattr(reconciliation, name, _run_to_end(replaced[name], reads))
    try:
        result = await getattr(runner, adapter)(db, event_id)
        for _ in range(tries - 1):
            expired = loop.time() - begun >= 0.9 * runner.timeout
            if started.is_set() or result.status != "failed" or result.attempted or not expired:
                break
            unfinished = [read for read in reads if not read.done()]
            if unfinished:
                await asyncio.wait(unfinished, timeout=runner.timeout)
            await _wait_for_attempt_release(key)
            runner.timeout *= 2
            begun = loop.time()
            result = await getattr(runner, adapter)(db, event_id)
    finally:
        for name, read in replaced.items():
            setattr(reconciliation, name, read)
        runner.timeout = bound
    return result


#: The reads an attempt makes before its delivery hook begins.
_PRE_HOOK_READS = ("get_owed_transition", "_consumer_is_active")


def _run_to_end(read, reads):
    """*read* as a task of its own that a cancelled caller leaves running, kept in *reads*."""

    async def run(*args, **kwargs):
        task = asyncio.ensure_future(read(*args, **kwargs))
        reads.append(task)
        return await asyncio.shield(task)

    return run


@pytest.mark.asyncio
async def test_a_budget_expiring_inside_a_read_keeps_the_private_memory_store(monkeypatch):
    real_read = reconciliation.get_owed_transition
    held = []

    async def read_held_past_the_budget(db, consumer, transition_id):
        # The first read stays inside the driver for longer than the attempt's budget.
        if not held:
            held.append(True)
            async with db._read() as conn:
                raw = await conn.get_raw_connection()
                await raw.driver_connection.create_function("hold", 0, lambda: time.sleep(0.4))
                await conn.exec_driver_sql("SELECT hold()")
        return await real_read(db, consumer, transition_id)

    monkeypatch.setattr(reconciliation, "get_owed_transition", read_held_past_the_budget)
    started = threading.Event()

    def deliver():
        started.set()
        return DeliveryOutcome.SUCCESS

    async def prepare(_row, _db):
        return PreparedDelivery(deliver)

    db = StateDB(":memory:")
    await db.open()
    try:
        event_id = await _seed(db)
        await register_consumer(db, "held-read", start="all")
        key = (reconciliation._store_identity(db), "held-read", event_id)
        runner = TerminalReconciler("held-read", prepare, batch_size=1, timeout=0.25)
        result = await _first_attempt(runner, "attempt_exact", db, event_id, key, started)
        assert held == [True] and started.is_set()
        assert result.status == "acknowledged" and result.attempted
        assert await is_acknowledged(db, event_id, "held-read")
    finally:
        await db.close()


def _late_async_prepare(release, calls, started: asyncio.Event | threading.Event):
    async def prepare(_row, _db):
        async def deliver():
            calls.append("effect")
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                await release.wait()
            return DeliveryOutcome.SUCCESS

        return PreparedDelivery(deliver)

    return prepare


@pytest.mark.asyncio
async def test_late_async_success_acks_after_file_handle_closed(tmp_path):
    path = tmp_path / "late.db"
    release, calls, started = asyncio.Event(), [], threading.Event()
    first = StateDB(path)
    await first.open()
    try:
        event_id = await _seed(first)
        await register_consumer(first, "late-file", start="all")
        key = (reconciliation._store_identity(first), "late-file", event_id)
        runner = TerminalReconciler(
            "late-file", _late_async_prepare(release, calls, started), timeout=1.0
        )
        result = await _first_attempt(runner, "attempt_exact", first, event_id, key, started)
        assert result.status == "failed"
        assert calls == ["effect"]
        await first.close()
        release.set()
        await _wait_for_attempt_release(key)
        async with StateDB(path) as observer:
            assert await is_acknowledged(observer, event_id, "late-file")
            assert calls == ["effect"]
    finally:
        release.set()
        await first.close()


@pytest.mark.asyncio
async def test_late_async_ack_rejects_file_replaced_between_check_and_connect(
    tmp_path, monkeypatch, caplog
):
    import lionhub.state.engine as engine_module

    path, replacement, original = (
        tmp_path / name for name in ("state.db", "replacement.db", "old.db")
    )
    release, calls, started = asyncio.Event(), [], threading.Event()
    first = StateDB(path)
    await first.open()
    try:
        event_id = await _seed(first)
        await register_consumer(first, "late-race", start="all")
        key = (reconciliation._store_identity(first), "late-race", event_id)
        async with StateDB(replacement) as other:
            other_id = await _seed(other)
            await other.execute(
                "UPDATE status_transitions SET id = ? WHERE id = ?", (event_id, other_id)
            )
            await register_consumer(other, "late-race", start="all")
        runner = TerminalReconciler(
            "late-race", _late_async_prepare(release, calls, started), timeout=1.0
        )
        result = await _first_attempt(runner, "attempt_exact", first, event_id, key, started)
        assert result.status == "failed"
        assert calls == ["effect"]
        await first.close()
        real_make_engine = engine_module.make_engine
        replaced = []

        def replace_before_connect(url, *, before_settings=None, **kwargs):
            assert before_settings is not None
            os.replace(path, original)
            os.replace(replacement, path)
            replaced.append(True)
            return real_make_engine(url, before_settings=before_settings, **kwargs)

        monkeypatch.setattr(engine_module, "make_engine", replace_before_connect)
        with caplog.at_level("WARNING", logger=reconciliation.__name__):
            release.set()
            await _wait_for_attempt_release(key)
        assert replaced == [True]
        assert f"Detached ACK failed for {event_id}: RuntimeError" in caplog.text
        assert str(path) not in caplog.text
        async with StateDB(path) as observer:
            assert not await is_acknowledged(observer, event_id, "late-race")
        async with StateDB(original) as observer:
            assert not await is_acknowledged(observer, event_id, "late-race")
    finally:
        release.set()
        await first.close()


@pytest.mark.asyncio
async def test_late_async_private_memory_close_does_not_ack_new_generation(caplog):
    release, calls, started = asyncio.Event(), [], threading.Event()
    db = StateDB(":memory:")
    await db.open()
    try:
        event_id = await _seed(db)
        await register_consumer(db, "late-private", start="all")
        key = (reconciliation._store_identity(db), "late-private", event_id)
        runner = TerminalReconciler(
            "late-private", _late_async_prepare(release, calls, started), timeout=1.0
        )
        result = await _first_attempt(runner, "attempt_exact", db, event_id, key, started)
        assert result.status == "failed"
        await asyncio.wait_for(asyncio.to_thread(started.wait), 2)
        assert calls == ["effect"]
        await db.close()
        await db.open()
        new_id = await _seed(db)
        await db.execute("UPDATE status_transitions SET id = ? WHERE id = ?", (event_id, new_id))
        await register_consumer(db, "late-private", start="all")
        with caplog.at_level("WARNING", logger=reconciliation.__name__):
            release.set()
            await _wait_for_attempt_release(key)
        assert f"Detached ACK failed for {event_id}: _MemoryStoreChangedError" in caplog.text
        assert not await is_acknowledged(db, event_id, "late-private")
        assert calls == ["effect"]
    finally:
        release.set()
        await db.close()


# The runner's configured budget applies from reservation in production. The
# delivery test controls only its outer timer; inner preparation and hook waits stay real.
_RESERVATION_BUDGET = 30.0
_HOOK_START_LIMIT = 10.0
_RESERVATION_RELEASE_LIMIT = 10.0


class _ControllableAttemptTimer:
    """Give the test an outer deadline it can expire after the hook starts."""

    deadline: asyncio.Timeout | None = None
    owner: asyncio.Task | None = None

    async def attempt_exact(self, runner, db, event_id):
        self.owner = asyncio.current_task()
        return await runner.attempt_exact(db, event_id)

    def __getattr__(self, name):
        return getattr(asyncio, name)

    async def wait_for(self, awaitable, timeout):
        if self.deadline is not None or asyncio.current_task() is not self.owner:
            return await asyncio.wait_for(awaitable, timeout)
        async with asyncio.timeout(None) as self.deadline:
            return await awaitable


@pytest_asyncio.fixture(loop_scope="function")
async def shared_keeper_store():
    name = "late-async-" + uuid.uuid4().hex
    url = f"sqlite+aiosqlite:///file:{name}?mode=memory&cache=shared&uri=true"
    async with StateDB(url=url) as db:
        event_id = await _seed(db)
        await register_consumer(db, "late-shared", start="all")
        key = (reconciliation._store_identity(db), "late-shared", event_id)
        yield db, event_id, key, url


@pytest.mark.asyncio
async def test_late_async_shared_memory_keeper_survives_closed_handle(
    shared_keeper_store, monkeypatch
):
    db, event_id, key, url = shared_keeper_store
    release, calls, started = asyncio.Event(), [], asyncio.Event()
    runner = TerminalReconciler(
        "late-shared", _late_async_prepare(release, calls, started), timeout=_RESERVATION_BUDGET
    )
    # A single attempt must reach delivery. _first_attempt retries when setup consumes
    # the real budget. Here the timer omits that preparation race; its real deadline
    # is covered by test_cancel_resistant_preparation_keeps_admission_until_settled
    # and test_strict_preparation_timeout_is_reported_while_cancel_resistant.
    timer = _ControllableAttemptTimer()
    monkeypatch.setattr(reconciliation, "asyncio", timer)
    attempt = asyncio.create_task(timer.attempt_exact(runner, db, event_id))
    startup = asyncio.create_task(started.wait())
    try:
        done, _ = await asyncio.wait(
            {attempt, startup}, timeout=_HOOK_START_LIMIT, return_when=asyncio.FIRST_COMPLETED
        )
        assert startup in done, "Delivery hook did not start before the attempt ended or timed out"
        assert timer.deadline is not None, "Delivery started without intercepting its outer timer"
        timer.deadline.reschedule(asyncio.get_running_loop().time())
        result = await asyncio.wait_for(attempt, timeout=_RESERVATION_RELEASE_LIMIT)
        assert result.status == "failed" and result.attempted, result
        assert calls == ["effect"]
        await db.close()
        async with StateDB(url=url) as observer:
            assert not await is_acknowledged(observer, event_id, "late-shared")
            release.set()
            await asyncio.wait_for(
                _wait_for_attempt_release(key), timeout=_RESERVATION_RELEASE_LIMIT
            )
            assert await is_acknowledged(observer, event_id, "late-shared")
            assert calls == ["effect"]
    finally:
        release.set()
        startup.cancel()
        attempt.cancel()
        await asyncio.gather(startup, attempt, return_exceptions=True)


@pytest.mark.asyncio
async def test_shared_memory_lookup_error_releases_unattempted_delivery(
    shared_keeper_store, monkeypatch, caplog
):
    db, event_id, key, _ = shared_keeper_store
    lookups = []

    async def fail_lookup(_db, _consumer, transition_id):
        lookups.append(transition_id)
        raise LookupError("cannot read the owed transition")

    async def unexpected_prepare(*_args):
        pytest.fail("A failed lookup reached delivery preparation")

    monkeypatch.setattr(reconciliation, "get_owed_transition", fail_lookup)
    runner = TerminalReconciler("late-shared", unexpected_prepare, timeout=_RESERVATION_BUDGET)
    result = await runner.attempt_exact(db, event_id)
    assert result.status == "failed" and not result.attempted
    assert lookups == [event_id]
    assert f"Terminal delivery failed for {event_id}: LookupError" in caplog.text
    await asyncio.wait_for(_wait_for_attempt_release(key), timeout=_RESERVATION_RELEASE_LIMIT)
    assert not await is_acknowledged(db, event_id, "late-shared")


@pytest.mark.asyncio
async def test_cancelled_late_shared_ack_observes_failed_keeper_future(monkeypatch, caplog):
    import gc

    name = "late-async-failure-" + uuid.uuid4().hex
    url = f"sqlite+aiosqlite:///file:{name}?mode=memory&cache=shared&uri=true"
    release_effect = asyncio.Event()
    keeper_started, release_keeper = asyncio.Event(), threading.Event()
    effect_started = threading.Event()
    calls, ack_tasks, loop_errors = [], [], []
    secret = "PRIVATE_KEEPER_ERROR_SENTINEL"
    loop = asyncio.get_running_loop()
    previous_handler = loop.get_exception_handler()
    original_retain = reconciliation._AttemptAdmission.retain

    def capture_ack(admission, task, *, label="hook", safe=True, observe=True):
        if label == "ACK":
            ack_tasks.append(task)
        return original_retain(admission, task, label=label, safe=safe, observe=observe)

    def failing_keeper(_admission):
        loop.call_soon_threadsafe(keeper_started.set)
        if not release_keeper.wait(3):
            raise RuntimeError("fake keeper was not released")
        raise OSError(secret)

    monkeypatch.setattr(reconciliation._AttemptAdmission, "retain", capture_ack)
    monkeypatch.setattr(reconciliation, "_keeper_ack", failing_keeper)
    loop.set_exception_handler(lambda _loop, context: loop_errors.append(context))
    db = StateDB(url=url)
    await db.open()
    try:
        event_id = await _seed(db)
        await register_consumer(db, "late-keeper-failure", start="all")
        key = (reconciliation._store_identity(db), "late-keeper-failure", event_id)
        prepare = _late_async_prepare(release_effect, calls, effect_started)
        first = TerminalReconciler("late-keeper-failure", prepare, batch_size=1, timeout=1.0)
        second = TerminalReconciler("late-keeper-failure", prepare, batch_size=1, timeout=0.05)
        result = await _first_attempt(first, "attempt_exact", db, event_id, key, effect_started)
        assert result.status == "failed"
        assert calls == ["effect"]
        release_effect.set()
        with caplog.at_level("INFO", logger=reconciliation.logger.name):
            await asyncio.wait_for(keeper_started.wait(), 1)
            assert len(ack_tasks) == 1
            ack_tasks[0].cancel()
            await asyncio.gather(ack_tasks[0], return_exceptions=True)
            assert ack_tasks[0].cancelled()
            assert (await second.attempt_exact(db, event_id)).status == "busy"
            release_keeper.set()
            await _wait_for_attempt_release(key)

            async def wait_for_keeper_log():
                while f"Detached keeper failed for {event_id}: OSError" not in caplog.text:
                    await asyncio.sleep(0)

            await asyncio.wait_for(wait_for_keeper_log(), 1)
            gc.collect()
            await asyncio.sleep(0)
        assert not await is_acknowledged(db, event_id, "late-keeper-failure")
        assert calls == ["effect"]
        assert not loop_errors
        assert f"Detached keeper failed for {event_id}: OSError" in caplog.text
        assert secret not in caplog.text
    finally:
        release_effect.set()
        release_keeper.set()
        await db.close()
        loop.set_exception_handler(previous_handler)


@pytest.mark.asyncio
@pytest.mark.parametrize("timing", ["before-success", "before-connect"])
@pytest.mark.parametrize("remove", ["unlink", "move"])
@pytest.mark.parametrize("location", ["ordinary", "encoded-uri"])
async def test_late_async_ack_never_recreates_missing_sqlite_file(
    tmp_path, monkeypatch, caplog, timing, remove, location
):
    import lionhub.state.engine as engine_module

    path = tmp_path / ("state.db" if location == "ordinary" else "state #?% space.db")
    moved = tmp_path / "original.db"
    url = f"sqlite+aiosqlite:///{path.as_uri()}?mode=rwc&uri=true&timeout=5"
    db = StateDB(path) if location == "ordinary" else StateDB(url=url)
    release, calls, started = asyncio.Event(), [], threading.Event()
    removed = []

    def remove_path():
        if remove == "unlink":
            path.unlink()
        else:
            path.rename(moved)
        removed.append(True)

    await db.open()
    try:
        event_id = await _seed(db)
        await register_consumer(db, "late-missing", start="all")
        key = (reconciliation._store_identity(db), "late-missing", event_id)
        runner = TerminalReconciler(
            "late-missing", _late_async_prepare(release, calls, started), timeout=1.0
        )
        result = await _first_attempt(runner, "attempt_exact", db, event_id, key, started)
        assert result.status == "failed"
        assert calls == ["effect"]
        await db.close()
        if timing == "before-success":
            remove_path()
        else:
            real_make_engine = engine_module.make_engine

            def remove_after_identity_check(url, *, before_settings=None, **kwargs):
                assert before_settings is not None
                remove_path()
                return real_make_engine(url, before_settings=before_settings, **kwargs)

            monkeypatch.setattr(engine_module, "make_engine", remove_after_identity_check)
        with caplog.at_level("WARNING", logger=reconciliation.__name__):
            release.set()
            await _wait_for_attempt_release(key)
        assert removed == [True]
        assert not path.exists()
        assert calls == ["effect"]
        assert f"Detached ACK failed for {event_id}:" in caplog.text
        assert str(path) not in caplog.text
        if remove == "move":
            async with StateDB(moved) as observer:
                assert not await is_acknowledged(observer, event_id, "late-missing")
        # If unlinked there is no surviving ledger to inspect: do not call its
        # missing ACK a durable debt in a database that no longer exists.
    finally:
        release.set()
        await db.close()


@pytest.mark.asyncio
async def test_late_async_ack_preserves_encoded_sqlite_uri_and_options(tmp_path):
    path = tmp_path / "state #?% space.db"
    url = f"sqlite+aiosqlite:///{path.as_uri()}?mode=rwc&uri=true&timeout=5"
    release, calls, started = asyncio.Event(), [], threading.Event()
    db = StateDB(url=url)
    await db.open()
    try:
        event_id = await _seed(db)
        await register_consumer(db, "late-encoded", start="all")
        key = (reconciliation._store_identity(db), "late-encoded", event_id)
        runner = TerminalReconciler(
            "late-encoded", _late_async_prepare(release, calls, started), timeout=1.0
        )
        result = await _first_attempt(runner, "attempt_exact", db, event_id, key, started)
        assert result.status == "failed"
        assert calls == ["effect"]
        await db.close()
        release.set()
        await _wait_for_attempt_release(key)
        async with StateDB(url=url) as observer:
            assert await is_acknowledged(observer, event_id, "late-encoded")
        assert calls == ["effect"]
    finally:
        release.set()
        await db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("adapter", ["attempt_exact", "attempt_replay"])
@pytest.mark.parametrize("readonly", [True, False], ids=["readonly", "writable"])
async def test_readonly_attempt_refused_before_admission_or_effect(
    tmp_path, monkeypatch, adapter, readonly
):
    import lionhub.state.engine as engine_module

    path = tmp_path / "readonly.db"
    async with StateDB(path) as db:
        event_id = await _seed(db)
        await register_consumer(db, "readonly-control", start="all")

    preparations, effects, acks, new_engines = [], [], [], []
    original_ack, original_engine = reconciliation.ack_delivery, engine_module.make_engine

    async def prepare(_row, _db):
        preparations.append(True)

        async def deliver():
            effects.append(True)
            return DeliveryOutcome.SUCCESS

        return PreparedDelivery(deliver)

    async def observe_ack(*args, **kwargs):
        acks.append(True)
        return await original_ack(*args, **kwargs)

    def observe_engine(*args, **kwargs):
        new_engines.append(True)
        return original_engine(*args, **kwargs)

    async with StateDB(path, readonly=readonly) as handle:
        assert not await is_acknowledged(handle, event_id, "readonly-control")
        key = (reconciliation._store_identity(handle), "readonly-control", event_id)
        with monkeypatch.context() as patch:
            patch.setattr(reconciliation, "ack_delivery", observe_ack)
            patch.setattr(engine_module, "make_engine", observe_engine)
            result = await getattr(TerminalReconciler("readonly-control", prepare), adapter)(
                handle, event_id
            )
        assert new_engines == []
        with reconciliation._workers_lock:
            assert key not in reconciliation._attempts and key not in reconciliation._workers
        if readonly:
            assert result.status == "failed" and result.attempted is False
            assert preparations == effects == acks == []
        else:
            assert result.status == "acknowledged" and result.attempted is True
            assert preparations == effects == acks == [True]
        assert await is_acknowledged(handle, event_id, "readonly-control") is (not readonly)
    async with StateDB(path) as observer:
        assert await is_acknowledged(observer, event_id, "readonly-control") is (not readonly)


@pytest.mark.asyncio
@pytest.mark.parametrize("adapter", ["attempt_exact", "attempt_replay"])
@pytest.mark.parametrize("mode", ["mode-ro", "immutable", "mode-rw"])
async def test_sqlite_readonly_uri_refused_before_effect_with_writable_control(
    tmp_path, monkeypatch, adapter, mode
):
    from lionhub.state.engine import make_readonly_engine

    path = tmp_path / "uri-readonly.db"
    async with StateDB(path) as initial:
        event_id = await _seed(initial)
        await register_consumer(initial, "uri-control", start="all")
    query = {"mode-ro": "mode=ro", "immutable": "immutable=1", "mode-rw": "mode=rw"}[mode]
    handle = StateDB(url=f"sqlite+aiosqlite:///{path.as_uri()}?{query}&uri=true")
    if mode == "mode-rw":
        await handle.open()
    else:
        # A readable real ledger, with a handle whose raw URL carries the
        # restriction. Opening it through StateDB.open would first run native
        # schema setup, which is not part of attempt admission.
        handle._engine = make_readonly_engine(StateDB(path).url)
    preparations, effects, acks = [], [], []
    original_ack = reconciliation.ack_delivery

    async def prepare(_row, _db):
        preparations.append(True)

        async def deliver():
            effects.append(True)
            return DeliveryOutcome.SUCCESS

        return PreparedDelivery(deliver)

    async def observe_ack(*args, **kwargs):
        acks.append(True)
        return await original_ack(*args, **kwargs)

    try:
        assert not await is_acknowledged(handle, event_id, "uri-control")
        key = (reconciliation._store_identity(handle), "uri-control", event_id)
        monkeypatch.setattr(reconciliation, "ack_delivery", observe_ack)
        result = await getattr(TerminalReconciler("uri-control", prepare), adapter)(
            handle, event_id
        )
        with reconciliation._workers_lock:
            assert key not in reconciliation._attempts and key not in reconciliation._workers
        if mode == "mode-rw":
            assert result.status == "acknowledged" and result.attempted is True
            assert preparations == effects == acks == [True]
        else:
            assert result.status == "failed" and result.attempted is False
            assert preparations == effects == acks == []
        assert await is_acknowledged(handle, event_id, "uri-control") is (mode == "mode-rw")
    finally:
        await handle.close()
    async with StateDB(path) as observer:
        assert await is_acknowledged(observer, event_id, "uri-control") is (mode == "mode-rw")
