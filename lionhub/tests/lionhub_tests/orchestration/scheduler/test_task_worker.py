# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""ADR-0071 D4: the local (host-only) worker/claim loop.

Covers the claim CAS race, cancel-beats-claim, bounded lease-expiry
recovery (R1), terminal re-entry rejection (R2), the D3 claim predicate,
and a full submit -> claim -> execute -> completed round trip.
"""

from __future__ import annotations

import asyncio
import time
import uuid

import pytest
from sqlalchemy import text

from lionhub.orchestration.scheduler.worker import (
    MAX_LEASE_ATTEMPTS,
    claim_and_execute,
    reap_expired_leases,
    worker_tick,
)
from lionhub.serve.daemon.services.task_applications import TaskApplication, submit_task
from lionhub.state.db import StateDB, TransitionRejectedError
from lionhub.state.transitions import Actor, StateReason, TransitionRequest, transition
from tests._state_db_fixtures import db as db


async def _submit_host_task(db: StateDB, **overrides) -> str:
    kwargs = {"action_kind": "agent", "args": {}, "execution_target": "host"}
    kwargs.update(overrides)
    app = TaskApplication(**kwargs)
    return await submit_task(db, app)


async def _make_scheduled_queued_row(db: StateDB) -> str:
    """A schedule-fired-shaped row (schedule_id NOT NULL) that otherwise
    looks host-claimable in every other column — proves the worker's claim
    predicate excludes it regardless."""
    sched_id = str(uuid.uuid4())
    await db.create_schedule(
        {
            "id": sched_id,
            "name": f"sched-{sched_id}",
            "trigger_type": "interval",
            "interval_sec": 60,
            "action_kind": "agent",
        }
    )
    run_id = str(uuid.uuid4())
    now = time.time()
    await db.create_schedule_run(
        {
            "id": run_id,
            "schedule_id": sched_id,
            "trigger_context": {},
            "action_kind": "agent",
            "action_args": {},
            "status": "queued",
            "fired_at": now,
        }
    )
    async with db._tx() as conn:
        await conn.execute(
            text(
                "UPDATE schedule_runs SET execution_target = 'host', "
                "queued_at = :now, required_capabilities = '[]' WHERE id = :id"
            ),
            {"now": now, "id": run_id},
        )
    return run_id


async def _noop_execute(row: dict) -> tuple[int, str]:
    return 0, ""


async def _failing_execute(row: dict) -> tuple[int, str]:
    return 1, "boom"


async def _timed_out_execute(row: dict) -> tuple[int, str]:
    from lionhub.orchestration.scheduler.subprocess import SubprocessDeadlineExceededError

    raise SubprocessDeadlineExceededError(
        invocation_id=f"inv-{row['id']}",
        deadline_seconds=2,
    )


# Claim CAS race


async def test_two_concurrent_claims_exactly_one_wins(tmp_path) -> None:
    # A real (file-backed) StateDB, not ":memory:": genuinely concurrent
    # transactions need the connection pool a file DB gets, matching the
    # dispatch outbox's own concurrent-CAS test precedent
    # (tests/dispatch/test_outbox.py's tmp_path-based StateDB).
    async with StateDB(tmp_path / "state.db") as db:
        run_id = await _submit_host_task(db)

        claimed_counts = await asyncio.gather(
            claim_and_execute(db, worker_id="w1", execute=_noop_execute),
            claim_and_execute(db, worker_id="w2", execute=_noop_execute),
        )
        assert sorted(claimed_counts) == [0, 1]

        row = await db.fetch_one(
            "SELECT leased_by, lease_attempts, status FROM schedule_runs WHERE id = ?", (run_id,)
        )
    assert row["leased_by"] in ("w1", "w2")
    assert row["lease_attempts"] == 1
    assert row["status"] == "completed"


# Cancel beats claim


async def test_cancelled_before_claim_is_never_leased(db: StateDB) -> None:
    from lionhub.serve.daemon.services.task_applications import cancel_task

    run_id = await _submit_host_task(db)
    assert await cancel_task(db, run_id, actor=Actor(type="operator", id="test")) is True

    claimed = await claim_and_execute(db, worker_id="w1", execute=_noop_execute)
    assert claimed == 0

    row = await db.fetch_one("SELECT status, leased_by FROM schedule_runs WHERE id = ?", (run_id,))
    assert row["status"] == "cancelled"
    assert row["leased_by"] is None


# Lease-expiry recovery


async def test_expired_lease_recovers_to_queued(db: StateDB) -> None:
    run_id = await _submit_host_task(db)

    # Claim it directly via the CAS transition (bypassing execution) so the
    # row is left "running" with a lease, as if a worker crashed mid-task.
    now = time.time()
    result = await transition(
        db,
        TransitionRequest(
            entity_type="schedule_run",
            entity_id=run_id,
            from_state="queued",
            to_state="running",
            reason=StateReason(code="run.started.ok"),
            actor=Actor(type="system", id="w1"),
            idempotency_key=f"claim:{run_id}",
        ),
        patch={"leased_by": "w1", "lease_expires_at": now - 10, "lease_attempts": 1},
    )
    assert result.applied is True

    counts = await reap_expired_leases(db, now=now)
    assert counts == {"requeued": 1, "failed": 0}

    row = await db.fetch_one(
        "SELECT status, leased_by, lease_expires_at, lease_attempts "
        "FROM schedule_runs WHERE id = ?",
        (run_id,),
    )
    assert row["status"] == "queued"
    assert row["leased_by"] is None
    assert row["lease_expires_at"] is None
    assert row["lease_attempts"] == 1  # preserved, not reset


async def test_live_lease_is_never_reaped(db: StateDB) -> None:
    run_id = await _submit_host_task(db)
    now = time.time()
    await transition(
        db,
        TransitionRequest(
            entity_type="schedule_run",
            entity_id=run_id,
            from_state="queued",
            to_state="running",
            reason=StateReason(code="run.started.ok"),
            actor=Actor(type="system", id="w1"),
            idempotency_key=f"claim:{run_id}",
        ),
        patch={"leased_by": "w1", "lease_expires_at": now + 300, "lease_attempts": 1},
    )

    counts = await reap_expired_leases(db, now=now)
    assert counts == {"requeued": 0, "failed": 0}

    row = await db.fetch_one("SELECT status, leased_by FROM schedule_runs WHERE id = ?", (run_id,))
    assert row["status"] == "running"
    assert row["leased_by"] == "w1"


# Bounded re-queue


async def test_third_lease_expiry_fails_terminal_not_requeued(db: StateDB) -> None:
    run_id = await _submit_host_task(db)
    now = time.time()

    # Cycle claim -> expire MAX_LEASE_ATTEMPTS times.
    for attempt in range(1, MAX_LEASE_ATTEMPTS + 1):
        result = await transition(
            db,
            TransitionRequest(
                entity_type="schedule_run",
                entity_id=run_id,
                from_state="queued",
                to_state="running",
                reason=StateReason(code="run.started.ok"),
                actor=Actor(type="system", id="w1"),
                idempotency_key=f"claim:{run_id}:{attempt}",
            ),
            patch={
                "leased_by": "w1",
                "lease_expires_at": now - 1,
                "lease_attempts": attempt,
            },
        )
        assert result.applied is True

        counts = await reap_expired_leases(db, now=now)
        if attempt < MAX_LEASE_ATTEMPTS:
            assert counts == {"requeued": 1, "failed": 0}
        else:
            assert counts == {"requeued": 0, "failed": 1}

    row = await db.fetch_one(
        "SELECT status, lease_attempts, ended_at, exit_code, error_detail "
        "FROM schedule_runs WHERE id = ?",
        (run_id,),
    )
    assert row["status"] == "failed"
    assert row["lease_attempts"] == MAX_LEASE_ATTEMPTS
    # The reaper's terminal write records the outcome too: no process exited.
    assert row["ended_at"] == now
    assert row["exit_code"] is None
    assert row["error_detail"] == f"lease expired {MAX_LEASE_ATTEMPTS} time(s); bound (3) reached"

    # A subsequent reap pass leaves the terminal row alone (not "running").
    counts = await reap_expired_leases(db, now=now)
    assert counts == {"requeued": 0, "failed": 0}


# Terminal re-entry rejected


async def test_completed_to_running_rejected(db: StateDB) -> None:
    run_id = await _submit_host_task(db)
    await claim_and_execute(db, worker_id="w1", execute=_noop_execute)

    row = await db.fetch_one("SELECT status FROM schedule_runs WHERE id = ?", (run_id,))
    assert row["status"] == "completed"

    with pytest.raises(TransitionRejectedError, match="terminal_floor"):
        await transition(
            db,
            TransitionRequest(
                entity_type="schedule_run",
                entity_id=run_id,
                from_state="completed",
                to_state="running",
                reason=StateReason(code="run.started.ok"),
                actor=Actor(type="system", id="w1"),
                idempotency_key=f"reentry:{run_id}",
            ),
        )


async def test_failed_to_running_rejected(db: StateDB) -> None:
    run_id = await _submit_host_task(db)
    await claim_and_execute(db, worker_id="w1", execute=_failing_execute)

    row = await db.fetch_one("SELECT status FROM schedule_runs WHERE id = ?", (run_id,))
    assert row["status"] == "failed"

    with pytest.raises(TransitionRejectedError, match="terminal_floor"):
        await transition(
            db,
            TransitionRequest(
                entity_type="schedule_run",
                entity_id=run_id,
                from_state="failed",
                to_state="running",
                reason=StateReason(code="run.started.ok"),
                actor=Actor(type="system", id="w1"),
                idempotency_key=f"reentry:{run_id}",
            ),
        )


# Claim predicate


async def test_capability_carrying_row_is_never_leased(db: StateDB) -> None:
    run_id = await _submit_host_task(db, required_capabilities=["gpu-exclusive"])
    claimed = await claim_and_execute(db, worker_id="w1", execute=_noop_execute)
    assert claimed == 0
    row = await db.fetch_one("SELECT leased_by, status FROM schedule_runs WHERE id = ?", (run_id,))
    assert row["leased_by"] is None
    assert row["status"] == "queued"


async def test_workflow_kind_row_is_declined_not_leased(db: StateDB) -> None:
    run_id = await _submit_host_task(db, action_kind="workflow")
    claimed = await claim_and_execute(db, worker_id="w1", execute=_noop_execute)
    assert claimed == 0
    row = await db.fetch_one("SELECT leased_by, status FROM schedule_runs WHERE id = ?", (run_id,))
    assert row["leased_by"] is None
    assert row["status"] == "queued"


async def test_scheduler_fired_row_is_never_leased(db: StateDB) -> None:
    run_id = await _make_scheduled_queued_row(db)
    claimed = await claim_and_execute(db, worker_id="w1", execute=_noop_execute)
    assert claimed == 0
    row = await db.fetch_one("SELECT leased_by, status FROM schedule_runs WHERE id = ?", (run_id,))
    assert row["leased_by"] is None
    assert row["status"] == "queued"


# Round trip


async def test_submit_claim_execute_completed_round_trip(db: StateDB) -> None:
    run_id = await _submit_host_task(db, args={"action_prompt": "hello"})

    executed_rows: list[dict] = []

    async def _record_execute(row: dict) -> tuple[int, str]:
        executed_rows.append(row)
        return 0, ""

    counts = await worker_tick(db, worker_id="w1", execute=_record_execute)
    assert counts["claimed"] == 1
    assert counts["requeued"] == 0
    assert counts["failed"] == 0

    assert len(executed_rows) == 1
    assert executed_rows[0]["action_args"] == {"action_prompt": "hello"}

    row = await db.fetch_one("SELECT status, leased_by FROM schedule_runs WHERE id = ?", (run_id,))
    assert row["status"] == "completed"
    assert row["leased_by"] == "w1"

    audit = await db.fetch_all(
        "SELECT previous_status, status, reason_code FROM status_transitions "
        "WHERE entity_id = ? ORDER BY created_at",
        (run_id,),
    )
    assert [(a["previous_status"], a["status"]) for a in audit] == [
        ("queued", "running"),
        ("running", "completed"),
    ]


async def test_claimed_task_deadline_is_recorded_as_timed_out(db: StateDB) -> None:
    run_id = await _submit_host_task(db)

    claimed = await claim_and_execute(
        db,
        worker_id="w1",
        execute=_timed_out_execute,
    )

    assert claimed == 1
    row = await db.fetch_one("SELECT status FROM schedule_runs WHERE id = ?", (run_id,))
    assert row["status"] == "timed_out"


async def test_cancelled_to_running_rejected(db: StateDB) -> None:
    """The vocabulary is closed: cancelled is terminal, and a bare CAS from
    cancelled back to running must raise, not apply."""
    from lionhub.serve.daemon.services.task_applications import cancel_task

    run_id = await _submit_host_task(db)
    assert await cancel_task(db, run_id, actor=Actor(type="operator", id="test")) is True

    with pytest.raises(TransitionRejectedError, match="terminal_floor"):
        await transition(
            db,
            TransitionRequest(
                entity_type="schedule_run",
                entity_id=run_id,
                from_state="cancelled",
                to_state="running",
                reason=StateReason(code="run.started.ok"),
                actor=Actor(type="system", id="w1"),
                idempotency_key=f"reentry:{run_id}",
            ),
        )

    row = await db.fetch_one("SELECT status FROM schedule_runs WHERE id = ?", (run_id,))
    assert row["status"] == "cancelled"


async def test_stale_worker_cannot_finalize_a_reclaimed_lease(db: StateDB) -> None:
    """A worker that outlives its lease must not complete (or fail) the row
    after the reaper hands it to another claimant: the terminal write carries
    the claim's lease identity as a guard, so the stale write conflicts."""
    run_id = await _submit_host_task(db)
    t0 = time.time()
    w1_ttl = 5.0

    async def hijacking_execute(row: dict) -> tuple[int, str]:
        # While w1 is "executing", its lease lapses: the reaper requeues the
        # row and a second worker claims a fresh lease.
        counts = await reap_expired_leases(db, now=t0 + w1_ttl + 60)
        assert counts == {"requeued": 1, "failed": 0}
        result = await transition(
            db,
            TransitionRequest(
                entity_type="schedule_run",
                entity_id=run_id,
                from_state="queued",
                to_state="running",
                reason=StateReason(code="run.started.ok"),
                actor=Actor(type="system", id="w2"),
                idempotency_key=f"claim:{run_id}:w2",
            ),
            patch={
                "leased_by": "w2",
                "lease_expires_at": t0 + 3600,
                "lease_attempts": 2,
            },
        )
        assert result.applied is True
        return 0, ""

    claimed = await claim_and_execute(
        db, worker_id="w1", execute=hijacking_execute, now=t0, lease_ttl=w1_ttl
    )
    assert claimed == 1

    # w1's stale running -> completed was dropped by the lease-identity
    # guard: the row still belongs to w2's live claim.
    row = await db.fetch_one(
        "SELECT status, leased_by, lease_expires_at FROM schedule_runs WHERE id = ?",
        (run_id,),
    )
    assert row["status"] == "running"
    assert row["leased_by"] == "w2"
    assert row["lease_expires_at"] == t0 + 3600


