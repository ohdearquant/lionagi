# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""A GitHub schedule with ``result_within`` alerts once about a head left without a result."""

from __future__ import annotations

import json
import shlex
import sys
import textwrap
import time
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
import pytest_asyncio

import lionhub.orchestration.scheduler.settings as scheduler_settings
import lionhub.state.db as state_db_module
from lionhub.orchestration.schedule.validation import (
    _svc_validate_github_filter,
    result_within_seconds,
)
from lionhub.orchestration.scheduler import db_maintenance
from lionhub.orchestration.scheduler import engine as engine_module
from lionhub.orchestration.scheduler import github as github_module
from lionhub.orchestration.scheduler.engine import SchedulerEngine
from lionhub.orchestration.scheduler.github import GithubPollItem
from lionhub.orchestration.scheduler.result_file import (
    ResultTarget,
    read_result_status,
    write_result_file,
)
from lionhub.orchestration.scheduler.result_notice import (
    MISSING_RESULT_STATUS,
    NoticeOutcome,
    send_missing_result_alert,
)
from lionhub.orchestration.scheduler.scheduler_state import _DBSchedulerStateService
from lionhub.state.db import StateDB

_NOW = 2_000_000_000.0
_WITHIN = 1800.0
_A = "a" * 40
_B = "b" * 40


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


@pytest.fixture
def results(tmp_path):
    return tmp_path / "results"


