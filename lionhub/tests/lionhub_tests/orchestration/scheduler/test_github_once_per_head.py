# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""A GitHub schedule with ``once_per_head`` runs at most once per (PR, head commit)."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

import pytest
import pytest_asyncio

import lionhub.state.db as db_module
from lionhub.orchestration.scheduler import github as github_module
from lionhub.orchestration.scheduler import subprocess as subprocess_module
from lionhub.orchestration.scheduler.engine import SchedulerEngine
from lionhub.orchestration.scheduler.scheduler_state import _DBSchedulerStateService
from lionhub.state.db import StateDB

_NOW = 2_000_000_000.0
_A = "a" * 40
_B = "b" * 40
_C = "c" * 64


class _Service(_DBSchedulerStateService):
    def __init__(self, db):
        super().__init__()
        self.db = db

    @asynccontextmanager
    async def _db_context(self):
        yield self.db


@pytest_asyncio.fixture
async def db(tmp_path):
    async with StateDB(tmp_path / "state.db") as store:
        yield store


async def _schedule(db, schedule_id="poll", **github_filter):
    await db.create_schedule(
        {
            "id": schedule_id,
            "name": schedule_id,
            "trigger_type": "github_poll",
            "github_repo": "owner/repo",
            "github_filter": github_filter,
            "poll_interval_sec": 1,
            "action_kind": "agent",
            "action_model": "gpt-4.1-mini",
            "action_cwd": str(Path(__file__).parent),
            "action_prompt": "handle {{pr_number}} at {{head_sha}}",
        }
    )


async def _run(db, run_id, pr, sha, *, status="completed", dispatched=True, schedule_id="poll"):
    await db.create_schedule_run(
        {
            "id": run_id,
            "schedule_id": schedule_id,
            "trigger_context": {
                "github_events": [{"pr_number": pr, "head_sha": sha}],
                "repo": "owner/repo",
                "fired_at": _NOW - 100,
            },
            "action_kind": "agent",
            "action_args": {},
            "status": status,
            "fired_at": _NOW - 100,
        }
    )
    if dispatched:
        await db.update_schedule_run(run_id, dispatched_at=_NOW - 99)


def _pr(number, sha, minute):
    return {
        "number": number,
        "title": f"PR {number}",
        "html_url": f"https://github.com/owner/repo/pull/{number}",
        "user": {"login": "author"},
        "head": {"sha": sha, "repo": None},
        "state": "open",
        "draft": False,
        "updated_at": f"2026-12-01T10:{minute:02d}:00Z",
    }


class _Response:
    status_code = 200

    def __init__(self, prs):
        self.prs = list(prs)
        self.headers = {"x-ratelimit-remaining": "100"}

    def json(self):
        return self.prs


class _Client:
    def __init__(self):
        self.response = _Response([])

    async def get(self, *args, **kwargs):
        return self.response


@pytest.fixture
def client(monkeypatch):
    client = _Client()

    async def token(**kwargs):
        return "test-token"

    monkeypatch.setattr(github_module, "_cached_token", None)
    monkeypatch.setattr(github_module, "_get_gh_token", token)
    monkeypatch.setattr(github_module, "_get_client", lambda: client)
    return client


class _Pipe:
    async def read(self, size):
        return b""


class _Process:
    pid = None

    def __init__(self):
        self.returncode = 0
        self.stdout = _Pipe()
        self.stderr = _Pipe()

    async def wait(self):
        return self.returncode


@pytest.fixture
def process(monkeypatch):
    process = _Process()

    async def create(*args, **kwargs):
        return process

    async def terminate(proc, **kwargs):
        await proc.wait()

    monkeypatch.setattr(subprocess_module, "build_argv", lambda *a, **k: (["test-child"], None))
    monkeypatch.setattr(subprocess_module, "resolve_li_executable", lambda: (["li"], None))
    monkeypatch.setattr(subprocess_module, "observe_process_group_leader", lambda *a, **k: None)
    monkeypatch.setattr(subprocess_module, "aterminate_process_group", terminate)
    monkeypatch.setattr(subprocess_module.asyncio, "create_subprocess_exec", create)
    return process


async def _poll(engine, db, client, now, *prs):
    client.response = _Response(prs)
    await engine._tick_github(await db.get_schedule("poll"), now)


