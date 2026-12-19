# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""A run chunk whose transaction lost a row lock is retried, without the archive it wrote."""

from __future__ import annotations

import time

import pytest
from sqlalchemy.exc import DBAPIError

from lionhub.orchestration.scheduler import db_maintenance as maint
from lionhub.orchestration.scheduler import settings as scheduler_settings
from lionhub.orchestration.scheduler.retention_archive import read_archive_chunk
from lionhub.state.db import StateDB

from ._helpers import run_async
from .test_db_maintenance import (
    _make_schedule_run,
    _patch_db,
    _patch_prune_config,
    _record_chunks_and_pauses,
)


class _DriverError(Exception):
    def __init__(self, sqlstate: str) -> None:
        super().__init__(sqlstate)
        self.sqlstate = sqlstate


def _setup(tmp_path, monkeypatch, fail, *, chunk_rows=10):
    """Two old runs and a chunk that commits its work, then fails when *fail* says so."""
    db_path = tmp_path / "state.db"
    archive_dir = tmp_path / "archive"
    archive_dir.mkdir()
    _patch_db(monkeypatch, db_path)
    _patch_prune_config(monkeypatch, archive_dir=archive_dir, chunk_rows=chunk_rows)
    original = maint._prune_run_chunk
    attempts: list[str] = []

    async def chunk(conn, run_ids, **kwargs):
        attempts.append(kwargs["archive_id"])
        result = await original(conn, run_ids, **kwargs)
        sqlstate = fail(len(attempts))
        if sqlstate is not None:
            # Raised inside the transaction, after the archive was written and the rows deleted.
            raise DBAPIError("SELECT", None, _DriverError(sqlstate))
        return result

    monkeypatch.setattr(maint, "_prune_run_chunk", chunk)

    async def seed():
        async with StateDB(db_path) as db:
            old = time.time() - 40 * 86400
            return [
                await _make_schedule_run(db, status="completed", fired_at=old) for _ in range(2)
            ]

    return db_path, archive_dir, attempts, run_async(seed())


async def _run_ids(db_path) -> set[str]:
    async with StateDB(db_path) as db:
        rows = await db.fetch_all("SELECT id FROM schedule_runs")
    return {row["id"] for row in rows}


@pytest.mark.parametrize("sqlstate", ["55P03", "40P01", "40001"])
def test_a_run_chunk_that_lost_a_lock_is_retried_without_its_archive(
    tmp_path, monkeypatch, sqlstate
):
    db_path, archive_dir, attempts, ids = _setup(
        tmp_path, monkeypatch, lambda attempt: sqlstate if attempt == 1 else None
    )

    result = run_async(maint.prune_old_data(keep_days=30, actor="test"))

    assert result["runs_pruned"] == 2
    assert len(attempts) == 2 and attempts[0] != attempts[1]
    assert [p.name for p in archive_dir.glob("run-*.zip")] == [f"{attempts[1]}.zip"]
    archive = read_archive_chunk(archive_dir / f"{attempts[1]}.zip")
    assert {row["id"] for row in archive["tables"]["schedule_runs"]} == set(ids)
    assert run_async(_run_ids(db_path)) == set()


def _record(monkeypatch, db_path) -> list:
    """Record each run chunk attempt and each wait; a wait taken while the store's write lock
    is held is recorded as ``pause-while-locked``. Waits return at once."""
    monkeypatch.setattr(scheduler_settings, "PRUNE_CHUNK_PAUSE_SECONDS", 0.0, raising=False)
    events: list = []
    _record_chunks_and_pauses(monkeypatch, events, db_path)
    return events


def test_a_retried_run_chunk_waits_with_no_transaction_open(tmp_path, monkeypatch):
    db_path, archive_dir, attempts, ids = _setup(
        tmp_path, monkeypatch, lambda attempt: "55P03" if attempt < 3 else None
    )
    events = _record(monkeypatch, db_path)

    result = run_async(maint.prune_old_data(keep_days=30, actor="test"))

    first, second = maint._ARCHIVE_RETRY_WAITS
    assert events == [("runs", 2), ("pause", first), ("runs", 2), ("pause", second), ("runs", 2)]
    assert result["runs_pruned"] == 2
    assert [p.name for p in archive_dir.glob("run-*.zip")] == [f"{attempts[2]}.zip"]
    assert run_async(_run_ids(db_path)) == set()


