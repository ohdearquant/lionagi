# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""With no archive directory, a session chunk whose transaction lost a lock is retried."""

from __future__ import annotations

import time

import pytest
from sqlalchemy.exc import DBAPIError

from lionhub.orchestration.scheduler import db_maintenance as maint
from lionhub.state.db import StateDB

from ._helpers import run_async
from .test_db_maintenance import (
    _make_schedule_run,
    _make_session,
    _patch_db,
    _patch_prune_config,
)
from .test_run_prune_lock_retry import _DriverError, _record


@pytest.fixture(params=["age", "explicit"])
def prune(request):
    async def run(ids) -> int:
        if request.param == "explicit":
            return await maint.prune_terminal_sessions_by_id(ids)
        return (await maint.prune_old_data(keep_days=30, actor="test"))["sessions_pruned"]

    return run


def _setup(tmp_path, monkeypatch, fail, *, runs=0):
    """Two old sessions, and chunks that do their work and then fail, inside the transaction, when
    *fail* names a state for the attempt."""
    db_path = tmp_path / "state.db"
    _patch_db(monkeypatch, db_path)
    _patch_prune_config(monkeypatch, archive_dir=None, chunk_rows=10)
    attempts = {"_prune_session_chunk": 0, "_prune_run_chunk": 0}

    def failing(name, original):
        async def chunk(conn, ids, **kwargs):
            attempts[name] += 1
            result = await original(conn, ids, **kwargs)
            sqlstate = fail(attempts[name])
            if sqlstate is not None:
                raise DBAPIError("SELECT", None, _DriverError(sqlstate))
            return result

        return chunk

    for name in attempts:
        monkeypatch.setattr(maint, name, failing(name, getattr(maint, name)))

    async def seed():
        old = time.time() - 40 * 86400
        async with StateDB(db_path) as db:
            for _ in range(runs):
                await _make_schedule_run(db, status="completed", fired_at=old)
            return [await _make_session(db, status="completed", started_at=old) for _ in range(2)]

    return db_path, attempts, run_async(seed())


async def _session_ids(db_path) -> set[str]:
    async with StateDB(db_path) as db:
        return {row["id"] for row in await db.fetch_all("SELECT id FROM sessions")}


@pytest.mark.parametrize("sqlstate", ["55P03", "40P01", "40001"])
def test_a_session_chunk_that_lost_a_lock_is_retried_with_no_transaction_open(
    tmp_path, monkeypatch, prune, sqlstate
):
    db_path, _, ids = _setup(tmp_path, monkeypatch, lambda n: sqlstate if n < 3 else None)
    events = _record(monkeypatch, db_path)

    assert run_async(prune(ids)) == 2

    first, second = maint._ARCHIVE_RETRY_WAITS
    chunk = ("sessions", 2)
    assert events == [chunk, ("pause", first), chunk, ("pause", second), chunk]
    assert run_async(_session_ids(db_path)) == set()


def test_a_session_chunk_that_keeps_losing_its_locks_stops_the_pass(tmp_path, monkeypatch, prune):
    db_path, attempts, ids = _setup(tmp_path, monkeypatch, lambda n: "55P03", runs=1)
    events = _record(monkeypatch, db_path)

    with pytest.raises(maint.PruneArchiveRetryExhaustedError, match="session chunk 0 after 3"):
        run_async(prune(ids))

    assert [label for label, _ in events] == ["sessions", "pause", "sessions", "pause", "sessions"]
    assert attempts == {"_prune_session_chunk": 3, "_prune_run_chunk": 0}
    assert run_async(_session_ids(db_path)) == set(ids)


def test_a_session_chunk_error_that_is_not_a_lock_conflict_is_not_retried(
    tmp_path, monkeypatch, prune
):
    db_path, attempts, ids = _setup(tmp_path, monkeypatch, lambda n: "23503")

    with pytest.raises(DBAPIError):
        run_async(prune(ids))

    assert attempts["_prune_session_chunk"] == 1
    assert run_async(_session_ids(db_path)) == set(ids)


def test_session_and_run_chunks_of_one_pass_share_the_wait_budget(tmp_path, monkeypatch):
    first, _ = maint._ARCHIVE_RETRY_WAITS
    monkeypatch.setattr(maint, "_ARCHIVE_RETRY_PASS_WAIT_SECONDS", first)
    db_path, _, _ = _setup(tmp_path, monkeypatch, lambda n: "55P03" if n < 2 else None, runs=1)
    events = _record(monkeypatch, db_path)

    result = run_async(maint.prune_old_data(keep_days=30, actor="test"))

    session, run = ("sessions", 2), ("runs", 1)
    assert events == [session, ("pause", first), session, run, run]
    assert (result["sessions_pruned"], result["runs_pruned"]) == (2, 1)
