# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Keys written inside a JSON column by the UPDATE itself.

Two writers that set different keys of a row's ``trigger_context`` both keep
theirs, whichever lands first, and ``trigger_context`` is a patch field of a
schedule-run transition and never a guard.
"""

from __future__ import annotations

import json

import pytest
from sqlalchemy import text

from lionhub.serve.daemon.services.task_applications import TaskApplication, submit_task
from lionhub.state.db import StateDB
from lionhub.state.json_keys import append_sql, set_paths_sql
from lionhub.state.transitions import Actor, StateReason, TransitionRequest, transition
from tests._state_db_fixtures import db as db


async def _request(db: StateDB) -> str:
    return await submit_task(
        db, TaskApplication(action_kind="agent", args={}, execution_target="host")
    )


async def _context(db: StateDB, run_id: str) -> dict:
    row = await db.fetch_one("SELECT trigger_context FROM schedule_runs WHERE id = ?", (run_id,))
    value = row["trigger_context"]
    return json.loads(value) if isinstance(value, str) else dict(value)


async def _update(db: StateDB, run_id: str, built: tuple[str, dict]) -> None:
    expr, params = built
    async with db._tx() as conn:
        await conn.execute(
            text(f"UPDATE schedule_runs SET trigger_context = {expr} WHERE id = :row_id"),
            {**params, "row_id": run_id},
        )


async def _claim(db: StateDB, run_id: str) -> None:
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
        patch={"leased_by": "w1", "lease_expires_at": 1000.0, "lease_attempts": 1},
    )
    assert result.applied is True


async def _cancel_patch(db: StateDB, run_id: str, at: float) -> None:
    result = await transition(
        db,
        TransitionRequest(
            entity_type="schedule_run",
            entity_id=run_id,
            from_state="running",
            to_state="running",
            reason=StateReason(code="run.started.ok", summary="cancel requested"),
            actor=Actor(type="system", id="canceller"),
            idempotency_key=f"cancel:{run_id}",
        ),
        guard={"leased_by": "w1", "lease_expires_at": 1000.0},
        patch={
            "leased_by": "canceller",
            "lease_expires_at": 2000.0,
            "trigger_context": {"cancel_requested_at": at},
        },
    )
    assert result.applied is True


async def test_append_creates_the_array_and_adds_in_order(db: StateDB) -> None:
    run_id = await _request(db)

    await _update(
        db, run_id, append_sql(db.dialect, "trigger_context", ("runs",), {"n": 1}, prefix="a")
    )
    await _update(
        db, run_id, append_sql(db.dialect, "trigger_context", ("runs",), {"n": 2}, prefix="a")
    )

    assert (await _context(db, run_id))["runs"] == [{"n": 1}, {"n": 2}]


async def test_set_paths_writes_nested_keys_and_keeps_siblings(db: StateDB) -> None:
    run_id = await _request(db)
    await _update(
        db,
        run_id,
        append_sql(db.dialect, "trigger_context", ("runs",), {"run_id": "r1"}, prefix="a"),
    )

    await _update(
        db,
        run_id,
        set_paths_sql(
            db.dialect,
            "trigger_context",
            {("runs", 0, "pid"): 4242, ("runs", 0, "pid_host"): "h", ("note",): "x y"},
            prefix="s",
        ),
    )

    context = await _context(db, run_id)
    assert context["runs"] == [{"run_id": "r1", "pid": 4242, "pid_host": "h"}]
    assert context["note"] == "x y"


@pytest.mark.parametrize(
    "path",
    [(), (0,), ("runs", -1), ("a'b",), ("runs", True), ("runs", 1.5)],
)
def test_a_path_outside_plain_keys_and_indexes_is_refused(path) -> None:
    with pytest.raises(ValueError):
        set_paths_sql("sqlite", "trigger_context", {path: 1}, prefix="p")


async def test_a_cancel_between_the_entry_and_its_process_keeps_both(db: StateDB) -> None:
    """The run entry is appended, a cancel then sets its own key through a
    transition, and the process identity is written into the entry last.
    Neither write puts back what the other replaced."""
    run_id = await _request(db)
    await _claim(db, run_id)
    await _update(
        db,
        run_id,
        append_sql(db.dialect, "trigger_context", ("runs",), {"run_id": "r1"}, prefix="a"),
    )

    await _cancel_patch(db, run_id, 1500.0)
    await _update(
        db,
        run_id,
        set_paths_sql(db.dialect, "trigger_context", {("runs", 0, "pid"): 4242}, prefix="s"),
    )

    context = await _context(db, run_id)
    assert context["cancel_requested_at"] == 1500.0
    assert context["runs"] == [{"run_id": "r1", "pid": 4242}]


async def test_a_trigger_context_patch_keeps_keys_it_does_not_name(db: StateDB) -> None:
    run_id = await _request(db)
    await _claim(db, run_id)
    await _update(
        db,
        run_id,
        append_sql(db.dialect, "trigger_context", ("runs",), {"run_id": "r1"}, prefix="a"),
    )

    await _cancel_patch(db, run_id, 1500.0)

    context = await _context(db, run_id)
    assert context == {"runs": [{"run_id": "r1"}], "cancel_requested_at": 1500.0}


async def test_trigger_context_is_never_a_guard(db: StateDB) -> None:
    run_id = await _request(db)
    await _claim(db, run_id)

    with pytest.raises(ValueError, match="trigger_context"):
        await transition(
            db,
            TransitionRequest(
                entity_type="schedule_run",
                entity_id=run_id,
                from_state="running",
                to_state="running",
                reason=StateReason(code="run.started.ok"),
                actor=Actor(type="system", id="canceller"),
                idempotency_key=f"guard:{run_id}",
            ),
            guard={"trigger_context": {}},
            patch={"trigger_context": {"cancel_requested_at": 1.0}},
        )


@pytest.mark.parametrize("value", [{}, ["x"], "text", None])
async def test_a_trigger_context_patch_must_be_a_non_empty_mapping(db: StateDB, value) -> None:
    run_id = await _request(db)
    await _claim(db, run_id)

    with pytest.raises(ValueError, match="trigger_context"):
        await transition(
            db,
            TransitionRequest(
                entity_type="schedule_run",
                entity_id=run_id,
                from_state="running",
                to_state="running",
                reason=StateReason(code="run.started.ok"),
                actor=Actor(type="system", id="canceller"),
                idempotency_key=f"patch:{run_id}",
            ),
            guard={"leased_by": "w1", "lease_expires_at": 1000.0},
            patch={"trigger_context": value},
        )
    assert await _context(db, run_id) == {}