async def _schedule(db, results, *, within="30m"):
    github_filter = {"once_per_head": True, "result_dir": str(results), "notify": "team-inbox"}
    if within is not None:
        github_filter["result_within"] = within
    await db.create_schedule(
        {
            "id": "poll",
            "name": "poll",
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
    return await db.get_schedule("poll")


def _item(pr, sha, *, dispatchable=True):
    return GithubPollItem(
        event={"pr_number": pr, "head_sha": sha},
        updated_at="2026-12-01T10:00:00Z",
        dispatchable=dispatchable,
        cursor=f"2026-12-01T10:00:00Z#{pr:010d}",
    )


class _GitHub:
    """What the pull request read answers, and how often it was asked."""

    def __init__(self):
        self.pulls: dict[int, tuple[str, str | None] | None] = {}
        self.asked: list[tuple[str, int]] = []

    async def pull_head(self, repo, pr_number):
        self.asked.append((repo, pr_number))
        return self.pulls.get(pr_number)


@pytest.fixture
def github(monkeypatch):
    fake = _GitHub()
    monkeypatch.setattr(github_module, "github_pull_head", fake.pull_head)
    return fake


class _Alerts:
    def __init__(self):
        self.sent: list[dict] = []
        self.outcome = NoticeOutcome(delivered=True, exit_code=0)

    async def send(self, target, result, **kwargs):
        self.sent.append({"target": target, "result": result, **kwargs})
        return self.outcome


@pytest.fixture
def alerts(monkeypatch):
    fake = _Alerts()
    monkeypatch.setattr(engine_module._result_notice, "send_missing_result_alert", fake.send)
    return fake


def _write(results, status, *, pr=7, head=_A):
    target = ResultTarget.build(str(results), "owner/repo", pr, head)
    write_result_file(target, run_id="run1", status=status, ended_at=_NOW, output=b"x", total=1)
    return target


async def _rows(db):
    return await db._read_rows(
        "SELECT * FROM schedule_result_heads ORDER BY pr_number, head_sha", {}
    )


# -- recording heads ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_poll_records_each_admitted_head_once_with_its_first_sighting(db, results):
    schedule = await _schedule(db, results)
    engine = SchedulerEngine(svc=_Service(db))

    await engine._record_result_heads(
        schedule, [_item(7, _A), _item(8, _B, dispatchable=False)], _NOW
    )
    await engine._record_result_heads(schedule, [_item(7, _A)], _NOW + 60)

    rows = await _rows(db)
    assert [(r["pr_number"], r["head_sha"], r["first_seen_at"]) for r in rows] == [(7, _A, _NOW)]
    assert rows[0]["alerted_at"] is None


@pytest.mark.asyncio
async def test_a_schedule_without_result_within_records_nothing(db, results):
    schedule = await _schedule(db, results, within=None)
    engine = SchedulerEngine(svc=_Service(db))

    await engine._record_result_heads(schedule, [_item(7, _A)], _NOW)

    assert await _rows(db) == []


@pytest.mark.asyncio
async def test_a_head_that_is_not_a_commit_id_is_not_recorded(db, results):
    schedule = await _schedule(db, results)
    engine = SchedulerEngine(svc=_Service(db))

    await engine._record_result_heads(
        schedule, [_item(7, "not-a-sha"), _item(0, _A), _item(9, _A.upper())], _NOW
    )

    assert await _rows(db) == []


# -- the deadline ------------------------------------------------------------------------------


async def _seen(engine, schedule, *heads, at=_NOW):
    await engine._record_result_heads(schedule, [_item(pr, sha) for pr, sha in heads], at)


@pytest.mark.asyncio
async def test_no_alert_before_the_duration_and_exactly_one_after(db, results, github, alerts):
    schedule = await _schedule(db, results)
    engine = SchedulerEngine(svc=_Service(db))
    github.pulls[7] = ("open", _A)
    await _seen(engine, schedule, (7, _A))

    await engine._check_result_deadlines(schedule, _NOW + _WITHIN - 1)
    assert alerts.sent == []
    assert github.asked == []

    for later in (0, 1, 60, 3600):
        await engine._check_result_deadlines(schedule, _NOW + _WITHIN + later)

    assert len(alerts.sent) == 1
    [alert] = alerts.sent
    assert alert["target"] == "team-inbox"
    assert alert["case"] == "none"
    assert alert["first_seen_at"] == _NOW
    assert alert["result_within"] == _WITHIN
    assert alert["alerted_at"] == _NOW + _WITHIN
    assert alert["result"].path == results / "owner" / "repo" / "pr-7" / f"{_A}.md"
    [row] = await _rows(db)
    assert row["alerted_at"] == _NOW + _WITHIN


@pytest.mark.asyncio
async def test_a_completed_result_inside_the_window_means_no_alert(db, results, github, alerts):
    schedule = await _schedule(db, results)
    engine = SchedulerEngine(svc=_Service(db))
    github.pulls[7] = ("open", _A)
    await _seen(engine, schedule, (7, _A))
    _write(results, "completed")

    await engine._check_result_deadlines(schedule, _NOW + _WITHIN + 1)

    assert alerts.sent == []
    assert github.asked == []
    [row] = await _rows(db)
    assert row["alerted_at"] is None
    assert row["settled_at"] == _NOW + _WITHIN + 1


@pytest.mark.asyncio
async def test_a_completed_head_is_read_once(db, results, github, alerts, monkeypatch):
    """A head found with its completed result is settled: later passes do not read its result
    file again, even after a later poll notes the same head once more."""
    schedule = await _schedule(db, results)
    engine = SchedulerEngine(svc=_Service(db))
    github.pulls[7] = ("open", _A)
    await _seen(engine, schedule, (7, _A))
    _write(results, "completed")
    read: list[str] = []
    real_case = engine_module._missing_result_case

    async def counted(result):
        read.append(result.head_sha)
        return await real_case(result)

    monkeypatch.setattr(engine_module, "_missing_result_case", counted)

    await engine._check_result_deadlines(schedule, _NOW + _WITHIN + 1)
    await _seen(engine, schedule, (7, _A), at=_NOW + _WITHIN + 30)
    await engine._check_result_deadlines(schedule, _NOW + _WITHIN + 60)
    await engine._check_result_deadlines(schedule, _NOW + 2 * _WITHIN)

    assert read == [_A]
    assert github.asked == []
    assert alerts.sent == []
    [row] = await _rows(db)
    assert (row["first_seen_at"], row["settled_at"]) == (_NOW, _NOW + _WITHIN + 1)


@pytest.mark.asyncio
async def test_settling_leaves_an_alerted_head_as_it_is(db, results):
    await _schedule(db, results)
    await db.record_github_result_heads("poll", "owner/repo", [(7, _A)], seen_at=_NOW)
    await db.claim_github_result_alert("poll", "owner/repo", 7, _A, alerted_at=_NOW + 1)

    settled = await db.settle_github_result_head("poll", "owner/repo", 7, _A, settled_at=_NOW + 2)

    assert settled is False
    [row] = await _rows(db)
    assert (row["alerted_at"], row["settled_at"]) == (_NOW + 1, None)


@pytest.mark.parametrize("status", ["failed", "timed_out", "cancelled"])
@pytest.mark.asyncio
async def test_a_result_that_did_not_complete_is_the_failed_case(
    db, results, github, alerts, status
):
    schedule = await _schedule(db, results)
    engine = SchedulerEngine(svc=_Service(db))
    github.pulls[7] = ("open", _A)
    await _seen(engine, schedule, (7, _A))
    _write(results, status)

    await engine._check_result_deadlines(schedule, _NOW + _WITHIN + 1)

    assert [a["case"] for a in alerts.sent] == ["failed"]


@pytest.mark.asyncio
async def test_a_new_head_starts_its_own_clock(db, results, github, alerts):
    schedule = await _schedule(db, results)
    engine = SchedulerEngine(svc=_Service(db))
    await _seen(engine, schedule, (7, _A))
    await _seen(engine, schedule, (7, _B), at=_NOW + 600)
    github.pulls[7] = ("open", _B)

    # The first head is due, but the pull request has moved past it: its row goes, no alert.
    await engine._check_result_deadlines(schedule, _NOW + _WITHIN + 1)
    assert alerts.sent == []
    assert [(r["head_sha"], r["alerted_at"]) for r in await _rows(db)] == [(_B, None)]

    # The second head's own window has not passed yet.
    await engine._check_result_deadlines(schedule, _NOW + 600 + _WITHIN - 1)
    assert alerts.sent == []

    await engine._check_result_deadlines(schedule, _NOW + 600 + _WITHIN)
    assert [a["result"].head_sha for a in alerts.sent] == [_B]


@pytest.mark.asyncio
async def test_a_pull_request_no_longer_open_takes_its_rows_and_is_not_alerted(
    db, results, github, alerts
):
    schedule = await _schedule(db, results)
    engine = SchedulerEngine(svc=_Service(db))
    await _seen(engine, schedule, (7, _A), (8, _B))
    github.pulls[7] = ("closed", _A)
    github.pulls[8] = ("open", _B)

    await engine._check_result_deadlines(schedule, _NOW + _WITHIN + 1)

    assert [a["result"].pr_number for a in alerts.sent] == [8]
    assert [r["pr_number"] for r in await _rows(db)] == [8]


@pytest.mark.asyncio
async def test_an_unread_pull_request_is_read_again_after_a_wait(db, results, github, alerts):
    schedule = await _schedule(db, results)
    engine = SchedulerEngine(svc=_Service(db))
    await _seen(engine, schedule, (7, _A))
    github.pulls[7] = None
    first = _NOW + _WITHIN + 1

    await engine._check_result_deadlines(schedule, first)
    assert alerts.sent == []
    [row] = await _rows(db)
    assert row["alerted_at"] is None

    github.pulls[7] = ("open", _A)
    await engine._check_result_deadlines(schedule, first + 1)
    assert len(github.asked) == 1
    assert alerts.sent == []

    await engine._check_result_deadlines(schedule, first + engine_module._RESULT_READ_RETRY_SECONDS)
    assert len(github.asked) == 2
    assert len(alerts.sent) == 1


@pytest.mark.asyncio
async def test_failed_reads_in_a_row_wait_longer_each_time(db, results, github, alerts):
    schedule = await _schedule(db, results)
    engine = SchedulerEngine(svc=_Service(db))
    await _seen(engine, schedule, (7, _A))
    github.pulls[7] = None
    wait = engine_module._RESULT_READ_RETRY_SECONDS
    first = _NOW + _WITHIN + 1

    await engine._check_result_deadlines(schedule, first)
    await engine._check_result_deadlines(schedule, first + wait)
    await engine._check_result_deadlines(schedule, first + wait + 2 * wait - 1)
    assert len(github.asked) == 2

    await engine._check_result_deadlines(schedule, first + wait + 2 * wait)
    assert len(github.asked) == 3
    assert alerts.sent == []


@pytest.mark.asyncio
async def test_the_wait_after_failed_reads_stops_growing_at_its_most(
    db, results, github, alerts, monkeypatch
):
    monkeypatch.setattr(engine_module, "_RESULT_READ_RETRY_MAX_SECONDS", 150.0)
    schedule = await _schedule(db, results)
    engine = SchedulerEngine(svc=_Service(db))
    await _seen(engine, schedule, (7, _A))
    github.pulls[7] = None
    at = _NOW + _WITHIN + 1

    # 60, then 120, then 150 rather than 240.
    for wait in (60.0, 120.0, 150.0, 150.0):
        await engine._check_result_deadlines(schedule, at)
        at += wait
    await engine._check_result_deadlines(schedule, at)

    assert len(github.asked) == 5


@pytest.mark.asyncio
async def test_a_long_run_of_failed_reads_keeps_the_longest_wait(db, results, github, alerts):
    """Past about a thousand failures the doubled wait no longer fits a float; it must not grow."""
    schedule = await _schedule(db, results)
    engine = SchedulerEngine(svc=_Service(db))
    await _seen(engine, schedule, (7, _A))
    github.pulls[7] = None
    most = engine_module._RESULT_READ_RETRY_MAX_SECONDS
    at = _NOW + _WITHIN + 1

    await engine._check_result_deadlines(schedule, at)
    [key] = engine._result_read_retry
    engine._result_read_retry[key] = (at, 1100)

    for _ in range(3):
        await engine._check_result_deadlines(schedule, at)
        await engine._check_result_deadlines(schedule, at + most - 1)
        at += most

    assert len(github.asked) == 4
    assert engine._result_read_retry[key] == (at, 1103)


@pytest.mark.asyncio
async def test_one_pass_reads_github_at_most_its_cap(db, results, github, alerts):
    """Due heads past the cap wait for the next pass; a completed head past it still settles."""
    schedule = await _schedule(db, results)
    engine = SchedulerEngine(svc=_Service(db))
    cap = engine_module._RESULT_READS_PER_PASS
    prs = list(range(1, cap + 6))
    heads = {pr: f"{pr:040x}" for pr in prs}
    for pr in prs:
        github.pulls[pr] = ("open", heads[pr])
    await _seen(engine, schedule, *heads.items())
    _write(results, "completed", pr=prs[-1], head=heads[prs[-1]])

    await engine._check_result_deadlines(schedule, _NOW + _WITHIN + 1)

    assert [pr for _, pr in github.asked] == prs[:cap]
    assert len(alerts.sent) == cap
    settled = {r["pr_number"] for r in await _rows(db) if r["settled_at"] is not None}
    assert settled == {prs[-1]}

    await engine._check_result_deadlines(schedule, _NOW + _WITHIN + 2)

    assert [pr for _, pr in github.asked] == prs[:-1]
    assert len(alerts.sent) == len(prs) - 1


@pytest.mark.asyncio
async def test_a_result_completed_while_github_was_asked_is_not_alerted(
    db, results, alerts, monkeypatch
):
    schedule = await _schedule(db, results)
    engine = SchedulerEngine(svc=_Service(db))
    await _seen(engine, schedule, (7, _A))

    async def completes_meanwhile(repo, pr_number):
        _write(results, "completed")
        return ("open", _A)

    monkeypatch.setattr(github_module, "github_pull_head", completes_meanwhile)

    await engine._check_result_deadlines(schedule, _NOW + _WITHIN + 1)

    assert alerts.sent == []
    [row] = await _rows(db)
    assert row["alerted_at"] is None
    assert row["settled_at"] == _NOW + _WITHIN + 1


@pytest.mark.asyncio
async def test_an_undelivered_alert_is_not_sent_again(db, results, github, alerts):
    schedule = await _schedule(db, results)
    engine = SchedulerEngine(svc=_Service(db))
    await _seen(engine, schedule, (7, _A))
    github.pulls[7] = ("open", _A)
    alerts.outcome = NoticeOutcome(delivered=False, reason="no_delivery_command")

    await engine._check_result_deadlines(schedule, _NOW + _WITHIN + 1)
    await engine._check_result_deadlines(schedule, _NOW + _WITHIN + 2)

    assert len(alerts.sent) == 1


@pytest.mark.asyncio
async def test_only_one_of_two_claims_on_a_head_wins(db, results):
    await _schedule(db, results)
    await db.record_github_result_heads("poll", "owner/repo", [(7, _A)], seen_at=_NOW)

    first = await db.claim_github_result_alert("poll", "owner/repo", 7, _A, alerted_at=_NOW + 1)
    second = await db.claim_github_result_alert("poll", "owner/repo", 7, _A, alerted_at=_NOW + 2)

    assert (first, second) == (True, False)
    [row] = await _rows(db)
    assert row["alerted_at"] == _NOW + 1


@pytest.mark.asyncio
async def test_a_due_check_runs_after_each_due_poll_turn(db, results, github, alerts, monkeypatch):
    schedule = await _schedule(db, results)
    engine = SchedulerEngine(svc=_Service(db))
    passes: list[float] = []

    async def due_pass(schedule, now, batch=None):
        passes.append(now)
        return False

    monkeypatch.setattr(engine, "_github_due_pass", due_pass)
    await _seen(engine, schedule, (7, _A))
    github.pulls[7] = ("open", _A)

    await engine._tick_github(schedule, _NOW + _WITHIN + 1)

    assert passes == [_NOW + _WITHIN + 1]
    assert len(alerts.sent) == 1


@pytest.mark.asyncio
async def test_the_deadline_check_runs_after_the_due_pass_is_closed(db, results, monkeypatch):
    """The deadline check reads GitHub and sends alerts, so it runs once the due pass has let
    go of what it held."""
    schedule = await _schedule(db, results)
    engine = SchedulerEngine(svc=_Service(db))
    order: list[str] = []

    async def due_pass(schedule, now, batch=None):
        order.append("due pass")
        return False

    def end_pass(sid):
        order.append("due pass closed")

    async def deadlines(schedule, now):
        order.append("deadlines")

    monkeypatch.setattr(engine, "_github_due_pass", due_pass)
    monkeypatch.setattr(engine, "_end_rate_limit_pass", end_pass)
    monkeypatch.setattr(engine, "_check_result_deadlines", deadlines)

    await engine._tick_github(schedule, _NOW + _WITHIN + 1)

    assert order == ["due pass", "due pass closed", "deadlines"]


@pytest.mark.asyncio
async def test_a_head_passed_over_as_already_run_still_gets_its_row(db, results, monkeypatch):
    """With once_per_head, a head the schedule already ran on is passed over, and its deadline
    still counts from the poll that first saw it."""
    schedule = await _schedule(db, results)
    engine = SchedulerEngine(svc=_Service(db))
    asked: list[list] = []

    async def poll(schedule):
        return github_module.GithubPollResult(items=[_item(7, _A)], scan_complete=True)

    async def already_run(sid, heads):
        heads = list(heads)
        asked.append(heads)
        return {(7, _A)}

    monkeypatch.setattr(github_module, "github_poll", poll)
    monkeypatch.setattr(engine._svc, "dispatched_github_heads", already_run)

    await engine._github_due_pass(schedule, _NOW)

    assert asked == [[(7, _A)]]
    rows = await _rows(db)
    assert [(r["pr_number"], r["head_sha"], r["first_seen_at"]) for r in rows] == [(7, _A, _NOW)]
    assert await db.list_schedule_runs("poll") == []


# -- reading the pull request ------------------------------------------------------------------


class _Response:
    def __init__(self, body):
        self.status_code = 200
        self.body = body

    def json(self):
        if isinstance(self.body, Exception):
            raise self.body
        return self.body


class _Client:
    def __init__(self, body):
        self.response = _Response(body)

    async def get(self, url, headers):
        return self.response


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ({"state": "open", "head": {"sha": _A}}, ("open", _A)),
        ({"state": "open", "head": {}}, None),
        ({"state": "open", "head": None}, None),
        ({"state": "open", "head": "main"}, None),
        ({"state": "open", "head": {"sha": ""}}, None),
        ({"state": "open"}, None),
        ({"state": "closed", "head": None}, ("closed", None)),
        ({"state": "closed", "head": {"sha": _A}}, ("closed", _A)),
        ({"state": "draft", "head": {"sha": _A}}, None),
        (ValueError("not JSON"), None),
    ],
)
@pytest.mark.asyncio
async def test_an_open_pull_request_without_a_head_is_unread(monkeypatch, body, expected):
    """An open pull request is only read with its head commit; without one the deadline check
    would take the head for moved and drop its row."""
    monkeypatch.setattr(github_module, "_cached_token", "token")
    monkeypatch.setattr(github_module, "_get_client", lambda: _Client(body))

    assert await github_module.github_pull_head("owner/repo", 7) == expected


