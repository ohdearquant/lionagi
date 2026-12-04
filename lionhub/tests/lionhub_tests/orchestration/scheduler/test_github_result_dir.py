# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""A GitHub schedule with ``result_dir`` keeps one result file per pull request head it ran on."""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
import textwrap
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

import pytest
import pytest_asyncio

from lionhub.orchestration.schedule.validation import _svc_validate_github_filter
from lionhub.orchestration.scheduler import engine as engine_module
from lionhub.orchestration.scheduler import github as github_module
from lionhub.orchestration.scheduler import result_file as result_file_module
from lionhub.orchestration.scheduler import result_notice as result_notice_module
from lionhub.orchestration.scheduler import settings as settings_module
from lionhub.orchestration.scheduler import subprocess as subprocess_module
from lionhub.orchestration.scheduler.engine import SchedulerEngine
from lionhub.orchestration.scheduler.result_file import ResultTarget, write_result_file
from lionhub.orchestration.scheduler.result_notice import NoticeOutcome
from lionhub.orchestration.scheduler.scheduler_state import _DBSchedulerStateService
from lionhub.state.db import StateDB

_NOW = 2_000_000_000.0
_A = "a" * 40
_B = "b" * 64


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


async def _schedule(db, results, notify_command=None, **github_filter):
    await db.create_schedule(
        {
            "id": "poll",
            "name": "poll",
            "trigger_type": "github_poll",
            "github_repo": "owner/repo",
            "github_filter": {"once_per_head": True, "result_dir": str(results), **github_filter},
            "notify_command": notify_command,
            "poll_interval_sec": 1,
            "action_kind": "agent",
            "action_model": "gpt-4.1-mini",
            "action_cwd": str(Path(__file__).parent),
            "action_prompt": "handle {{pr_number}} at {{head_sha}}",
        }
    )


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
    def __init__(self):
        self.chunks: list[bytes] = []

    async def read(self, size):
        return self.chunks.pop(0) if self.chunks else b""


class _Process:
    pid = None

    def __init__(self):
        self.returncode = 0
        self.stdout = _Pipe()
        self.stderr = _Pipe()
        self.hang = False
        self.exited = asyncio.Event()

    async def wait(self):
        if self.hang:
            await self.exited.wait()
        return self.returncode


@pytest.fixture
def process(monkeypatch):
    process = _Process()

    async def create(*args, **kwargs):
        return process

    async def terminate(proc, **kwargs):
        proc.returncode = -15
        proc.exited.set()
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


async def _only_run(db):
    [run] = await db.list_schedule_runs("poll")
    return run


def _header(run, status, *, truncated=False):
    ended = datetime.fromtimestamp(run["ended_at"], tz=UTC).isoformat()
    return (
        "---\n"
        "repo: owner/repo\n"
        "pr: 7\n"
        f"head: {_A}\n"
        f"run_id: {run['id']}\n"
        f"status: {status}\n"
        f"ended_at: {ended}\n"
        f"truncated: {'true' if truncated else 'false'}\n"
        "---\n"
    )


def _result(results, pr=7, head=_A):
    return results / "owner" / "repo" / f"pr-{pr}" / f"{head}.md"


@pytest.mark.asyncio
async def test_a_completed_run_writes_the_header_and_its_output(db, client, process, results):
    await _schedule(db, results)
    process.stdout.chunks = [b"outcome: ok\n", b"nothing found\n"]
    engine = SchedulerEngine(svc=_Service(db))

    await _poll(engine, db, client, _NOW, _pr(7, _A, 1))

    run = await _only_run(db)
    assert run["status"] == "completed"
    text = _result(results).read_text(encoding="utf-8")
    assert text == _header(run, "completed") + "\noutcome: ok\nnothing found\n"
    assert sorted(p.name for p in _result(results).parent.iterdir()) == [f"{_A}.md"]


@pytest.mark.asyncio
async def test_the_body_keeps_the_end_of_a_long_output_and_says_so(
    db, client, process, results, monkeypatch
):
    monkeypatch.setattr(result_file_module, "RESULT_CAP_BYTES", 8)
    await _schedule(db, results)
    process.stdout.chunks = [b"0123456789", b"abcdefghij"]
    engine = SchedulerEngine(svc=_Service(db))

    await _poll(engine, db, client, _NOW, _pr(7, _A, 1))

    run = await _only_run(db)
    text = _result(results).read_text(encoding="utf-8")
    assert text == _header(run, "completed", truncated=True) + "\ncdefghij"


