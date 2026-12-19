# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Compare run links cleared at commit with the archive named by that commit."""

from __future__ import annotations

import asyncio
import json
import os
import sys

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from lionhub.orchestration.scheduler import db_maintenance as maintenance
from lionhub.orchestration.scheduler import settings
from lionhub.orchestration.scheduler.retention_archive import read_archive_chunk
from lionhub.state.db import StateDB

from .test_terminal_delivery_retention_postgres import _fresh_store

pytestmark = pytest.mark.skipif(
    not os.environ.get("LIONAGI_TEST_PG_URL"), reason="requires an explicit PostgreSQL test URL"
)

_RUN = (
    "INSERT INTO schedule_runs (id, trigger_context, action_kind, action_args, status,"
    " chain_parent_id, fired_at, created_at, updated_at) "
    "VALUES ('child', '{}', 'test', '{}', 'running', 'old', 2, 2, 2)"
)
_DISPATCH = (
    "INSERT INTO dispatch_outbox (id, kind, deliver_to, payload, next_attempt_at,"
    " schedule_run_id, created_at, updated_at) "
    "VALUES ('child', 'test', 'sink', '{}', 2, 'old', 2, 2)"
)


def _record_retry_waits(monkeypatch, on_wait=None) -> list[float]:
    """Record each wait prune takes; with *on_wait*, await it in place of the wait."""
    monkeypatch.setattr(settings, "PRUNE_CHUNK_PAUSE_SECONDS", 0.0)
    waits: list[float] = []
    real_sleep = asyncio.sleep

    async def instead(delay):
        if on_wait is not None:
            await on_wait()
        await real_sleep(0)

    def sleep(delay, *args, **kwargs):
        if sys._getframe(1).f_globals.get("__name__") == maintenance.__name__:
            waits.append(delay)
            return instead(delay)
        return real_sleep(delay, *args, **kwargs)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    return waits