@pytest.mark.asyncio
async def test_an_open_pull_request_read_without_a_head_keeps_the_row(
    db, results, alerts, monkeypatch
):
    schedule = await _schedule(db, results)
    engine = SchedulerEngine(svc=_Service(db))
    await _seen(engine, schedule, (7, _A))
    monkeypatch.setattr(github_module, "_cached_token", "token")
    monkeypatch.setattr(github_module, "_get_client", lambda: _Client({"state": "open"}))

    await engine._check_result_deadlines(schedule, _NOW + _WITHIN + 1)

    assert alerts.sent == []
    assert [(r["pr_number"], r["head_sha"]) for r in await _rows(db)] == [(7, _A)]


# -- retention ---------------------------------------------------------------------------------


def _retention(monkeypatch, db_path):
    monkeypatch.setattr(state_db_module, "DEFAULT_DB_PATH", db_path)
    monkeypatch.setattr(scheduler_settings, "PRUNE_ARCHIVE_DIR", None)
    monkeypatch.setattr(scheduler_settings, "PRUNE_CHUNK_PAUSE_SECONDS", 0)


@pytest.mark.asyncio
async def test_retention_keeps_a_head_not_yet_past_its_deadline(tmp_path, results, monkeypatch):
    db_path = tmp_path / "retention.db"
    _retention(monkeypatch, db_path)
    now = time.time()
    async with StateDB(db_path) as db:
        await _schedule(db, results, within="30d")
        # Older than a one-day retention, but its 30-day window has not passed.
        await db.record_github_result_heads(
            "poll", "owner/repo", [(7, _A)], seen_at=now - 2 * 86400
        )

    await db_maintenance.prune_old_data(keep_days=1, actor="test")

    async with StateDB(db_path) as db:
        assert [r["pr_number"] for r in await _rows(db)] == [7]


