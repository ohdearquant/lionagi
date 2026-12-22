# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Prune keeps the entity chain for each outstanding terminal callback."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from types import ModuleType

import pytest

from lionhub.orchestration.scheduler import db_maintenance as maintenance
from lionhub.orchestration.scheduler import settings
from lionhub.orchestration.scheduler import terminal_reconciliation as terminal
from lionhub.serve.cli.state import _prune, add_state_subparser, run_state
from lionhub.state.db import StateDB
from lionhub.state.lifecycle import deliveries
from lionhub.state.lifecycle.callbacks import TerminalCallbackRegistry
from lionhub.state.lifecycle.deliveries import (
    reconcile_unacknowledged,
    register_consumer,
    retire_consumer,
)

from ._patient_prune import let_prune_wait

ROOTS = ["direct", "play-root", "inv-root", "run-root", "free"]


async def _seed(db):
    db._lifecycle_service()._terminal_callbacks = TerminalCallbackRegistry()
    for invocation in ("inv", "run-inv"):
        await db.create_invocation({"id": invocation, "skill": "test", "started_at": 1})
    for sid in ROOTS:
        await db.create_progression(sid)
        await db.create_session(
            {
                "id": sid,
                "progression_id": sid,
                "project": "test",
                "status": "running" if sid == "direct" else "completed",
                "invocation_id": {"inv-root": "inv", "run-root": "run-inv"}.get(sid),
                "updated_at": 1,
            }
        )
    await db.create_show({"id": "show", "topic": "test", "show_dir": "test"})
    await db.create_play(
        {"id": "play", "name": "test", "show_id": "show", "session_id": "play-root"}
    )
    for run in ("linked-run", "free-run"):
        await db.create_schedule_run(
            {
                "id": run,
                "schedule_id": None,
                "invocation_id": "run-inv" if run == "linked-run" else None,
                "trigger_context": {},
                "action_kind": "test",
                "action_args": {},
                "fired_at": 1,
                "status": "running" if run == "linked-run" else "completed",
            }
        )
    await register_consumer(db, terminal.CONSUMER_NAME, start="now")
    for kind, ident, status in (
        ("session", "direct", "completed"),
        ("play", "play", "merged"),
        ("invocation", "inv", "failed"),
        ("schedule_run", "linked-run", "failed"),
    ):
        assert await db.update_status(
            kind,
            ident,
            new_status=status,
            reason_code="run.failed.exception" if status == "failed" else "run.completed.ok",
        )
    await db.execute("UPDATE sessions SET updated_at=1")
    facts = await reconcile_unacknowledged(db, terminal.CONSUMER_NAME)
    assert {r["entity_type"] for r in facts} == {"session", "play", "invocation", "schedule_run"}
    return {r["transition_id"] for r in facts}