async def _interleave(pruner, writer, sql):
    """Wait for the second transaction to commit, or prove that prune blocked it."""
    blocked = False
    try:
        async with writer.transaction() as other:
            pid = await other.scalar(text("SELECT pg_backend_pid()"))
            assert pid != await pruner.scalar(text("SELECT pg_backend_pid()"))
            assert await other.scalar(text("SHOW transaction_isolation")) == "read committed"
            await other.execute(text("SET LOCAL lock_timeout = '2s'"))
            await other.execute(text("SET LOCAL statement_timeout = '5s'"))
            write = asyncio.create_task(other.execute(text(sql)))
            try:
                while not write.done():
                    if await pruner.scalar(
                        text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))"), {"pid": pid}
                    ):
                        blocked = True
                        break
                    await asyncio.wait({write}, timeout=0.01)
            finally:
                result = await write
            assert result.rowcount == 1
    except DBAPIError as exc:
        if not blocked or getattr(exc.orig, "sqlstate", None) != "55P03":
            raise
        return "blocked by prune"
    return "committed before nullification"


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("table", "link", "insert"),
    [
        pytest.param("schedule_runs", "chain_parent_id", _RUN, id="chain"),
        pytest.param("dispatch_outbox", "schedule_run_id", _DISPATCH, id="dispatch"),
    ],
)
@pytest.mark.parametrize("operation", ["control", "attach", "mutate"])
async def test_run_archive_matches_cleared_links(
    pg_url, tmp_path, monkeypatch, table, link, insert, operation
):
    async with _fresh_store(pg_url, monkeypatch) as (url, _):
        monkeypatch.setattr(settings, "PRUNE_ARCHIVE_DIR", tmp_path)
        async with StateDB(url=url) as writer:
            await writer.execute(
                "INSERT INTO schedule_runs (id, trigger_context, action_kind, action_args,"
                " status, fired_at, created_at) VALUES ('old', '{}', 'test', '{}', 'failed', 1, 1)"
            )
            if operation != "attach":
                await writer.execute(insert)
            select = f"SELECT id, {link}, updated_at FROM {table} WHERE id = 'child'"
            fetch = maintenance._fetch_chunked
            observations = []

            async def barrier(conn, prefix, *args, **kwargs):
                rows = await fetch(conn, prefix, *args, **kwargs)
                if prefix != "SELECT * FROM dispatch_outbox WHERE schedule_run_id":
                    return rows
                # The final child SELECT has returned. Neither NULL update has started.
                assert not observations
                assert await conn.scalar(text("SHOW transaction_isolation")) == "read committed"
                locks = await conn.execute(
                    text(
                        "SELECT c.relname, l.mode FROM pg_locks l JOIN pg_class c ON c.oid = l.relation "
                        "WHERE l.pid = pg_backend_pid() AND l.granted"
                    )
                )
                assert {
                    ("terminal_consumers", "ShareLock"),
                    ("terminal_deliveries", "ShareRowExclusiveLock"),
                } <= {tuple(row) for row in locks}
                outcome = "control"
                if operation != "control":
                    sql = (
                        insert
                        if operation == "attach"
                        else (
                            f"UPDATE {table} SET updated_at = 3 WHERE id = 'child' AND {link} = 'old'"
                        )
                    )
                    outcome = await _interleave(conn, writer, sql)
                before = await writer.fetch_one(select)
                if operation == "attach" and outcome == "blocked by prune":
                    assert before is None
                else:
                    assert before and before[link] == "old"
                    changed = operation == "mutate" and outcome == "committed before nullification"
                    assert before["updated_at"] == (3 if changed else 2)
                observations.append((outcome, before))
                return rows

            monkeypatch.setattr(maintenance, "_fetch_chunked", barrier)
            result = await maintenance.prune_old_data(keep_days=30)
            assert result["runs_pruned"] == 1
            assert await writer.fetch_one("SELECT id FROM schedule_runs WHERE id='old'") is None
            ((outcome, before),) = observations
            after = await writer.fetch_one(select)
            assert after == (None if before is None else {**before, link: None})
            (event,) = await writer.list_admin_events(action="prune")
            details = event["details"]
            if isinstance(details, str):
                details = json.loads(details)
            (archive_id,) = details["archive_ids"]["runs"]
            archive = read_archive_chunk(tmp_path / f"{archive_id}.zip")
            assert archive["archive_id"] == archive_id
            assert [r["id"] for r in archive["tables"]["schedule_runs"]] == ["old"]
            saved = [
                {key: row[key] for key in ("id", link, "updated_at")}
                for row in archive["preimages"].get(table, [])
            ]
            expected = [] if before is None else [before]
            print(f"{table} {operation} {outcome}: cleared={expected} archived={saved}")
            assert saved == expected, "run archive differs from the links cleared at commit"


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("table", "link", "insert"),
    [
        pytest.param("schedule_runs", "chain_parent_id", _RUN, id="chain"),
        pytest.param("dispatch_outbox", "schedule_run_id", _DISPATCH, id="dispatch"),
    ],
)
async def test_a_held_child_row_fails_the_run_chunk_instead_of_holding_it(
    pg_url, tmp_path, monkeypatch, table, link, insert
):
    """Prune holds the delivery locks while it reads child preimages. A child row another
    transaction holds fails the chunk at once, and the chunk is retried, instead of
    leaving prune waiting behind that transaction with the delivery locks held. A row held
    through every retry wait ends the pass with no archive left."""
    async with _fresh_store(pg_url, monkeypatch) as (url, _):
        monkeypatch.setattr(settings, "PRUNE_ARCHIVE_DIR", tmp_path)
        waits = _record_retry_waits(monkeypatch)
        async with StateDB(url=url) as writer:
            await writer.execute(
                "INSERT INTO schedule_runs (id, trigger_context, action_kind, action_args,"
                " status, fired_at, created_at) VALUES ('old', '{}', 'test', '{}', 'failed', 1, 1)"
            )
            await writer.execute(insert)
            select = f"SELECT id, {link}, updated_at FROM {table} WHERE id = 'child'"
            async with writer.transaction() as holder:
                await holder.execute(text(f"SELECT id FROM {table} WHERE id = 'child' FOR UPDATE"))
                with pytest.raises(maintenance.PruneArchiveRetryExhaustedError, match="3 attempts"):
                    await asyncio.wait_for(maintenance.prune_old_data(keep_days=30), timeout=20)
                assert waits == list(maintenance._ARCHIVE_RETRY_WAITS)
                assert await writer.fetch_one("SELECT id FROM schedule_runs WHERE id='old'")
                assert not list(tmp_path.glob("run-*.zip"))
            waits.clear()
            before = await writer.fetch_one(select)
            assert before and before[link] == "old"

            result = await maintenance.prune_old_data(keep_days=30)
            assert result["runs_pruned"] == 1
            assert waits == []
            assert await writer.fetch_one(select) == {**before, link: None}
            (archive_path,) = tmp_path.glob("run-*.zip")
            archive = read_archive_chunk(archive_path)
            saved = [
                {key: row[key] for key in ("id", link, "updated_at")}
                for row in archive["preimages"][table]
            ]
            assert saved == [before]


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("table", "link", "insert"),
    [
        pytest.param("schedule_runs", "chain_parent_id", _RUN, id="chain"),
        pytest.param("dispatch_outbox", "schedule_run_id", _DISPATCH, id="dispatch"),
    ],
)
async def test_a_child_row_released_during_a_retry_wait_is_pruned_in_the_same_pass(
    pg_url, tmp_path, monkeypatch, table, link, insert
):
    """The holder commits while prune waits after its first failed attempt, so the next
    attempt locks the row and the run is pruned and archived without another pass."""
    async with _fresh_store(pg_url, monkeypatch) as (url, _):
        monkeypatch.setattr(settings, "PRUNE_ARCHIVE_DIR", tmp_path)
        async with StateDB(url=url) as writer:
            await writer.execute(
                "INSERT INTO schedule_runs (id, trigger_context, action_kind, action_args,"
                " status, fired_at, created_at) VALUES ('old', '{}', 'test', '{}', 'failed', 1, 1)"
            )
            await writer.execute(insert)
            select = f"SELECT id, {link}, updated_at FROM {table} WHERE id = 'child'"
            before = await writer.fetch_one(select)
            assert before and before[link] == "old"

            held = asyncio.Event()
            release = asyncio.Event()

            async def hold():
                async with writer.transaction() as holder:
                    await holder.execute(
                        text(f"SELECT id FROM {table} WHERE id = 'child' FOR UPDATE")
                    )
                    held.set()
                    await release.wait()

            holding = asyncio.create_task(hold())

            async def let_go():
                release.set()
                await holding

            waits = _record_retry_waits(monkeypatch, on_wait=let_go)
            await held.wait()
            result = await asyncio.wait_for(maintenance.prune_old_data(keep_days=30), timeout=20)

            assert waits == [maintenance._ARCHIVE_RETRY_WAITS[0]]
            assert result["runs_pruned"] == 1
            assert await writer.fetch_one("SELECT id FROM schedule_runs WHERE id='old'") is None
            assert await writer.fetch_one(select) == {**before, link: None}
            (archive_path,) = tmp_path.glob("run-*.zip")
            archive = read_archive_chunk(archive_path)
            saved = [
                {key: row[key] for key in ("id", link, "updated_at")}
                for row in archive["preimages"][table]
            ]
            assert saved == [before]