@pytest.mark.asyncio
async def test_retention_deletes_an_alerted_head_older_than_the_cutoff(
    tmp_path, results, monkeypatch
):
    db_path = tmp_path / "retention.db"
    _retention(monkeypatch, db_path)
    now = time.time()
    async with StateDB(db_path) as db:
        await _schedule(db, results)
        await db.record_github_result_heads(
            "poll", "owner/repo", [(7, _A), (8, _B)], seen_at=now - 3 * 86400
        )
        await db.claim_github_result_alert("poll", "owner/repo", 7, _A, alerted_at=now - 2 * 86400)
        await db.claim_github_result_alert("poll", "owner/repo", 8, _B, alerted_at=now - 3600)

    await db_maintenance.prune_old_data(keep_days=1, actor="test")

    async with StateDB(db_path) as db:
        # The alert older than the cutoff goes; the recent one stays.
        assert [r["pr_number"] for r in await _rows(db)] == [8]


@pytest.mark.asyncio
async def test_retention_deletes_a_head_past_its_deadline_by_more_than_the_keep_window(
    tmp_path, results, monkeypatch
):
    db_path = tmp_path / "retention.db"
    _retention(monkeypatch, db_path)
    now = time.time()
    async with StateDB(db_path) as db:
        await _schedule(db, results)
        await db.record_github_result_heads(
            "poll", "owner/repo", [(7, _A)], seen_at=now - 32 * 86400
        )

    await db_maintenance.prune_old_data(keep_days=1, actor="test")

    async with StateDB(db_path) as db:
        assert await _rows(db) == []