# Global slot reservation hook


async def test_worker_tick_respects_injected_global_slot_reservation(db: StateDB) -> None:
    """The ad-hoc worker takes no global concurrency slot today, so real
    top-level concurrency is the configured cap plus one. worker_tick/
    claim_and_execute accept an optional reserve_slot/release_slot pair: a
    refused reservation leaves the row queued and never calls execute (the
    row is left for the next tick, same posture as every other admission
    deferral); an allowed reservation executes normally and releases the
    slot once the row reaches a terminal status."""
    run_id = await _submit_host_task(db)

    reserve_calls: list[int] = []

    async def _refusing_reserve() -> tuple[bool, object | None]:
        reserve_calls.append(1)
        return False, None

    counts = await worker_tick(
        db, worker_id="w1", execute=_noop_execute, reserve_slot=_refusing_reserve
    )
    assert counts["claimed"] == 0
    assert reserve_calls == [1]
    row = await db.fetch_one("SELECT status FROM schedule_runs WHERE id = ?", (run_id,))
    assert row["status"] == "queued"

    release_calls: list[object] = []

    async def _allowing_reserve() -> tuple[bool, object | None]:
        return True, "token-a"

    def _release(claim: object) -> None:
        release_calls.append(claim)

    counts = await worker_tick(
        db,
        worker_id="w1",
        execute=_noop_execute,
        reserve_slot=_allowing_reserve,
        release_slot=_release,
    )
    assert counts["claimed"] == 1
    assert release_calls == ["token-a"]
    row = await db.fetch_one("SELECT status FROM schedule_runs WHERE id = ?", (run_id,))
    assert row["status"] == "completed"


