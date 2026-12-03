# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""ADR-0071 Amendment 1, A3 and A4: the runs a request records and the reaper
that reads them.

A run's entry is on the row before its handler is launched, the launched
child's identity is written into it, and a lapsed lease is judged through the
newest run: a live run keeps its row, a gone run takes the end its run.json
recorded, and a cancelled request is never requeued.
"""

from __future__ import annotations

import json
import socket
import subprocess
import time

import psutil
import pytest
from sqlalchemy import bindparam, text
from sqlalchemy.types import JSON

from lionagi.ln._proc import _RecordedWorkerIdentity, raw_create_time
from lionhub.orchestration.scheduler import task_runs
from lionhub.orchestration.scheduler.worker import (
    MAX_LEASE_ATTEMPTS,
    claim_and_execute,
    default_execute,
    reap_expired_leases,
)
from lionhub.serve.daemon.services.task_applications import TaskApplication, submit_task
from lionhub.state.db import SESSION_TERMINAL_STATUSES, StateDB
from lionhub.state.reasons import RunReasons
from lionhub.state.transitions import Actor, StateReason, TransitionRequest, transition
from tests._state_db_fixtures import db as db

TTL = 30.0


async def _submit(db: StateDB) -> str:
    return await submit_task(
        db, TaskApplication(action_kind="agent", args={}, execution_target="host")
    )


async def _set_context(db: StateDB, run_id: str, context: dict) -> None:
    async with db._tx() as conn:
        await conn.execute(
            text("UPDATE schedule_runs SET trigger_context = :tc WHERE id = :id").bindparams(
                bindparam("tc", type_=JSON)
            ),
            {"tc": context, "id": run_id},
        )


async def _running_request(
    db: StateDB, context: dict, *, expires_at: float, attempts: int = 1
) -> str:
    run_id = await _submit(db)
    result = await transition(
        db,
        TransitionRequest(
            entity_type="schedule_run",
            entity_id=run_id,
            from_state="queued",
            to_state="running",
            reason=StateReason(code=RunReasons.STARTED_OK),
            actor=Actor(type="system", id="w1"),
            idempotency_key=f"claim:{run_id}",
        ),
        patch={"leased_by": "w1", "lease_expires_at": expires_at, "lease_attempts": attempts},
    )
    assert result.applied is True
    await _set_context(db, run_id, context)
    return run_id


async def _row(db: StateDB, run_id: str) -> dict:
    """The row, with the reason code of its newest transition as ``reason_code``."""
    row = await db.fetch_one(
        "SELECT status, lease_expires_at, leased_by, error_detail, trigger_context "
        "FROM schedule_runs WHERE id = ?",
        (run_id,),
    )
    found = dict(row)
    found["trigger_context"] = task_runs.trigger_context(found["trigger_context"])
    latest = await db.fetch_one(
        "SELECT reason_code FROM status_transitions WHERE entity_id = ? "
        "ORDER BY created_at DESC LIMIT 1",
        (run_id,),
    )
    found["reason_code"] = latest["reason_code"] if latest else None
    return found


def _identity(proc: subprocess.Popen) -> dict:
    return {
        "pid": proc.pid,
        "pgid": proc.pid,
        "pid_create_time": raw_create_time(psutil.Process(proc.pid)),
        "pid_host": socket.gethostname(),
        "pid_boot_time": psutil.boot_time(),
        "process_identity_mode": "local",
    }


@pytest.fixture
def live_group():
    proc = subprocess.Popen(["/bin/sleep", "60"], start_new_session=True)
    try:
        yield proc
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()


@pytest.fixture
def gone_identity() -> dict:
    proc = subprocess.Popen(["/bin/sleep", "60"], start_new_session=True)
    identity = _identity(proc)
    proc.kill()
    proc.wait()
    return identity


@pytest.fixture
def runs_root(tmp_path, monkeypatch):
    monkeypatch.setattr(task_runs._runs, "RUNS_ROOT", tmp_path)
    return tmp_path


def _write_run_json(root, run_id: str, **fields) -> None:
    (root / run_id).mkdir()
    (root / run_id / "run.json").write_text(json.dumps({"run_id": run_id, **fields}))


# The worker records each run (A3)


async def test_a_claimed_request_records_one_run_and_hands_its_ids_to_the_handler(
    db: StateDB,
) -> None:
    request_id = await _submit(db)
    seen: list[dict] = []

    async def _execute(row: dict) -> tuple[int, str]:
        seen.append(dict(row))
        context = (await _row(db, request_id))["trigger_context"]
        assert [entry["run_id"] for entry in context["runs"]] == [row["run_id"]]
        return 0, ""

    assert await claim_and_execute(db, worker_id="w1", execute=_execute) == 1

    assert seen[0]["request_id"] == request_id
    row = await _row(db, request_id)
    assert row["status"] == "completed"
    assert len(row["trigger_context"]["runs"]) == 1


async def test_a_run_longer_than_the_lease_ttl_completes_once_with_one_run(db: StateDB) -> None:
    request_id = await _submit(db)
    reaped: list[dict[str, int]] = []

    async def _long_execute(row: dict) -> tuple[int, str]:
        import asyncio

        await asyncio.sleep(1.6)
        reaped.append(await reap_expired_leases(db, now=time.time()))
        return 0, ""

    assert await claim_and_execute(db, worker_id="w1", execute=_long_execute, lease_ttl=1.0) == 1

    assert reaped == [{"requeued": 0, "failed": 0}]
    row = await _row(db, request_id)
    assert row["status"] == "completed"
    assert len(row["trigger_context"]["runs"]) == 1


async def test_the_launched_process_is_written_into_the_run(db: StateDB) -> None:
    request_id = await _submit(db)
    identity = _RecordedWorkerIdentity(4242, 4242, 1700000000.5, "host-a", 1690000000.0, "local")

    async def _execute(row: dict) -> tuple[int, str]:
        assert await row["publish_process"](identity) is True
        return 0, ""

    await claim_and_execute(db, worker_id="w1", execute=_execute)

    (entry,) = (await _row(db, request_id))["trigger_context"]["runs"]
    assert entry["pid"] == 4242
    assert entry["pgid"] == 4242
    assert entry["pid_create_time"] == 1700000000.5
    assert entry["pid_host"] == "host-a"
    assert entry["process_identity_mode"] == "local"


async def test_the_process_is_not_recorded_once_a_canceller_holds_the_row(db: StateDB) -> None:
    request_id = await _submit(db)
    identity = _RecordedWorkerIdentity(4242, 4242, 1700000000.5, "host-a", 1690000000.0, "local")
    published: list[bool] = []

    async def _execute(row: dict) -> tuple[int, str]:
        current = await _row(db, request_id)
        result = await transition(
            db,
            TransitionRequest(
                entity_type="schedule_run",
                entity_id=request_id,
                from_state="running",
                to_state="running",
                reason=StateReason(code=RunReasons.STARTED_OK, summary="cancel requested"),
                actor=Actor(type="system", id="canceller"),
                idempotency_key=f"cancel:{request_id}",
            ),
            guard={"leased_by": "w1", "lease_expires_at": current["lease_expires_at"]},
            patch={
                "leased_by": "canceller",
                "lease_expires_at": time.time() + 600,
                "trigger_context": {"cancel_requested_at": time.time()},
            },
        )
        assert result.applied is True
        published.append(await row["publish_process"](identity))
        return 0, ""

    await claim_and_execute(db, worker_id="w1", execute=_execute)

    assert published == [False]
    row = await _row(db, request_id)
    assert row["status"] == "running"
    assert row["leased_by"] == "canceller"
    (entry,) = row["trigger_context"]["runs"]
    assert "pid" not in entry
    assert "cancel_requested_at" in row["trigger_context"]


async def test_an_expiry_the_reaper_moved_is_taken_up_by_the_terminal_write(db: StateDB) -> None:
    request_id = await _submit(db)

    async def _execute(row: dict) -> tuple[int, str]:
        # What A4(a) does to a lapsed lease whose run is alive.
        async with db._tx() as conn:
            await conn.execute(
                text("UPDATE schedule_runs SET lease_expires_at = :e WHERE id = :id"),
                {"e": time.time() + 900, "id": request_id},
            )
        return 0, ""

    await claim_and_execute(db, worker_id="w1", execute=_execute)

    assert (await _row(db, request_id))["status"] == "completed"


async def test_a_terminal_write_is_dropped_once_another_worker_holds_the_row(
    db: StateDB,
) -> None:
    request_id = await _submit(db)

    async def _execute(row: dict) -> tuple[int, str]:
        async with db._tx() as conn:
            await conn.execute(
                text("UPDATE schedule_runs SET leased_by = 'w2' WHERE id = :id"),
                {"id": request_id},
            )
        return 0, ""

    await claim_and_execute(db, worker_id="w1", execute=_execute)

    row = await _row(db, request_id)
    assert row["status"] == "running"
    assert row["leased_by"] == "w2"


async def test_a_profile_handler_that_no_longer_resolves_ends_the_request_failed(
    db: StateDB,
) -> None:
    request_id = await _submit(db)
    await _set_context(
        db, request_id, {"handler": {"kind": "profile", "name": "no-such-profile-q7"}}
    )

    await claim_and_execute(db, worker_id="w1", execute=default_execute)

    row = await _row(db, request_id)
    assert row["status"] == "failed"
    assert row["reason_code"] == RunReasons.FAILED_HANDLER_PROFILE_MISSING
    assert "no-such-profile-q7" in row["error_detail"]


# The reaper reads the newest run (A4)


async def test_a_live_run_keeps_its_row_and_has_its_lease_extended(
    db: StateDB, live_group, runs_root
) -> None:
    now = time.time()
    entry = {"run_id": "20261203T000000-live01", "started_at": now - 600, **_identity(live_group)}
    request_id = await _running_request(db, {"runs": [entry]}, expires_at=now - 1)

    assert await reap_expired_leases(db, now=now, lease_ttl=TTL) == {"requeued": 0, "failed": 0}

    row = await _row(db, request_id)
    assert row["status"] == "running"
    assert row["lease_expires_at"] == now + TTL
    assert live_group.poll() is None


async def test_a_cancelled_live_run_has_its_group_ended_and_closes_cancelled(
    db: StateDB, live_group, runs_root
) -> None:
    now = time.time()
    entry = {"run_id": "20261203T000000-live02", "started_at": now - 600, **_identity(live_group)}
    context = {"runs": [entry], "cancel_requested_at": now - 30}
    request_id = await _running_request(db, context, expires_at=now - 1)

    await reap_expired_leases(db, now=now, lease_ttl=TTL)

    row = await _row(db, request_id)
    assert row["status"] == "cancelled"
    assert row["reason_code"] == RunReasons.CANCELLED_REQUEST
    assert live_group.wait(timeout=10) is not None


@pytest.mark.parametrize(
    ("word", "status", "code"),
    [
        ("completed", "completed", RunReasons.COMPLETED_RECORDED_END),
        ("failed", "failed", RunReasons.FAILED_RECORDED_END),
        ("timed_out", "timed_out", RunReasons.TIMED_OUT_RECORDED_END),
        ("cancelled", "failed", RunReasons.FAILED_RECORDED_END),
        ("exploded", "failed", RunReasons.FAILED_RECORDED_END),
    ],
)
async def test_a_gone_run_takes_the_end_its_run_json_recorded(
    db: StateDB, gone_identity, runs_root, word, status, code
) -> None:
    now = time.time()
    run = "20261203T000000-gone01"
    _write_run_json(runs_root, run, status=word, ended_at=now - 100)
    entry = {"run_id": run, "started_at": now - 600, **gone_identity}
    request_id = await _running_request(db, {"runs": [entry]}, expires_at=now - 1)

    await reap_expired_leases(db, now=now, lease_ttl=TTL)

    row = await _row(db, request_id)
    assert row["status"] == status
    assert row["reason_code"] == code
    if status != "completed":
        assert word in row["error_detail"]


async def test_an_end_recorded_before_the_cancel_landed_is_kept(
    db: StateDB, gone_identity, runs_root
) -> None:
    now = time.time()
    run = "20261203T000000-gone02"
    _write_run_json(runs_root, run, status="completed", ended_at=now - 100)
    entry = {"run_id": run, "started_at": now - 600, **gone_identity}
    context = {"runs": [entry], "cancel_requested_at": now - 50}
    request_id = await _running_request(db, context, expires_at=now - 1)

    await reap_expired_leases(db, now=now, lease_ttl=TTL)

    assert (await _row(db, request_id))["status"] == "completed"


async def test_an_end_recorded_after_the_cancel_closes_cancelled(
    db: StateDB, gone_identity, runs_root
) -> None:
    now = time.time()
    run = "20261203T000000-gone03"
    _write_run_json(runs_root, run, status="failed", ended_at=now - 20)
    entry = {"run_id": run, "started_at": now - 600, **gone_identity}
    context = {"runs": [entry], "cancel_requested_at": now - 50}
    request_id = await _running_request(db, context, expires_at=now - 1)

    await reap_expired_leases(db, now=now, lease_ttl=TTL)

    row = await _row(db, request_id)
    assert row["status"] == "cancelled"
    assert row["reason_code"] == RunReasons.CANCELLED_REQUEST


async def test_a_cancelled_request_whose_run_recorded_nothing_is_never_requeued(
    db: StateDB, gone_identity, runs_root
) -> None:
    now = time.time()
    entry = {"run_id": "20261203T000000-gone04", "started_at": now - 600, **gone_identity}
    context = {"runs": [entry], "cancel_requested_at": now - 50}
    request_id = await _running_request(db, context, expires_at=now - 1)

    assert await reap_expired_leases(db, now=now, lease_ttl=TTL) == {"requeued": 0, "failed": 0}

    assert (await _row(db, request_id))["status"] == "cancelled"


async def test_a_gone_run_that_recorded_nothing_is_requeued_within_the_bound(
    db: StateDB, gone_identity, runs_root
) -> None:
    now = time.time()
    entry = {"run_id": "20261203T000000-gone05", "started_at": now - 600, **gone_identity}
    queued_id = await _running_request(db, {"runs": [entry]}, expires_at=now - 1)
    failed_id = await _running_request(
        db, {"runs": [entry]}, expires_at=now - 1, attempts=MAX_LEASE_ATTEMPTS
    )

    assert await reap_expired_leases(db, now=now, lease_ttl=TTL) == {"requeued": 1, "failed": 1}

    assert (await _row(db, queued_id))["status"] == "queued"
    assert (await _row(db, failed_id))["status"] == "failed"


async def test_a_run_with_no_process_recorded_is_left_alone_while_it_may_be_starting(
    db: StateDB, runs_root
) -> None:
    now = time.time()
    entry = {"run_id": "20261203T000000-start1", "started_at": now - 5}
    request_id = await _running_request(db, {"runs": [entry]}, expires_at=now - 1)

    assert await reap_expired_leases(db, now=now, lease_ttl=TTL) == {"requeued": 0, "failed": 0}

    row = await _row(db, request_id)
    assert row["status"] == "running"
    assert row["lease_expires_at"] == now + TTL


async def test_a_run_with_no_process_recorded_is_requeued_after_the_grace(
    db: StateDB, runs_root
) -> None:
    now = time.time()
    started = now - task_runs.RUN_RECORD_GRACE_SECONDS - 1
    entry = {"run_id": "20261203T000000-start2", "started_at": started}
    request_id = await _running_request(db, {"runs": [entry]}, expires_at=now - 1)

    assert await reap_expired_leases(db, now=now, lease_ttl=TTL) == {"requeued": 1, "failed": 0}

    assert (await _row(db, request_id))["status"] == "queued"


async def test_a_live_process_named_only_by_run_json_keeps_the_row(
    db: StateDB, live_group, runs_root
) -> None:
    now = time.time()
    run = "20261203T000000-start3"
    _write_run_json(runs_root, run, status="running", request={"id": "x", **_identity(live_group)})
    entry = {"run_id": run, "started_at": now - 600}
    request_id = await _running_request(db, {"runs": [entry]}, expires_at=now - 1)

    await reap_expired_leases(db, now=now, lease_ttl=TTL)

    row = await _row(db, request_id)
    assert row["status"] == "running"
    assert row["lease_expires_at"] == now + TTL


async def test_a_run_json_with_no_process_and_no_end_keeps_the_row_out_of_the_queue(
    db: StateDB, runs_root
) -> None:
    now = time.time()
    run = "20261203T000000-start4"
    _write_run_json(runs_root, run, status="running")
    entry = {"run_id": run, "started_at": now - 600}
    request_id = await _running_request(db, {"runs": [entry]}, expires_at=now - 1)

    assert await reap_expired_leases(db, now=now, lease_ttl=TTL) == {"requeued": 0, "failed": 0}

    row = await _row(db, request_id)
    assert row["status"] == "failed"
    assert row["reason_code"] == RunReasons.FAILED_RECORDED_END


# The end words run.json writers use


@pytest.mark.parametrize("word", sorted(SESSION_TERMINAL_STATUSES))
def test_every_session_terminal_word_maps_to_a_request_status(word: str) -> None:
    end = task_runs.RecordedEnd(word, 100.0)

    status, _code, detail = task_runs.outcome_for_end(end, cancel_requested_at=None)

    if word in ("completed", "failed", "timed_out"):
        assert status == word
    else:
        assert status == "failed"
        assert word in detail


def test_a_recorded_cancel_counts_only_for_a_cancelled_request() -> None:
    end = task_runs.RecordedEnd("cancelled", 100.0)

    assert task_runs.outcome_for_end(end, cancel_requested_at=None)[0] == "failed"
    assert task_runs.outcome_for_end(end, cancel_requested_at=200.0)[0] == "cancelled"
