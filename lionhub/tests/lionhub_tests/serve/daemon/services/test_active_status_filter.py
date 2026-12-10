# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""The 'active' status filter selects in-flight runs and invocations in SQL,
before the page limit, so a store whose newest rows are all finished still
returns every active entity across its pages."""

from __future__ import annotations

import base64
import time
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from lionagi._errors import ValidationError

pytest.importorskip("fastapi", reason="studio extra not installed")

import lionhub.orchestration.scheduler.liveness as liveness_mod  # noqa: E402
from lionhub.serve.daemon.services import invocations as invocations_svc  # noqa: E402
from lionhub.serve.daemon.services import runs as runs_svc  # noqa: E402
from lionhub.state import db as db_module  # noqa: E402
from lionhub.state.db import (  # noqa: E402
    ACTIVE_INVOCATION_STATUSES,
    ACTIVE_SESSION_STATUSES,
    INVOCATION_TERMINAL_STATUSES,
    SESSION_TERMINAL_STATUSES,
    StateDB,
)

ACTIVE_ROWS = 250
FINISHED_ROWS = 300
PAGE = 200


@pytest_asyncio.fixture
async def store(tmp_path, monkeypatch):
    """300 finished runs and invocations, every one newer than 250 active ones.

    Finished rows cycle through every terminal status, so a filter that let
    any of them through would show up in the totals.
    """
    path = tmp_path / "state.db"
    monkeypatch.setattr(db_module, "DEFAULT_DB_PATH", path)
    monkeypatch.setattr(
        db_module, "settings", db_module.settings.model_copy(update={"LIONAGI_STATE_DB_URL": None})
    )
    # Active rows carry no process identity; keep the liveness probe off the
    # real process table so the test reads only the store.
    monkeypatch.setattr(liveness_mod, "cached_ps_snapshot", AsyncMock(return_value=""))

    session_terminals = sorted(SESSION_TERMINAL_STATUSES)
    session_actives = sorted(ACTIVE_SESSION_STATUSES)
    invocation_terminals = sorted(INVOCATION_TERMINAL_STATUSES)
    invocation_actives = sorted(ACTIVE_INVOCATION_STATUSES)
    newest = time.time()
    active_runs: set[str] = set()
    active_invocations: set[str] = set()
    async with StateDB(path) as db:
        await db.create_progression("progression")
        for i in range(FINISHED_ROWS + ACTIVE_ROWS):
            finished = i < FINISHED_ROWS
            stamp = newest - i
            run_id = f"run-{i:04d}"
            invocation_id = f"inv-{i:04d}"
            if finished:
                run_status = session_terminals[i % len(session_terminals)]
                invocation_status = invocation_terminals[i % len(invocation_terminals)]
            else:
                run_status = session_actives[i % len(session_actives)]
                invocation_status = invocation_actives[i % len(invocation_actives)]
                active_runs.add(run_id)
                active_invocations.add(invocation_id)
            await db.create_session(
                {
                    "id": run_id,
                    "progression_id": "progression",
                    "status": run_status,
                    "name": run_id,
                    "updated_at": stamp,
                }
            )
            await db.execute(
                "INSERT INTO invocations (id, skill, status, created_at, started_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (invocation_id, "test:skill", invocation_status, stamp, stamp, stamp),
            )
    return active_runs, active_invocations


def _run_query(**kwargs):
    return runs_svc._RunListQuery(**kwargs)


async def _invocation_page(*, status: str | None, offset: int, include_usage: bool = False):
    return await invocations_svc.list_invocations_route(
        skill=None,
        plugin=None,
        status=status,
        limit=PAGE,
        offset=offset,
        include_usage=include_usage,
    )


def test_active_set_is_the_non_terminal_statuses():
    assert ACTIVE_SESSION_STATUSES
    assert ACTIVE_INVOCATION_STATUSES
    assert not ACTIVE_SESSION_STATUSES & SESSION_TERMINAL_STATUSES
    assert not ACTIVE_INVOCATION_STATUSES & INVOCATION_TERMINAL_STATUSES


async def test_unfiltered_run_page_is_all_finished(store):
    """The control: without the filter the capped first page never reaches an
    active run, which is the gap the filter closes."""
    active_runs, _ = store
    body = await runs_svc.list_runs_route(query=_run_query(per_page=PAGE, page=1))
    assert len(body["runs"]) == PAGE
    assert not {row["id"] for row in body["runs"]} & active_runs
    assert body["active_only"] is False


async def test_active_run_filter_reaches_every_active_run(store):
    active_runs, _ = store
    first = await runs_svc.list_runs_route(
        query=_run_query(status=["active"], per_page=PAGE, page=1)
    )
    second = await runs_svc.list_runs_route(
        query=_run_query(status=["active"], per_page=PAGE, page=2)
    )

    assert first["active_only"] is True
    assert second["active_only"] is True
    assert first["total"] == ACTIVE_ROWS
    assert first["has_next"] is True
    assert second["has_next"] is False
    assert len(first["runs"]) == PAGE
    assert len(second["runs"]) == ACTIVE_ROWS - PAGE
    seen = [row["id"] for row in first["runs"] + second["runs"]]
    assert len(seen) == len(set(seen))
    assert set(seen) == active_runs


async def test_active_run_filter_combines_with_other_statuses(store):
    active_runs, _ = store
    body = await runs_svc.list_runs_route(
        query=_run_query(status=["active", "failed"], per_page=PAGE, page=1)
    )
    failed = sum(
        1
        for i in range(FINISHED_ROWS)
        if sorted(SESSION_TERMINAL_STATUSES)[i % len(SESSION_TERMINAL_STATUSES)] == "failed"
    )
    assert body["total"] == ACTIVE_ROWS + failed
    # The page is newest first, so the failed rows lead it and the active ones follow.
    assert {row["status"] for row in body["runs"]} == {"failed"} | ACTIVE_SESSION_STATUSES
    assert body["active_only"] is True
    assert active_runs.issuperset(row["id"] for row in body["runs"] if row["status"] != "failed")


async def test_unfiltered_invocation_page_is_all_finished(store):
    _, active_invocations = store
    body = await _invocation_page(status=None, offset=0)
    assert len(body["invocations"]) == PAGE
    assert not {row["id"] for row in body["invocations"]} & active_invocations
    assert body["active_only"] is False


async def test_active_invocation_filter_reaches_every_active_invocation(store):
    _, active_invocations = store
    first = await _invocation_page(status="active", offset=0)
    second = await _invocation_page(status="active", offset=PAGE)

    assert first["active_only"] is True
    assert first["total"] == ACTIVE_ROWS
    assert second["total"] == ACTIVE_ROWS
    assert first["has_next"] is True
    assert second["has_next"] is False
    assert len(first["invocations"]) == PAGE
    assert len(second["invocations"]) == ACTIVE_ROWS - PAGE
    seen = [row["id"] for row in first["invocations"] + second["invocations"]]
    assert len(seen) == len(set(seen))
    assert set(seen) == active_invocations


async def test_active_invocation_filter_scopes_the_usage_totals(store):
    body = await _invocation_page(status="active", offset=0, include_usage=True)
    assert body["total"] == ACTIVE_ROWS
    # completed_total ignores the page's own status filter by contract.
    assert body["completed_total"] == sum(
        1
        for i in range(FINISHED_ROWS)
        if sorted(INVOCATION_TERMINAL_STATUSES)[i % len(INVOCATION_TERMINAL_STATUSES)]
        == "completed"
    )
    assert body["finished_total"] == FINISHED_ROWS


async def test_active_invocation_count_matches_the_page_rows(store):
    _, active_invocations = store
    async with StateDB(readonly=True) as db:
        assert await db.count_invocations(status="active") == ACTIVE_ROWS
        rows = await db.list_invocations(status="active", limit=ACTIVE_ROWS + 1)
    assert {row["id"] for row in rows} == active_invocations


async def _active_route(**overrides):
    args = {
        "skill": None,
        "plugin": None,
        "status": "active",
        "limit": PAGE,
        "offset": 0,
        "cursor": None,
        "include_usage": False,
    }
    args.update(overrides)
    return await invocations_svc.list_invocations_route(**args)


async def test_active_invocation_cursor_reads_every_active_invocation_newest_start_first(store):
    _, active_invocations = store
    first = await _active_route()
    assert first["has_next"] is True
    assert isinstance(first["next_cursor"], str)
    second = await _active_route(cursor=first["next_cursor"])
    assert second["has_next"] is False
    assert second["next_cursor"] is None
    rows = first["invocations"] + second["invocations"]
    ids = [row["id"] for row in rows]
    assert len(ids) == len(set(ids))
    assert set(ids) == active_invocations
    keys = [(row["started_at"], row["id"]) for row in rows]
    assert keys == sorted(keys, reverse=True)


async def test_active_invocation_cursor_misses_no_row_that_changes_during_the_read(store):
    """Between two pages a row already read finishes and an unread one is
    updated. Continuing by offset skips a row; the cursor reads every unread
    active row once, in order."""
    _, active_invocations = store
    first = await _active_route()
    read = [row["id"] for row in first["invocations"]]
    # Fixture rows start one second apart in id order, so newest start first is id order.
    unread = sorted(active_invocations - set(read))
    finished, touched = read[0], unread[len(unread) // 2]
    async with StateDB() as db:
        await db.execute(
            "UPDATE invocations SET status = ?, updated_at = ? WHERE id = ?",
            ("completed", time.time() + 10, finished),
        )
        await db.execute(
            "UPDATE invocations SET updated_at = ? WHERE id = ?", (time.time() + 20, touched)
        )

    by_offset = await _active_route(offset=PAGE)
    by_cursor = await _active_route(cursor=first["next_cursor"])

    # The control: the finished row left the set ahead of the offset, every
    # later row moved up one place, and the first unread row fell behind it.
    assert set(unread) - {row["id"] for row in by_offset["invocations"]} == {unread[0]}
    assert [row["id"] for row in by_cursor["invocations"]] == unread


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"status": None}, "only the 'active'"),
        ({"offset": 5}, "not both"),
        ({"skill": "other:skill"}, "Invalid invocation cursor"),
    ],
    ids=["unfiltered", "with-offset", "other-filters"],
)
async def test_active_invocation_cursor_refuses_a_list_it_does_not_continue(
    store, overrides, message
):
    cursor = (await _active_route())["next_cursor"]
    with pytest.raises(ValidationError, match=message):
        await _active_route(cursor=cursor, **overrides)


@pytest.mark.parametrize(
    "cursor",
    [
        "not-a-cursor",
        "e30",
        base64.urlsafe_b64encode(b'{"v":1}').decode(),
        base64.urlsafe_b64encode(b'{"filters":[null,null,"active"],"v":1}').decode(),
        base64.urlsafe_b64encode(
            b'{"filters":[null,null,"active"],"id":"inv-0400","started_at":true,"v":1}'
        ).decode(),
    ],
    ids=["not-base64-json", "empty-object", "no-filters", "no-anchor", "boolean-start"],
)
async def test_active_invocation_cursor_refuses_a_malformed_cursor(store, cursor):
    with pytest.raises(ValidationError, match="Invalid invocation cursor"):
        await _active_route(cursor=cursor)


async def test_invocation_cursor_is_refused_on_the_update_ordered_list(store):
    async with StateDB(readonly=True) as db:
        with pytest.raises(ValueError, match="start-ordered"):
            await db.list_invocations(status="active", before_started_at=1.0, before_id="inv-0001")