async def test_worker_tick_releases_slot_when_execute_raises(db: StateDB) -> None:
    """The reserved slot must be released even when execute() raises, or a
    crashing action would permanently leak a global concurrency slot."""
    run_id = await _submit_host_task(db)

    async def _boom_execute(row: dict) -> tuple[int, str]:
        raise RuntimeError("boom")

    release_calls: list[object] = []

    async def _allowing_reserve() -> tuple[bool, object | None]:
        return True, "token-b"

    counts = await worker_tick(
        db,
        worker_id="w1",
        execute=_boom_execute,
        reserve_slot=_allowing_reserve,
        release_slot=release_calls.append,
    )
    assert counts["claimed"] == 1
    assert release_calls == ["token-b"]
    row = await db.fetch_one("SELECT status FROM schedule_runs WHERE id = ?", (run_id,))
    assert row["status"] == "failed"


async def test_worker_tick_releases_slot_when_queued_to_running_transition_raises(
    db: StateDB, monkeypatch
) -> None:
    """The reserved slot must be released even when the queued->running
    transition itself raises, not only when execute() raises. Before the
    fix, the release `finally` started after this transition call, so a
    raise here leaked the slot permanently while leaving the row `queued`."""
    from lionhub.orchestration.scheduler import worker as worker_mod

    run_id = await _submit_host_task(db)

    release_calls: list[object] = []

    async def _allowing_reserve() -> tuple[bool, object | None]:
        return True, "token-c"

    async def _boom_transition(*args, **kwargs):
        raise RuntimeError("transition boom")

    monkeypatch.setattr(worker_mod, "transition", _boom_transition)

    with pytest.raises(RuntimeError, match="transition boom"):
        await worker_tick(
            db,
            worker_id="w1",
            execute=_noop_execute,
            reserve_slot=_allowing_reserve,
            release_slot=release_calls.append,
        )

    assert release_calls == ["token-c"], "reserved slot must be released when transition() raises"
    row = await db.fetch_one("SELECT status FROM schedule_runs WHERE id = ?", (run_id,))
    assert row["status"] == "queued"