@pytest.mark.parametrize("entry", ["cli", "age", "explicit"])
async def test_prune_preserves_active_delivery_roots_and_replays_actual_callback(
    entry, prune_store, tmp_path, monkeypatch, caplog, capsys
):
    monkeypatch.setattr(settings, "PRUNE_ARCHIVE_DIR", None)
    monkeypatch.setattr(settings, "PRUNE_CHUNK_ROWS", 2)
    monkeypatch.setattr(settings, "PRUNE_CHUNK_PAUSE_SECONDS", 0)
    callbacks = []
    adapter = ModuleType("retention_test_adapter")

    def handle(envelope):
        callbacks.append(envelope.event_id)
        return True

    adapter.handle = handle
    monkeypatch.setitem(sys.modules, adapter.__name__, adapter)
    (tmp_path / ".lionagi").mkdir(exist_ok=True)
    (tmp_path / ".lionagi/settings.yaml").write_text(
        "notify:\n  on_terminal:\n    enabled: true\n    adapter:\n      kind: python\n      ref: retention_test_adapter:handle\n"
    )
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LIONAGI_HOME", str(tmp_path / ".lionagi"))
    monkeypatch.setattr(settings, "TERMINAL_RECONCILE_ENABLED", True)
    monkeypatch.setattr(settings, "TERMINAL_RECONCILE_BUDGET_SECONDS", 5.0)
    monkeypatch.setattr(terminal, "_reconciler", None)
    monkeypatch.setattr(terminal, "_reconciler_url", None)
    async with StateDB() as db:
        events = await _seed(db)
    if entry == "cli":
        parser = argparse.ArgumentParser()
        add_state_subparser(parser.add_subparsers(dest="command"))
        args = parser.parse_args(
            ["state", "prune", "--keep-days", "1", "--keep-n", "0", "--dry-run"]
        )
        assert await asyncio.to_thread(run_state, args) == 0
        preview = capsys.readouterr().out
        assert "5 (expected 5)" in preview
        args.dry_run = False
        assert await asyncio.to_thread(run_state, args) == 0
        applied = capsys.readouterr().out
        for report in (preview, applied):
            assert "skipped 4 session(s)" in report
            assert "plays: 1" in report
            assert "4 session(s) with owed terminal deliveries" in report
        assert "deleted 1 session(s)" in applied and "4 (expected 4)" in applied
    elif entry == "age":
        result = await maintenance.prune_old_data(keep_days=1)
        assert result["sessions_pruned"] == result["runs_pruned"] == 1
        async with StateDB() as db:
            details = (await db.list_admin_events(action="prune"))[0]["details"]
            if isinstance(details, str):
                details = json.loads(details)
            assert details["sessions_retained_for_delivery"] == 4
            assert details["runs_retained_for_delivery"] == 1
    else:
        assert await maintenance.prune_terminal_sessions_by_id(ROOTS) == 1
    async with StateDB() as db:
        assert {r["id"] for r in await db.fetch_all("SELECT id FROM sessions")} == set(ROOTS) - {
            "free"
        }
        assert (await db.get_play("play"))["session_id"] == "play-root"
        assert (await db.get_schedule_run("linked-run"))["invocation_id"] == "run-inv"
        assert {
            r["transition_id"] for r in await reconcile_unacknowledged(db, terminal.CONSUMER_NAME)
        } == events
    with caplog.at_level(logging.INFO, logger=terminal.logger.name):
        assert await terminal.run_terminal_reconciliation() == len(events)
    assert sorted(callbacks) == sorted(events)
    async with StateDB() as db:
        assert await reconcile_unacknowledged(db, terminal.CONSUMER_NAME) == []
    summary = next(
        record.args
        for record in caplog.records
        if record.msg == "Terminal notification reconciliation: %s"
    )
    assert summary["context_no_session"] == 0
    if entry == "cli":
        settled = await _prune(keep_days=1, keep_n=0, dry_run=False)
        assert settled == {
            "sessions": 3,
            "branches": 0,
            "messages": 0,
            "skipped_sessions": 1,
            "skipped_by_reference": {"plays": 1},
        }
    elif entry == "age":
        settled = await maintenance.prune_old_data(keep_days=1)
        assert (settled["sessions_pruned"], settled["runs_pruned"]) == (4, 1)
    else:
        assert await maintenance.prune_terminal_sessions_by_id(ROOTS) == 4


@pytest.mark.parametrize("entry", ["cli", "age", "explicit"])
async def test_retired_consumer_releases_run_and_linked_session_retention(
    prune_store, monkeypatch, entry
):
    monkeypatch.setattr(settings, "PRUNE_ARCHIVE_DIR", None)
    monkeypatch.setattr(settings, "PRUNE_CHUNK_PAUSE_SECONDS", 0)
    async with StateDB() as db:
        await _seed(db)
        await retire_consumer(db, terminal.CONSUMER_NAME)
        await register_consumer(db, "baselined", start="now")
    if entry == "cli":
        result = await _prune(keep_days=1, keep_n=0, dry_run=False)
        assert "sessions_retained_for_delivery" not in result
        assert result["skipped_by_reference"] == {"plays": 1}
        assert result["sessions"] == 4
    elif entry == "age":
        result = await maintenance.prune_old_data(keep_days=1)
        assert (result["sessions_pruned"], result["runs_pruned"]) == (5, 2)
    else:
        assert await maintenance.prune_terminal_sessions_by_id(ROOTS) == 5


