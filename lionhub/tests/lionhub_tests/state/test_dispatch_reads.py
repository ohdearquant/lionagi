# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import text

from lionagi.ln.concurrency import CancelScope, sleep
from lionhub.orchestration.dispatch import (
    enqueue_dispatch,
    get_dispatch,
    list_dispatches,
    retry_dispatch,
)
from lionhub.state import _dispatch_reads as dispatch_reads
from lionhub.state import db as db_mod
from lionhub.state._dispatch_reads import dispatch_history, dispatch_rows, dispatch_snapshot
from lionhub.state.db import StateDB
from lionhub.state.reasons import DispatchReasons as Reasons
from lionhub.state.transitions import Actor, StateReason, TransitionRequest, transition


@pytest.mark.asyncio
async def test_postgres_dispatch_snapshot_disposes_engine_after_cancellation(monkeypatch):
    target = "postgresql+asyncpg://localhost/dispatch"
    monkeypatch.setattr(
        db_mod, "settings", db_mod.settings.model_copy(update={"LIONAGI_STATE_DB_URL": target})
    )
    connection = SimpleNamespace(exec_driver_sql=AsyncMock())
    disposed = False

    @asynccontextmanager
    async def begin():
        yield connection

    async def dispose():
        nonlocal disposed
        await sleep(0)
        disposed = True

    engine = SimpleNamespace(begin=begin, dispose=dispose)
    monkeypatch.setattr(dispatch_reads, "make_engine", lambda url: engine)

    with CancelScope() as scope:
        async with dispatch_snapshot() as yielded:
            assert yielded is connection
            scope.cancel()
            await sleep(0)
        pytest.fail("dispatch read swallowed cancellation")

    assert scope.cancelled_caught
    assert disposed
    connection.exec_driver_sql.assert_awaited_once_with(
        "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["sqlite", "postgresql"])
async def test_current_dispatch_reason_and_full_history_share_the_native_row(
    backend, tmp_path, request, monkeypatch
):
    target = (
        str(tmp_path / "state.db") if backend == "sqlite" else request.getfixturevalue("pg_url")
    )
    monkeypatch.setattr(
        db_mod, "settings", db_mod.settings.model_copy(update={"LIONAGI_STATE_DB_URL": str(target)})
    )
    async with StateDB() as db:
        key = await enqueue_dispatch(db, kind="probe", deliver_to="test", body={"probe": True})
        for old, new, code in (
            ("pending", "delivering", Reasons.DELIVERING_ATTEMPT),
            ("delivering", "dead_letter", Reasons.DEAD_LETTER_MAX_ATTEMPTS),
        ):
            result = await transition(
                db,
                TransitionRequest(
                    entity_type="dispatch",
                    entity_id=key,
                    from_state=old,
                    to_state=new,
                    reason=StateReason(code=code, metadata={"attempt": 3}),
                    actor=Actor(type="scheduler", id="dispatch-test"),
                    idempotency_key=f"{key}:{new}",
                ),
            )
            assert result.applied
        async with dispatch_snapshot() as reading:
            before = await dispatch_rows(reading, dispatch_id=key)
            assert before[0]["status"] == "dead_letter"
            assert await retry_dispatch(db, key)
            # The detail reader combines a row and its history from the same snapshot.
            prior_history = await dispatch_history(reading, key)
            assert Reasons.PENDING_RETRY_BACKOFF not in {
                entry["reason_code"] for entry in prior_history
            }

        old_shape = await get_dispatch(db, key)
        assert old_shape is not None and "current_reason" not in old_shape
        assert old_shape in await list_dispatches(db, status="pending", limit=50)

        # Give the events deterministic times independently of the host clock.
        async with db._tx() as conn:
            # Another entity may use the same ID. Its newer transition cannot supply this reason.
            await conn.execute(
                text(
                    "INSERT INTO status_transitions (id, entity_type, entity_id, status, reason_code, source, created_at) "
                    "VALUES (:tid, 'session', :id, 'completed', 'run.completed.ok', 'system', 100)"
                ),
                {"tid": f"{key}-unrelated", "id": key},
            )
            await conn.execute(
                text(
                    "UPDATE status_transitions SET created_at=1 WHERE entity_type='dispatch' AND entity_id=:id"
                ),
                {"id": key},
            )
            tied = await dispatch_history(conn, key)
            descending = sorted(tied, key=lambda event: event["id"], reverse=True)
            assert tied == descending
            tied_rows = await dispatch_rows(
                conn, dispatch_id=key, reason=descending[0]["reason_code"]
            )
            assert (
                len(tied_rows) == 1
                and tied_rows[0]["current_reason"] == descending[0]["reason_code"]
            )
            for reason, at in (
                (Reasons.PENDING_ENQUEUED, 0),
                (Reasons.DELIVERING_ATTEMPT, 1),
                (Reasons.DEAD_LETTER_MAX_ATTEMPTS, 2),
                (Reasons.PENDING_RETRY_BACKOFF, 3),
            ):
                await conn.execute(
                    text(
                        "UPDATE status_transitions SET created_at=:at "
                        "WHERE entity_type='dispatch' AND entity_id=:id AND reason_code=:reason"
                    ),
                    {"id": key, "at": at, "reason": reason},
                )

    async def unexpected_schema(*args, **kwargs):
        pytest.fail("a diagnostic read attempted to apply the schema")

    monkeypatch.setattr(StateDB, "_apply_schema", unexpected_schema)
    async with dispatch_snapshot() as conn:
        assert conn is not None
        rows = await dispatch_rows(
            conn, dispatch_id=key, status="pending", reason=Reasons.PENDING_RETRY_BACKOFF
        )
        assert rows == [{**old_shape, "current_reason": Reasons.PENDING_RETRY_BACKOFF}]
        assert (
            await dispatch_rows(conn, dispatch_id=key, reason=Reasons.DEAD_LETTER_MAX_ATTEMPTS)
            == []
        )
        assert await dispatch_rows(conn, dispatch_id=key, status="dead_letter") == []
        history = await dispatch_history(conn, key)
        assert [row["reason_code"] for row in history] == [
            Reasons.PENDING_RETRY_BACKOFF,
            Reasons.DEAD_LETTER_MAX_ATTEMPTS,
            Reasons.DELIVERING_ATTEMPT,
            Reasons.PENDING_ENQUEUED,
        ]
        assert history[1]["metadata"]["attempt"] == 3