async def test_worker_tick_releases_slot_when_queued_to_running_transition_cancelled(
    db: StateDB, monkeypatch
) -> None:
    """Same hazard as above but for asyncio.CancelledError specifically --
    the reproduction shape from the review: reserve succeeds, then the
    queued->running transition is cancelled before it can complete."""
    from lionhub.orchestration.scheduler import worker as worker_mod

    run_id = await _submit_host_task(db)

    release_calls: list[object] = []

    async def _allowing_reserve() -> tuple[bool, object | None]:
        return True, "token-d"

    async def _cancelled_transition(*args, **kwargs):
        raise asyncio.CancelledError()

    monkeypatch.setattr(worker_mod, "transition", _cancelled_transition)

    with pytest.raises(asyncio.CancelledError):
        await worker_tick(
            db,
            worker_id="w1",
            execute=_noop_execute,
            reserve_slot=_allowing_reserve,
            release_slot=release_calls.append,
        )

    assert release_calls == ["token-d"], "reserved slot must be released on cancellation too"
    row = await db.fetch_one("SELECT status FROM schedule_runs WHERE id = ?", (run_id,))
    assert row["status"] == "queued"


# Lease renewal (ADR-0071 delta 5)


async def _sleep_then_reap(db: StateDB, seconds: float, reaped: list[dict[str, int]]) -> None:
    await asyncio.sleep(seconds)
    reaped.append(await reap_expired_leases(db, now=time.time()))