@pytest.mark.asyncio
async def test_a_run_that_started_and_failed_writes_the_header_alone(db, client, process, results):
    await _schedule(db, results)
    process.returncode = 3
    process.stdout.chunks = [b"partial output\n"]
    engine = SchedulerEngine(svc=_Service(db))

    await _poll(engine, db, client, _NOW, _pr(7, _A, 1))

    run = await _only_run(db)
    assert run["status"] == "failed"
    assert _result(results).read_text(encoding="utf-8") == _header(run, "failed")


@pytest.mark.asyncio
async def test_a_run_that_timed_out_writes_the_header_alone(
    db, client, process, results, monkeypatch
):
    await _schedule(db, results)
    monkeypatch.setattr(settings_module, "invocation_deadline_seconds", lambda *a, **k: 0.5)
    process.hang = True
    process.stdout.chunks = [b"partial output\n"]
    engine = SchedulerEngine(svc=_Service(db))

    await _poll(engine, db, client, _NOW, _pr(7, _A, 1))

    run = await _only_run(db)
    assert run["status"] == "timed_out"
    assert _result(results).read_text(encoding="utf-8") == _header(run, "timed_out")


@pytest.mark.asyncio
async def test_a_run_refused_before_it_started_writes_nothing(
    db, client, process, results, monkeypatch
):
    await _schedule(db, results)
    monkeypatch.setattr(subprocess_module, "resolve_li_executable", lambda: (None, "not found"))
    engine = SchedulerEngine(svc=_Service(db))

    await _poll(engine, db, client, _NOW, _pr(7, _A, 1))

    run = await _only_run(db)
    assert run["status"] == "failed"
    assert run["dispatched_at"] is None
    assert not results.exists()


@pytest.mark.asyncio
async def test_a_result_file_that_cannot_be_written_leaves_the_run_as_it_ended(
    db, client, process, results
):
    # A file where the owner directory should be makes every write under it fail.
    results.mkdir()
    (results / "owner").write_text("in the way", encoding="utf-8")
    await _schedule(db, results)
    process.stdout.chunks = [b"outcome: ok\n"]
    engine = SchedulerEngine(svc=_Service(db))

    await _poll(engine, db, client, _NOW, _pr(7, _A, 1))

    run = await _only_run(db)
    assert run["status"] == "completed"
    assert (results / "owner").read_text(encoding="utf-8") == "in the way"


class _Notices:
    """Stands in for the delivery: what the engine asked to send, and what it is told back."""

    def __init__(self):
        self.sent: list[tuple[str, ResultTarget, dict]] = []
        self.outcome = NoticeOutcome(delivered=True, exit_code=0)

    async def send(self, target, result, **kwargs):
        self.sent.append((target, result, kwargs))
        return self.outcome


@pytest.fixture
def notices(monkeypatch):
    notices = _Notices()
    monkeypatch.setattr(engine_module._result_notice, "send_result_notice", notices.send)
    return notices


@pytest.mark.asyncio
@pytest.mark.parametrize(("returncode", "status"), [(0, "completed"), (3, "failed")])
async def test_a_written_result_sends_its_notice_and_the_run_records_it(
    db, client, process, results, notices, returncode, status
):
    await _schedule(db, results, notify="team-inbox", notify_command="notifier --to {target}")
    process.returncode = returncode
    process.stdout.chunks = [b"outcome: ok\n"]
    engine = SchedulerEngine(svc=_Service(db))

    await _poll(engine, db, client, _NOW, _pr(7, _A, 1))

    run = await _only_run(db)
    assert run["status"] == status
    [(target, result, kwargs)] = notices.sent
    assert (target, result.path) == ("team-inbox", _result(results))
    assert result.path.is_file()
    project_dir = kwargs.pop("project_dir")
    assert Path(project_dir).resolve() == Path(__file__).parent.resolve()
    assert kwargs == {
        "run_id": run["id"],
        "status": status,
        "ended_at": pytest.approx(run["ended_at"]),
        "notify_command": "notifier --to {target}",
    }
    assert run["notice"] == {
        "target": "team-inbox",
        "delivered": True,
        "reason": None,
        "exit_code": 0,
    }


@pytest.mark.asyncio
async def test_a_notice_that_did_not_go_out_is_recorded_and_the_run_keeps_its_outcome(
    db, client, process, results, notices
):
    await _schedule(db, results, notify="team-inbox")
    notices.outcome = NoticeOutcome(delivered=False, reason="no_delivery_command")
    engine = SchedulerEngine(svc=_Service(db))

    await _poll(engine, db, client, _NOW, _pr(7, _A, 1))

    run = await _only_run(db)
    assert run["status"] == "completed"
    assert run["notice"] == {
        "target": "team-inbox",
        "delivered": False,
        "reason": "no_delivery_command",
        "exit_code": None,
    }