@pytest.mark.parametrize("entry", ["cli", "age", "explicit"])
@pytest.mark.parametrize("enrolling", [False, True], ids=["transition", "enrollment"])
async def test_linked_terminal_writer_committing_during_prune_retains_its_session(
    prune_store, entry, monkeypatch, enrolling
):
    from contextlib import asynccontextmanager

    from sqlalchemy import event, text

    from lionhub.state import db as db_mod

    let_prune_wait(monkeypatch)
    monkeypatch.setattr(settings, "PRUNE_ARCHIVE_DIR", None)
    monkeypatch.setattr(settings, "PRUNE_CHUNK_PAUSE_SECONDS", 0)
    async with StateDB() as producer, StateDB() as pruner, StateDB() as observer:
        producer._lifecycle_service()._terminal_callbacks = TerminalCallbackRegistry()
        await producer.create_invocation({"id": "inv", "skill": "test", "started_at": 1})
        await producer.create_progression("sid")
        await producer.create_session(
            {
                "id": "sid",
                "progression_id": "sid",
                "invocation_id": "inv",
                "status": "completed",
                "updated_at": 1,
            }
        )

        async def transition():
            return await producer.update_status(
                "invocation", "inv", new_status="failed", reason_code="run.failed.exception"
            )

        if enrolling:
            assert await transition()
        else:
            await register_consumer(producer, "watcher", start="now")

        class OpenPruneStore(StateDB):
            async def __aenter__(self):
                return pruner

            async def __aexit__(self, *_exc):
                pass

        monkeypatch.setattr(db_mod, "StateDB", OpenPruneStore)
        monkeypatch.setattr(maintenance, "StateDB", OpenPruneStore)
        written, release, began = asyncio.Event(), asyncio.Event(), asyncio.Event()
        before_commit = deliveries._registration_transaction if enrolling else producer._tx
        writer_pid = None

        @asynccontextmanager
        async def paused_producer(*args):
            nonlocal writer_pid
            async with before_commit(*args) as conn:
                yield conn
                if producer.dialect == "postgresql":
                    writer_pid = (await conn.execute(text("SELECT pg_backend_pid()"))).scalar_one()
                written.set()
                await asyncio.wait_for(release.wait(), 10)

        if enrolling:
            monkeypatch.setattr(deliveries, "_registration_transaction", paused_producer)
        else:
            monkeypatch.setattr(producer, "_tx", paused_producer)

        def observe_begin(_conn, _cursor, sql, *_args):
            if sql == "BEGIN IMMEDIATE":
                began.set()

        event.listen(pruner._engine.sync_engine, "before_cursor_execute", observe_begin)
        writer = asyncio.create_task(
            register_consumer(producer, "watcher", start="all") if enrolling else transition()
        )
        prune = None
        try:
            await asyncio.wait_for(written.wait(), 5)
            if entry == "cli":
                work = _prune(keep_days=1, keep_n=0, dry_run=False)
            elif entry == "age":
                work = maintenance.prune_old_data(keep_days=1)
            else:
                work = maintenance.prune_terminal_sessions_by_id(["sid"])
            prune = asyncio.create_task(work)
            if producer.dialect == "postgresql":
                async with asyncio.timeout(5):
                    while not (
                        await observer.fetch_one(
                            "SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE wait_event_type='Lock'"
                            " AND (query LIKE '%FROM invocations WHERE id IN%'"
                            " OR query LIKE 'LOCK TABLE terminal_consumers%')"
                            " AND :writer = ANY(pg_blocking_pids(pid))) AS blocked",
                            {"writer": writer_pid},
                        )
                    )["blocked"]:
                        await asyncio.sleep(0.01)
            else:
                await asyncio.wait_for(began.wait(), 5)
                assert not prune.done()
            release.set()
            assert await asyncio.wait_for(writer, 5)
            await asyncio.wait_for(prune, 5)
        finally:
            release.set()
            await asyncio.gather(
                *(t for t in (writer, prune) if t is not None), return_exceptions=True
            )
            event.remove(pruner._engine.sync_engine, "before_cursor_execute", observe_begin)
        assert await observer.get_session("sid")
        owed = await reconcile_unacknowledged(observer, "watcher")
        assert [(r["entity_type"], r["entity_id"]) for r in owed] == [("invocation", "inv")]