async def test_a_run_longer_than_its_lease_keeps_the_claim(db: StateDB) -> None:
    """A run that outlasts the lease TTL is renewed while it runs, so a reaper
    pass after the first TTL finds the lease live and leaves the row alone."""
    run_id = await _submit_host_task(db)
    reaped: list[dict[str, int]] = []

    async def _long_execute(row: dict) -> tuple[int, str]:
        await _sleep_then_reap(db, 1.6, reaped)
        return 0, ""

    claimed = await claim_and_execute(db, worker_id="w1", execute=_long_execute, lease_ttl=1.0)

    assert claimed == 1
    assert reaped == [{"requeued": 0, "failed": 0}]
    row = await db.fetch_one(
        "SELECT status, leased_by, lease_attempts FROM schedule_runs WHERE id = ?", (run_id,)
    )
    assert row["status"] == "completed"
    assert row["leased_by"] == "w1"
    assert row["lease_attempts"] == 1


async def test_a_renewal_that_raises_is_tried_again(db: StateDB, monkeypatch) -> None:
    from lionhub.orchestration.scheduler import worker as worker_mod

    run_id = await _submit_host_task(db)
    real_renew = worker_mod._renew_lease
    calls = 0

    async def _flaky_renew(*args, **kwargs) -> bool:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("database is locked")
        return await real_renew(*args, **kwargs)

    monkeypatch.setattr(worker_mod, "_renew_lease", _flaky_renew)
    reaped: list[dict[str, int]] = []

    async def _long_execute(row: dict) -> tuple[int, str]:
        await _sleep_then_reap(db, 1.6, reaped)
        return 0, ""

    await claim_and_execute(db, worker_id="w1", execute=_long_execute, lease_ttl=1.0)

    assert calls >= 2
    assert reaped == [{"requeued": 0, "failed": 0}]
    row = await db.fetch_one("SELECT status FROM schedule_runs WHERE id = ?", (run_id,))
    assert row["status"] == "completed"