@pytest.mark.asyncio
async def test_a_result_file_that_was_not_written_is_an_undelivered_notice(
    db, client, process, results, notices
):
    results.mkdir()
    (results / "owner").write_text("in the way", encoding="utf-8")
    await _schedule(db, results, notify="team-inbox")
    engine = SchedulerEngine(svc=_Service(db))

    await _poll(engine, db, client, _NOW, _pr(7, _A, 1))

    run = await _only_run(db)
    assert run["status"] == "completed"
    assert notices.sent == []
    assert run["notice"] == {
        "target": "team-inbox",
        "delivered": False,
        "reason": "result_file_not_written",
        "exit_code": None,
    }


@pytest.mark.asyncio
async def test_a_schedule_without_notify_sends_and_records_no_notice(
    db, client, process, results, notices
):
    await _schedule(db, results)
    engine = SchedulerEngine(svc=_Service(db))

    await _poll(engine, db, client, _NOW, _pr(7, _A, 1))

    run = await _only_run(db)
    assert _result(results).is_file()
    assert notices.sent == []
    assert run["notice"] is None


@pytest.mark.asyncio
async def test_a_run_refused_before_it_started_sends_no_notice(
    db, client, process, results, notices, monkeypatch
):
    await _schedule(db, results, notify="team-inbox")
    monkeypatch.setattr(subprocess_module, "resolve_li_executable", lambda: (None, "not found"))
    engine = SchedulerEngine(svc=_Service(db))

    await _poll(engine, db, client, _NOW, _pr(7, _A, 1))

    run = await _only_run(db)
    assert run["status"] == "failed"
    assert notices.sent == []
    assert run["notice"] is None


def _schedule_row(results):
    return {"name": "poll", "github_filter": {"once_per_head": True, "result_dir": str(results)}}


def _context(repo="owner/repo", pr=7, head=_A):
    return {"github_events": [{"pr_number": pr, "head_sha": head}], "repo": repo}


def test_the_target_is_keyed_by_repository_pull_request_and_head(results):
    target = engine_module._result_target(_schedule_row(results), "run", _context(head=_B), 0)
    assert target == ResultTarget(
        path=results / "owner" / "repo" / "pr-7" / f"{_B}.md",
        repo="owner/repo",
        pr_number=7,
        head_sha=_B,
    )


def test_a_chained_follow_up_keeps_no_result_file(results):
    assert engine_module._result_target(_schedule_row(results), "run", _context(), 1) is None
    assert engine_module._result_target({"name": "poll"}, "run", _context(), 0) is None


@pytest.mark.parametrize(
    "context",
    [
        _context(repo="../repo"),
        _context(repo="owner/.."),
        _context(repo="owner/re/po"),
        _context(repo="owner\\x/repo"),
        _context(repo=None),
        _context(head=_A.upper()),
        _context(head="../" + _A),
        _context(head=_A + "/x"),
        _context(head=_A[:39]),
        _context(pr=0),
        _context(pr=True),
        _context(pr="7"),
        {"github_events": [], "repo": "owner/repo"},
        {"repo": "owner/repo"},
    ],
)
def test_an_event_that_cannot_name_a_safe_path_keeps_no_result_file(results, context, caplog):
    assert engine_module._result_target(_schedule_row(results), "run", context, 0) is None
    assert "keeps no result file" in caplog.text


@pytest.mark.parametrize(
    ("parts", "message"),
    [
        (("relative/dir", "owner/repo", 7, _A), "absolute path"),
        (("/r", "owner/..", 7, _A), "path-traversal"),
        (("/r", "../repo", 7, _A), "not a valid GitHub owner"),
        (("/r", "owner/a/b", 7, _A), "exactly one '/'"),
        (("/r", "owner/a\\b", 7, _A), "not allowed"),
        (("/r", "owner/repo", -1, _A), "positive integer"),
        (("/r", "owner/repo", 7, ".."), "lowercase hex"),
        (("/r\x00s", "owner/repo", 7, _A), "absolute path"),
        (("/r", "owner/repo", 7, f"{_A[:20]}/{_A[:19]}"), "lowercase hex"),
    ],
)
def test_a_name_holding_a_separator_or_parent_is_refused(parts, message):
    with pytest.raises(ValueError, match=message):
        ResultTarget.build(*parts)