async def _dispatched(db):
    """(pr_number, head_sha) of every run of the schedule whose process started."""
    runs = await db.list_schedule_runs("poll")
    return sorted(
        (
            run["trigger_context"]["github_events"][0]["pr_number"],
            run["trigger_context"]["github_events"][0]["head_sha"],
        )
        for run in runs
        if run["dispatched_at"] is not None
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("once_per_head", "expected"),
    [
        (True, [(7, _A), (7, _B)]),
        (False, [(7, _A), (7, _A), (7, _A), (7, _B)]),
    ],
)
async def test_activity_on_a_head_that_already_ran(db, client, process, once_per_head, expected):
    await _schedule(db, once_per_head=once_per_head)
    engine = SchedulerEngine(svc=_Service(db))

    await _poll(engine, db, client, _NOW, _pr(7, _A, 1))
    # A comment moves updated_at; the head is unchanged.
    await _poll(engine, db, client, _NOW + 2, _pr(7, _A, 2))
    # A push.
    await _poll(engine, db, client, _NOW + 4, _pr(7, _B, 3))
    # A force-push back to the first head.
    await _poll(engine, db, client, _NOW + 6, _pr(7, _A, 4))

    assert await _dispatched(db) == expected
    row = await db.get_schedule("poll")
    assert row["github_cursor"] == github_module._cursor_for("2026-12-01T10:04:00Z", 7)


@pytest.mark.asyncio
async def test_a_head_that_already_ran_does_not_hold_back_a_new_one(db, client, process):
    await _schedule(db, once_per_head=True)
    await _run(db, "earlier", 7, _A)
    engine = SchedulerEngine(svc=_Service(db))

    await _poll(engine, db, client, _NOW, _pr(7, _A, 2), _pr(8, _B, 3))

    assert await _dispatched(db) == [(7, _A), (8, _B)]
    row = await db.get_schedule("poll")
    assert row["github_cursor"] == github_module._cursor_for("2026-12-01T10:03:00Z", 8)


@pytest.mark.asyncio
async def test_a_dispatched_run_that_failed_still_counts_for_its_head(db, client, process):
    await _schedule(db, once_per_head=True)
    engine = SchedulerEngine(svc=_Service(db))

    process.returncode = 3
    await _poll(engine, db, client, _NOW, _pr(7, _A, 1))
    [run] = await db.list_schedule_runs("poll")
    assert run["status"] == "failed"
    assert run["dispatched_at"] is not None

    process.returncode = 0
    await _poll(engine, db, client, _NOW + 2, _pr(7, _A, 2))

    assert len(await db.list_schedule_runs("poll")) == 1
    row = await db.get_schedule("poll")
    assert row["github_cursor"] == github_module._cursor_for("2026-12-01T10:02:00Z", 7)


@pytest.mark.asyncio
async def test_a_run_refused_before_dispatch_does_not_count(db, client, process):
    await _schedule(db, once_per_head=True)
    await _run(db, "refused", 7, _A, status="failed", dispatched=False)
    engine = SchedulerEngine(svc=_Service(db))

    await _poll(engine, db, client, _NOW, _pr(7, _A, 1))

    assert await _dispatched(db) == [(7, _A)]
    assert len(await db.list_schedule_runs("poll")) == 2


@pytest.mark.asyncio
async def test_dispatched_github_heads_reads_this_schedules_started_runs(db, monkeypatch):
    await _schedule(db, once_per_head=True)
    await _schedule(db, "other", once_per_head=True)
    await _run(db, "done", 1, _A)
    await _run(db, "failed-after-start", 2, _B, status="failed")
    await _run(db, "refused", 3, _C, status="failed", dispatched=False)
    await _run(db, "skipped", 4, _A, status="skipped", dispatched=False)
    await _run(db, "cancelled", 5, _C, status="cancelled", dispatched=False)
    await _run(db, "launching", 6, _B, status="running", dispatched=False)
    await _run(db, "reaped", 7, _A, status="timed_out", dispatched=False)
    await _run(db, "timed-out-after-start", 10, _B, status="timed_out")
    await _run(db, "elsewhere", 9, _C, schedule_id="other")

    asked = [
        (1, _A),
        (2, _B),
        (3, _C),
        (4, _A),
        (5, _C),
        (6, _B),
        (7, _A),
        (10, _B),
        (9, _C),
        (1, _B),
    ]
    expected = {(1, _A), (2, _B), (6, _B), (10, _B)}
    assert await db.dispatched_github_heads("poll", asked) == expected
    assert await db.dispatched_github_heads("other", asked) == {(9, _C)}
    # The same commit under another pull request is another head.
    assert await db.dispatched_github_heads("poll", [(8, _A)]) == set()

    monkeypatch.setattr(db_module, "_GITHUB_HEAD_READ_CHUNK", 1)
    assert await db.dispatched_github_heads("poll", asked) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "head",
    [(True, _A), ("1", _A), (1, _A.upper()), (1, _A[:39]), (1, "%"), (1, None), (None, _A)],
)
async def test_dispatched_github_heads_ignores_a_malformed_head(db, head):
    await _schedule(db, once_per_head=True)
    await _run(db, "done", 1, _A)

    assert await db.dispatched_github_heads("poll", [head]) == set()
    assert await db.dispatched_github_heads("poll", []) == set()