@pytest.mark.asyncio
async def test_retention_deletes_a_settled_head_older_than_the_cutoff(
    tmp_path, results, monkeypatch
):
    db_path = tmp_path / "retention.db"
    _retention(monkeypatch, db_path)
    now = time.time()
    async with StateDB(db_path) as db:
        await _schedule(db, results)
        await db.record_github_result_heads(
            "poll", "owner/repo", [(7, _A), (8, _B)], seen_at=now - 3 * 86400
        )
        await db.settle_github_result_head("poll", "owner/repo", 7, _A, settled_at=now - 2 * 86400)
        await db.settle_github_result_head("poll", "owner/repo", 8, _B, settled_at=now - 3600)

    await db_maintenance.prune_old_data(keep_days=1, actor="test")

    async with StateDB(db_path) as db:
        assert [r["pr_number"] for r in await _rows(db)] == [8]


# -- the header the check reads ----------------------------------------------------------------


def test_the_status_is_read_from_the_header_alone(results):
    target = _write(results, "failed")
    assert read_result_status(target.path) == "failed"

    target.path.write_text("---\nstatus: completed\n---\n\nstatus: failed\n", encoding="utf-8")
    assert read_result_status(target.path) == "completed"

    target.path.write_text("no header\nstatus: completed\n", encoding="utf-8")
    assert read_result_status(target.path) == ""

    target.path.write_text("---\nrepo: owner/repo\n---\nstatus: completed\n", encoding="utf-8")
    assert read_result_status(target.path) == ""

    assert read_result_status(results / "absent.md") is None