@pytest.mark.parametrize(
    "github_filter",
    [
        {"once_per_head": True, "result_dir": "/srv/results"},
        {"once_per_head": True, "result_dir": "/srv/results", "event": "pr_updated"},
        {"once_per_head": True, "result_dir": "/srv/results", "notify": "team-inbox"},
        {"once_per_head": True, "result_dir": "/srv/results", "notify": "équipe #ops"},
    ],
)
def test_validate_github_filter_result_dir_ok(github_filter):
    _svc_validate_github_filter(github_filter)


@pytest.mark.parametrize(
    ("github_filter", "message"),
    [
        ({"once_per_head": True, "result_dir": "results"}, "absolute path"),
        ({"once_per_head": True, "result_dir": ""}, "absolute path"),
        ({"once_per_head": True, "result_dir": 7}, "absolute path"),
        ({"once_per_head": True, "result_dir": "/srv/\x00results"}, "absolute path"),
        ({"result_dir": "/srv/results"}, "requires once_per_head"),
        ({"once_per_head": False, "result_dir": "/srv/results"}, "requires once_per_head"),
        (
            {"once_per_head": True, "result_dir": "/srv/results", "event": "pr_merged"},
            "does not apply to event 'pr_merged'",
        ),
        *(
            ({"once_per_head": True, "result_dir": "/srv/results", "notify": bad}, "non-empty")
            for bad in ("", "   ", 7, None, "team\ninbox", "team\x00", "team\x7f")
        ),
        ({"once_per_head": True, "notify": "team-inbox"}, "requires result_dir"),
        *(
            ({"once_per_head": True, "result_dir": "/srv/results", "notify": bad}, "start with '-'")
            for bad in ("-x", "--to=ops", "-")
        ),
    ],
)
def test_validate_github_filter_refuses_a_result_dir(github_filter, message):
    with pytest.raises(ValueError, match=message):
        _svc_validate_github_filter(github_filter)


def _target(tmp_path):
    return ResultTarget.build(str(tmp_path / "results"), "owner/repo", 7, _A)


def test_a_write_replaces_the_previous_file_whole(tmp_path):
    target = _target(tmp_path)
    write_result_file(target, run_id="one", status="failed", ended_at=_NOW)
    write_result_file(
        target, run_id="two", status="completed", ended_at=_NOW, output=b"new", total=3
    )

    text = target.path.read_text(encoding="utf-8")
    assert "run_id: two\n" in text
    assert text.endswith("\nnew")
    assert os.listdir(target.path.parent) == [target.path.name]


def test_a_write_that_fails_before_the_rename_leaves_the_old_file_whole(tmp_path, monkeypatch):
    target = _target(tmp_path)
    write_result_file(target, run_id="one", status="failed", ended_at=_NOW)
    old = target.path.read_bytes()

    def refuse(source, destination):
        raise OSError("refused")

    monkeypatch.setattr(result_file_module.os, "replace", refuse)
    with pytest.raises(OSError, match="refused"):
        write_result_file(
            target, run_id="two", status="completed", ended_at=_NOW, output=b"new", total=3
        )

    assert target.path.read_bytes() == old
    assert os.listdir(target.path.parent) == [target.path.name]


_KILLED_BETWEEN_WRITE_AND_RENAME = textwrap.dedent(
    """
    import os
    import signal
    import sys

    from lionhub.orchestration.scheduler import result_file

    target = result_file.ResultTarget.build(sys.argv[1], "owner/repo", 7, sys.argv[2])

    def killed(source, destination):
        os.kill(os.getpid(), signal.SIGKILL)

    result_file.os.replace = killed
    result_file.write_result_file(
        target, run_id="two", status="completed", ended_at=0.0, output=b"new", total=3
    )
    """
)


def test_a_write_killed_between_the_write_and_the_rename_leaves_the_old_file_whole(tmp_path):
    target = _target(tmp_path)
    write_result_file(target, run_id="one", status="failed", ended_at=_NOW)
    old = target.path.read_bytes()

    child = subprocess.run(
        [sys.executable, "-c", _KILLED_BETWEEN_WRITE_AND_RENAME, str(tmp_path / "results"), _A],
        capture_output=True,
        timeout=120,
        check=False,
    )

    assert child.returncode == -signal.SIGKILL, child.stderr.decode(errors="replace")
    assert target.path.read_bytes() == old
    [left] = [name for name in os.listdir(target.path.parent) if name != target.path.name]
    assert left.startswith(f".{target.path.name}.") and left.endswith(".tmp")
    # What the killed write left beside the file is the new text whole, never mixed into it.
    assert (target.path.parent / left).read_text(encoding="utf-8").endswith("\nnew")

    write_result_file(
        target, run_id="three", status="completed", ended_at=_NOW, output=b"newer", total=5
    )
    assert target.path.read_text(encoding="utf-8").endswith("\nnewer")