def _fail_delivery_read(monkeypatch, *, archive_dir=None):
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import AsyncConnection

    reads = []
    execute = AsyncConnection.execute

    async def checked(conn, statement, *args, **kwargs):
        sql = str(statement)
        if "FROM status_transitions st" in sql and "FROM terminal_consumers" in sql:
            reads.append(len(list(archive_dir.glob("*.zip"))) if archive_dir else 0)
            if archive_dir is None or len(reads) == 2:
                # Use a failing statement so PostgreSQL also requires a rollback.
                return await execute(conn, text("SELECT missing_column FROM status_transitions"))
        return await execute(conn, statement, *args, **kwargs)

    monkeypatch.setattr(AsyncConnection, "execute", checked)
    return reads


@pytest.mark.parametrize("entry", ["cli", "age", "explicit"])
async def test_unreadable_delivery_state_holds_the_whole_selection(
    entry, prune_store, monkeypatch, caplog
):
    monkeypatch.setattr(settings, "PRUNE_ARCHIVE_DIR", None)
    monkeypatch.setattr(settings, "PRUNE_CHUNK_PAUSE_SECONDS", 0)
    async with StateDB() as db:
        events = await _seed(db)

    _fail_delivery_read(monkeypatch)
    if entry == "cli":
        for dry_run in (True, False):
            counts = await _prune(keep_days=1, keep_n=0, dry_run=dry_run)
            assert counts["sessions"] == 0
            assert counts["sessions_with_unverified_delivery"] == counts["skipped_sessions"] == 5
    elif entry == "explicit":
        assert await maintenance.prune_terminal_sessions_by_id(ROOTS) == 0
    else:
        result = await maintenance.prune_old_data(keep_days=1)
        assert result["sessions_pruned"] == result["runs_pruned"] == 0
        async with StateDB() as db:
            details = (await db.list_admin_events(action="prune"))[0]["details"]
            if isinstance(details, str):
                details = json.loads(details)
            assert details["sessions_with_unverified_delivery"] == 5
            assert details["runs_with_unverified_delivery"] == 2
    assert "terminal delivery state could not be read" in caplog.text
    async with StateDB() as db:
        assert {r["id"] for r in await db.fetch_all("SELECT id FROM sessions")} == set(ROOTS)
        assert await db.get_schedule_run("free-run")
        assert {
            r["transition_id"] for r in await reconcile_unacknowledged(db, terminal.CONSUMER_NAME)
        } == events


@pytest.mark.parametrize("prune_store", ["postgresql"], indirect=True)
async def test_postgresql_unreadable_final_check_discards_unconfirmed_archive(
    prune_store, tmp_path, monkeypatch
):
    monkeypatch.setattr(settings, "PRUNE_ARCHIVE_DIR", tmp_path)
    async with StateDB() as db:
        await _seed(db)
        reads = _fail_delivery_read(monkeypatch, archive_dir=tmp_path)
        assert await maintenance.prune_terminal_sessions_by_id(["free"]) == 0
        assert reads == [0, 1]
        assert await db.get_session("free")
        assert not list(tmp_path.glob("*.zip"))


@pytest.mark.parametrize("prune_store", ["postgresql"], indirect=True)
async def test_postgresql_linked_debt_during_archive_discards_zip(
    prune_store, tmp_path, monkeypatch
):
    monkeypatch.setattr(settings, "PRUNE_ARCHIVE_DIR", tmp_path)
    async with StateDB() as writer:
        writer._lifecycle_service()._terminal_callbacks = TerminalCallbackRegistry()
        await writer.create_invocation({"id": "inv", "skill": "test", "started_at": 1})
        await writer.create_progression("sid")
        await writer.create_session(
            {
                "id": "sid",
                "progression_id": "sid",
                "invocation_id": "inv",
                "status": "completed",
                "updated_at": 1,
            }
        )
        await register_consumer(writer, "watcher", start="now")
        lock = maintenance._locked_cli_worker_prune_candidates
        changed = False

        async def commit_after_zip(*args, **kwargs):
            nonlocal changed
            if not changed:
                assert len(list(tmp_path.glob("*.zip"))) == 1
                changed = await writer.update_status(
                    "invocation", "inv", new_status="failed", reason_code="run.failed.exception"
                )
            return await lock(*args, **kwargs)

        monkeypatch.setattr(maintenance, "_locked_cli_worker_prune_candidates", commit_after_zip)
        assert await maintenance.prune_terminal_sessions_by_id(["sid"]) == 0
        assert changed and not list(tmp_path.glob("*.zip"))
        assert await writer.get_session("sid")
        assert len(await reconcile_unacknowledged(writer, "watcher")) == 1