# -- the alert through the delivery command ----------------------------------------------------

_RECORDER = textwrap.dedent(
    """
    import json
    import sys

    with open(sys.argv[1], "w", encoding="utf-8") as handle:
        json.dump({"argv": sys.argv[2:], "stdin": json.load(sys.stdin)}, handle)
    """
)


@pytest.mark.asyncio
async def test_the_alert_names_its_case_and_the_head(tmp_path, results):
    script = tmp_path / "recorder.py"
    script.write_text(_RECORDER, encoding="utf-8")
    out = tmp_path / "delivered.json"
    command = shlex.join(
        [sys.executable, str(script), str(out), "{target}", "{run_id}", "{status}"]
    )
    target = ResultTarget.build(str(results), "owner/repo", 7, _A)

    outcome = await send_missing_result_alert(
        "team-inbox",
        target,
        case="none",
        first_seen_at=_NOW,
        result_within=_WITHIN,
        alerted_at=_NOW + _WITHIN,
        notify_command=command,
    )

    assert outcome == NoticeOutcome(delivered=True, reason=None, exit_code=0)
    delivered = json.loads(out.read_text(encoding="utf-8"))
    assert delivered["argv"] == ["team-inbox", "", MISSING_RESULT_STATUS]
    assert delivered["stdin"] == {
        "repo": "owner/repo",
        "pr": 7,
        "head": _A,
        "status": MISSING_RESULT_STATUS,
        "case": "none",
        "first_seen_at": _NOW,
        "result_within_seconds": _WITHIN,
        "result_path": str(target.path),
        "target": "team-inbox",
    }