@pytest.mark.asyncio
async def test_the_notice_goes_out_only_after_the_invocation_is_written(
    db, client, process, results, monkeypatch
):
    await _schedule(db, results, notify="team-inbox")
    engine = SchedulerEngine(svc=_Service(db))
    order: list[str] = []
    write_invocation = engine._write_fired_invocation

    async def invocation_then(*args, **kwargs):
        written = await write_invocation(*args, **kwargs)
        order.append("invocation")
        return written

    async def notice(target, result, **kwargs):
        order.append("notice")
        return NoticeOutcome(delivered=True, exit_code=0)

    monkeypatch.setattr(engine, "_write_fired_invocation", invocation_then)
    monkeypatch.setattr(engine_module._result_notice, "send_result_notice", notice)

    await _poll(engine, db, client, _NOW, _pr(7, _A, 1))

    assert order == ["invocation", "notice"]
    run = await _only_run(db)
    assert run["notice"]["delivered"] is True


@pytest.mark.asyncio
async def test_a_run_ended_by_shutdown_records_its_notice_without_running_the_command(
    db, client, process, results, notices
):
    await _schedule(db, results, notify="team-inbox")
    process.hang = True
    engine = SchedulerEngine(svc=_Service(db))

    poll = asyncio.ensure_future(_poll(engine, db, client, _NOW, _pr(7, _A, 1)))
    for _ in range(500):
        runs = await db.list_schedule_runs("poll")
        if runs and runs[0].get("dispatched_at") is not None:
            break
        await asyncio.sleep(0.01)
    else:
        poll.cancel()
        pytest.fail("the run was never dispatched")
    poll.cancel()
    with pytest.raises(asyncio.CancelledError):
        await poll

    run = await _only_run(db)
    assert run["status"] == "cancelled"
    assert _result(results).read_text(encoding="utf-8") == _header(run, "cancelled")
    assert notices.sent == []
    assert run["notice"] == {
        "target": "team-inbox",
        "delivered": False,
        "reason": "scheduler_shutdown",
        "exit_code": None,
    }


@pytest.mark.asyncio
async def test_a_delivery_cut_short_by_shutdown_is_recorded_before_the_cancel_goes_on(
    db, results, monkeypatch
):
    engine = SchedulerEngine(svc=_Service(db))
    recorded: list[tuple[str, dict]] = []

    async def update_schedule_run(run_id, **fields):
        recorded.append((run_id, fields))

    async def cancelled(target, result, **kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr(engine._svc, "update_schedule_run", update_schedule_run)
    monkeypatch.setattr(engine_module._result_notice, "send_result_notice", cancelled)
    route = result_notice_module.NoticeRoute("team-inbox")

    with pytest.raises(asyncio.CancelledError):
        await engine._finish_result_notice(
            route,
            ResultTarget.build(str(results), "owner/repo", 7, _A),
            file_written=True,
            run_id="run1",
            status="completed",
            ended_at=_NOW,
        )

    assert recorded == [
        (
            "run1",
            {
                "notice": {
                    "target": "team-inbox",
                    "delivered": False,
                    "reason": "scheduler_shutdown",
                    "exit_code": None,
                }
            },
        )
    ]


@pytest.mark.asyncio
async def test_a_failure_reported_without_an_exit_code_has_a_reason_of_its_own(
    results, monkeypatch
):
    def build_handler(resolved, *, outcome_fn, **kwargs):
        async def handler(envelope):
            outcome_fn(ok=False, exit_code=None, stderr_text="ignored")

        return handler

    monkeypatch.setattr(result_notice_module, "build_handler", build_handler)

    outcome = await result_notice_module.send_result_notice(
        "team-inbox",
        ResultTarget.build(str(results), "owner/repo", 7, _A),
        run_id="run1",
        status="completed",
        ended_at=_NOW,
        notify_command="notifier {target}",
    )

    assert outcome == NoticeOutcome(delivered=False, reason="delivery_command_failed")


def test_the_repository_check_is_public_and_the_old_name_still_answers():
    from lionhub.orchestration.schedule import validation

    assert validation._validate_github_repo is validation.validate_github_repo
    validation.validate_github_repo("owner/repo")
    with pytest.raises(ValueError, match="exactly one '/'"):
        validation.validate_github_repo("owner/repo/extra")