async def test_a_renewal_that_commits_and_then_raises_keeps_the_claim(
    db: StateDB, monkeypatch
) -> None:
    """A renewal whose UPDATE lands but whose caller sees an error leaves the new
    expiry on the row; the worker reads it back, so later renewals and the
    terminal write still match the row."""
    from lionhub.orchestration.scheduler import worker as worker_mod

    run_id = await _submit_host_task(db)
    real_renew = worker_mod._renew_lease
    calls = 0

    async def _commit_then_raise(db_, run_id_, lease, **kwargs) -> bool:
        nonlocal calls
        calls += 1
        if calls == 1:
            held = lease.expires_at
            assert await real_renew(db_, run_id_, lease, **kwargs) is True
            lease.expires_at = held  # the caller never learned the new expiry
            raise RuntimeError("connection reset after commit")
        return await real_renew(db_, run_id_, lease, **kwargs)

    monkeypatch.setattr(worker_mod, "_renew_lease", _commit_then_raise)
    reaped: list[dict[str, int]] = []

    async def _long_execute(row: dict) -> tuple[int, str]:
        await _sleep_then_reap(db, 1.6, reaped)
        return 0, ""

    await claim_and_execute(db, worker_id="w1", execute=_long_execute, lease_ttl=1.0)

    assert calls >= 3
    assert reaped == [{"requeued": 0, "failed": 0}]
    row = await db.fetch_one("SELECT status, ended_at FROM schedule_runs WHERE id = ?", (run_id,))
    assert row["status"] == "completed" and row["ended_at"] is not None