def test_a_run_chunk_that_keeps_losing_its_locks_stops_the_pass(tmp_path, monkeypatch):
    db_path, archive_dir, attempts, ids = _setup(tmp_path, monkeypatch, lambda attempt: "55P03")
    events = _record(monkeypatch, db_path)

    with pytest.raises(maint.PruneArchiveRetryExhaustedError, match="3 attempts"):
        run_async(maint.prune_old_data(keep_days=30, actor="test"))

    first, second = maint._ARCHIVE_RETRY_WAITS
    assert events == [("runs", 2), ("pause", first), ("runs", 2), ("pause", second), ("runs", 2)]
    assert len(attempts) == 3
    assert not list(archive_dir.glob("run-*.zip"))
    assert run_async(_run_ids(db_path)) == set(ids)


def test_retry_waits_stop_when_the_pass_budget_is_spent(tmp_path, monkeypatch):
    """Two one-run chunks that each lose their locks twice. The first spends the pass's
    whole wait budget; the second retries without waiting and still prunes its run."""
    first, _ = maint._ARCHIVE_RETRY_WAITS
    monkeypatch.setattr(maint, "_ARCHIVE_RETRY_PASS_WAIT_SECONDS", 2 * first)
    db_path, archive_dir, attempts, ids = _setup(
        tmp_path, monkeypatch, lambda attempt: None if attempt % 3 == 0 else "55P03", chunk_rows=1
    )
    events = _record(monkeypatch, db_path)

    result = run_async(maint.prune_old_data(keep_days=30, actor="test"))

    run = ("runs", 1)
    assert events == [run, ("pause", first), run, ("pause", first), run, run, run, run]
    assert result["runs_pruned"] == 2
    assert run_async(_run_ids(db_path)) == set()


def test_a_run_chunk_error_that_is_not_a_lock_conflict_is_not_retried(tmp_path, monkeypatch):
    db_path, archive_dir, attempts, ids = _setup(tmp_path, monkeypatch, lambda attempt: "23503")

    with pytest.raises(DBAPIError):
        run_async(maint.prune_old_data(keep_days=30, actor="test"))

    assert len(attempts) == 1
    assert run_async(_run_ids(db_path)) == set(ids)


class _PostgresConnection:
    dialect = type("Dialect", (), {"name": "postgresql"})()


@pytest.mark.parametrize("locked", [["run-a"], []])
def test_a_postgres_archive_chunk_locks_its_runs_first_and_keeps_only_the_locked_ids(
    tmp_path, monkeypatch, locked
):
    statements: list[tuple[str, list[str]]] = []

    async def exec_chunked(conn, prefix, ids, *args, **kwargs):
        statements.append((prefix, list(ids)))
        return 0

    async def fetch_chunked(conn, prefix, ids, *args, suffix="", **kwargs):
        statements.append((prefix + suffix, list(ids)))
        return [(rid,) for rid in locked] if suffix == maint._LOCK_BY_ID else []

    monkeypatch.setattr(maint, "_exec_chunked", exec_chunked)
    monkeypatch.setattr(maint, "_fetch_chunked", fetch_chunked)

    result = run_async(
        maint._prune_run_chunk(
            _PostgresConnection(),
            ["run-b", "run-a"],
            run_ph="?",
            retention_sql="1 = 1",
            retention_params=(),
            archive_destination=tmp_path,
            archive_id="run-chunk",
        )
    )

    assert result == (0, 0)
    lock = ("SELECT id FROM schedule_runs WHERE id" + maint._LOCK_BY_ID, ["run-a", "run-b"])
    eligibility = [("SELECT id FROM schedule_runs WHERE 1 = 1 AND id", locked)] if locked else []
    assert statements == [lock, *eligibility]