@pytest.mark.parametrize("target", ["-o/tmp/x", "", "  ", "team\ninbox", 7, None])
@pytest.mark.asyncio
async def test_a_target_the_check_refuses_never_reaches_the_command(tmp_path, results, target):
    """A stored schedule can predate the check made when it is saved, so the target is checked
    again before it is substituted into the command."""
    script = tmp_path / "recorder.py"
    script.write_text(_RECORDER, encoding="utf-8")
    out = tmp_path / "delivered.json"
    command = shlex.join([sys.executable, str(script), str(out), "{target}"])

    outcome = await send_missing_result_alert(
        target,
        ResultTarget.build(str(results), "owner/repo", 7, _A),
        case="none",
        first_seen_at=_NOW,
        result_within=_WITHIN,
        alerted_at=_NOW + _WITHIN,
        notify_command=command,
    )

    assert outcome == NoticeOutcome(delivered=False, reason="notify_target_refused")
    assert not out.exists()


# -- validation --------------------------------------------------------------------------------


def _filter(**extra):
    return {
        "once_per_head": True,
        "result_dir": "/srv/results",
        "notify": "team-inbox",
        **extra,
    }


@pytest.mark.parametrize(
    ("value", "seconds"), [("30m", 1800.0), ("2h", 7200.0), ("30d", 2592000.0)]
)
def test_result_within_accepts_a_duration_up_to_thirty_days(value, seconds):
    _svc_validate_github_filter(_filter(result_within=value))
    assert result_within_seconds(value) == seconds


@pytest.mark.parametrize("value", ["", "0m", "31d", "1.5h", "30", "30M", 30, None, "-5m"])
def test_result_within_refuses_anything_but_a_bounded_duration(value):
    with pytest.raises(ValueError, match="result_within must be a duration"):
        _svc_validate_github_filter(_filter(result_within=value))


def test_result_within_requires_notify():
    github_filter = _filter(result_within="30m")
    del github_filter["notify"]
    with pytest.raises(ValueError, match="result_within requires notify"):
        _svc_validate_github_filter(github_filter)