async def test_a_run_past_its_execution_deadline_loses_its_lease(db: StateDB, monkeypatch) -> None:
    """Renewal stops one lease after the execution deadline, so a run that never
    returns is reclaimed by the reaper as it was before renewal existed."""
    from lionhub.orchestration.scheduler import worker as worker_mod

    monkeypatch.setattr(worker_mod, "_execution_deadline", lambda action_kind: 0.3)
    run_id = await _submit_host_task(db)
    reaped: list[dict[str, int]] = []

    async def _hung_execute(row: dict) -> tuple[int, str]:
        await _sleep_then_reap(db, 2.0, reaped)
        return 0, ""

    await claim_and_execute(db, worker_id="w1", execute=_hung_execute, lease_ttl=0.6)

    # Renewals stop at 0.9 s, so the lease has lapsed by the reap at 2.0 s and the
    # late terminal write is dropped by its guard.
    assert reaped == [{"requeued": 1, "failed": 0}]
    row = await db.fetch_one("SELECT status, leased_by FROM schedule_runs WHERE id = ?", (run_id,))
    assert row["status"] == "queued" and row["leased_by"] is None


async def test_a_lost_lease_is_never_renewed_back(db: StateDB) -> None:
    """Once the reaper hands the row to another worker, the first worker's
    renewals match nothing: they never move the new holder's expiry."""
    run_id = await _submit_host_task(db)
    t0 = time.time()

    async def _hijacked_execute(row: dict) -> tuple[int, str]:
        assert await reap_expired_leases(db, now=t0 + 60) == {"requeued": 1, "failed": 0}
        result = await transition(
            db,
            TransitionRequest(
                entity_type="schedule_run",
                entity_id=run_id,
                from_state="queued",
                to_state="running",
                reason=StateReason(code="run.started.ok"),
                actor=Actor(type="system", id="w2"),
                idempotency_key=f"claim:{run_id}:w2",
            ),
            patch={"leased_by": "w2", "lease_expires_at": t0 + 3600, "lease_attempts": 2},
        )
        assert result.applied is True
        # Two renewal intervals of w1's 0.6 s lease pass while w2 holds the row.
        await asyncio.sleep(0.5)
        return 0, ""

    claimed = await claim_and_execute(db, worker_id="w1", execute=_hijacked_execute, lease_ttl=0.6)

    assert claimed == 1
    row = await db.fetch_one(
        "SELECT status, leased_by, lease_expires_at FROM schedule_runs WHERE id = ?",
        (run_id,),
    )
    assert row["status"] == "running"
    assert row["leased_by"] == "w2"
    assert row["lease_expires_at"] == t0 + 3600


# Outcome columns (ADR-0071 delta 6)


async def _exit_three_silently(row: dict) -> tuple[int, str]:
    return 3, ""


async def _raising_execute(row: dict) -> tuple[int, str]:
    raise RuntimeError("no li on PATH")


@pytest.mark.parametrize(
    ("execute", "status", "exit_code", "error_detail"),
    [
        (_noop_execute, "completed", 0, None),
        (_failing_execute, "failed", 1, "boom"),
        (_exit_three_silently, "failed", 3, "exit code 3"),
        (_raising_execute, "failed", 1, "RuntimeError: no li on PATH"),
    ],
)
async def test_the_terminal_write_records_the_outcome(
    db: StateDB, execute, status: str, exit_code: int, error_detail: str | None
) -> None:
    run_id = await _submit_host_task(db)
    before = time.time()

    await claim_and_execute(db, worker_id="w1", execute=execute)

    row = await db.fetch_one(
        "SELECT status, ended_at, exit_code, error_detail FROM schedule_runs WHERE id = ?",
        (run_id,),
    )
    assert row["status"] == status
    assert row["ended_at"] is not None
    assert row["ended_at"] >= before
    assert row["exit_code"] == exit_code
    assert row["error_detail"] == error_detail


async def test_a_run_cut_off_at_its_deadline_records_no_exit_code(db: StateDB) -> None:
    run_id = await _submit_host_task(db)

    await claim_and_execute(db, worker_id="w1", execute=_timed_out_execute)

    row = await db.fetch_one(
        "SELECT status, ended_at, exit_code, error_detail FROM schedule_runs WHERE id = ?",
        (run_id,),
    )
    assert row["status"] == "timed_out"
    assert row["ended_at"] is not None
    assert row["exit_code"] is None
    assert row["error_detail"]
