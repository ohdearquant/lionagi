# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""``li state doctor`` settles a run.json that a process which died left at ``running``.

The run.json is settled only when the store records a session for the run, every one of them
has ended, and every process those sessions recorded is gone. A process is made gone for real
here: a child is started, its markers are read while it runs, and it is waited for.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

import psutil
import pytest

from lionagi.ln._proc import current_pid_markers, raw_create_time
from lionagi.ln.concurrency import run_async
from lionhub.serve.cli import state as state_module
from lionhub.serve.cli.main import main
from lionhub.state.db import StateDB
from tests._state_path_fixtures import temp_db_path as temp_db_path
from tests._state_seed import seed_progression_session

HOUR = 3600.0


@pytest.fixture
def runs_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, temp_db_path: Path) -> Path:
    root = tmp_path / "runs"
    root.mkdir()
    monkeypatch.setattr("lionhub.orchestration.runs.RUNS_ROOT", root)
    return root


def _ended_process_markers() -> dict:
    """The markers a session records about its own process, for a process that has exited."""
    child = subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE
    )
    try:
        started = raw_create_time(psutil.Process(child.pid))
    finally:
        child.stdin.close()
        child.wait(timeout=30)
    return {**current_pid_markers(), "pid": child.pid, "pid_create_time": started}


def _run(root: Path, *, started_at: float) -> Path:
    """A run directory whose run.json says running, written at *started_at*."""
    run_id = f"run-{uuid.uuid4().hex[:12]}"
    path = root / run_id
    path.mkdir()
    manifest = path / "run.json"
    manifest.write_text(
        json.dumps(
            {"run_id": run_id, "status": "running", "started_at": started_at, "ended_at": None}
        )
    )
    os.utime(manifest, (started_at, started_at))
    return path


def _seed(run_id: str, *sessions: dict) -> list[str]:
    ids: list[str] = []

    async def seed() -> None:
        async with StateDB() as db:
            for row in sessions:
                session_id = str(uuid.uuid4())
                ids.append(session_id)
                await seed_progression_session(
                    db,
                    id=session_id,
                    progression_id=str(uuid.uuid4()),
                    run_id=run_id,
                    **row,
                )

    run_async(seed())
    return ids


def _session_status(session_id: str) -> str:
    async def read() -> str:
        async with StateDB() as db:
            return (await db.get_session(session_id))["status"]

    return run_async(read())


def _manifest(run: Path) -> dict:
    return json.loads((run / "run.json").read_text())


def _ended(started_at: float, markers: dict) -> dict:
    return {
        "status": "completed",
        "started_at": started_at,
        "ended_at": started_at + 60,
        "node_metadata": markers,
    }


def test_a_run_killed_before_teardown_is_settled_and_can_then_be_removed(runs_root, capsys):
    """Its process was killed mid-session: the session and the run.json both still say running."""
    old = time.time() - 48 * HOUR
    run = _run(runs_root, started_at=old)
    (session_id,) = _seed(
        run.name,
        {"status": "running", "started_at": old, "node_metadata": _ended_process_markers()},
    )

    assert main(["state", "doctor"]) == 0

    assert _session_status(session_id) == "aborted"
    manifest = _manifest(run)
    assert manifest["status"] == "cancelled"
    assert isinstance(manifest["ended_at"], float)
    assert "run.json: settled=1" in capsys.readouterr().out
    assert main(["state", "runs", "remove", run.name]) == 0
    assert not os.path.lexists(run)


def test_a_run_whose_sessions_came_from_two_processes_both_gone_is_settled(runs_root):
    old = time.time() - 48 * HOUR
    run = _run(runs_root, started_at=old)
    first, second = _ended_process_markers(), _ended_process_markers()
    assert first["pid"] != second["pid"]
    _seed(run.name, _ended(old, first), _ended(old + 120, second))

    assert main(["state", "doctor"]) == 0

    assert _manifest(run)["status"] == "cancelled"


def test_a_session_whose_process_still_runs_keeps_the_run_json(runs_root, capsys):
    """A run that starts its sessions one after another holds none open between two of them;
    the process that recorded the ended one is the run, still going."""
    old = time.time() - 48 * HOUR
    run = _run(runs_root, started_at=old)
    _, live = _seed(
        run.name, _ended(old, _ended_process_markers()), _ended(old + 120, current_pid_markers())
    )
    before = (run / "run.json").read_bytes()

    assert main(["state", "doctor"]) == 0

    assert (run / "run.json").read_bytes() == before
    out = capsys.readouterr().out
    assert "run.json: settled=0" in out
    assert f"run {run.name} left running: session {live}: pid {os.getpid()} is still running" in out


@pytest.mark.parametrize(
    ("markers", "reason"),
    [
        ({"pid_create_time": None}, "was recorded with no start time"),
        ({"pid": None}, "recorded no process"),
        ({"pid_host": "another-host.invalid"}, "cannot be judged from this host"),
    ],
    ids=["no-start-time", "no-pid", "another-host"],
)
def test_a_recorded_process_that_cannot_be_checked_keeps_the_run_json(
    runs_root, capsys, markers, reason
):
    old = time.time() - 48 * HOUR
    run = _run(runs_root, started_at=old)
    recorded = {
        key: value
        for key, value in {**_ended_process_markers(), **markers}.items()
        if value is not None
    }
    _seed(run.name, _ended(old, recorded))
    before = (run / "run.json").read_bytes()

    assert main(["state", "doctor"]) == 0

    assert (run / "run.json").read_bytes() == before
    assert reason in capsys.readouterr().out


def test_a_live_process_the_run_json_records_keeps_it(runs_root, capsys):
    """An invocation that joined the run id and whose persistence setup failed records its own
    process on the run.json and writes no session; the store's sessions are all over."""
    old = time.time() - 48 * HOUR
    run = _run(runs_root, started_at=old)
    manifest = {
        **_manifest(run),
        **current_pid_markers(),
        "persistence_degraded_reason": "database unavailable",
    }
    (run / "run.json").write_text(json.dumps(manifest))
    os.utime(run / "run.json", (old, old))
    _seed(run.name, _ended(old, _ended_process_markers()))
    before = (run / "run.json").read_bytes()

    assert main(["state", "doctor"]) == 0

    assert (run / "run.json").read_bytes() == before
    assert f"run {run.name} left running: its run.json: pid {os.getpid()} is still running" in (
        capsys.readouterr().out
    )


def test_a_run_with_no_session_in_the_store_is_left_to_its_own_record(runs_root, capsys):
    old = time.time() - 48 * HOUR
    run = _run(runs_root, started_at=old)
    before = (run / "run.json").read_bytes()

    assert main(["state", "doctor"]) == 0

    assert (run / "run.json").read_bytes() == before
    assert f"run {run.name} left running: no session in the store records this run" in (
        capsys.readouterr().out
    )


def test_a_dry_run_writes_nothing_and_counts_what_it_would_settle(runs_root, capsys):
    old = time.time() - 48 * HOUR
    run = _run(runs_root, started_at=old)
    (session_id,) = _seed(
        run.name,
        {"status": "running", "started_at": old, "node_metadata": _ended_process_markers()},
    )
    before = (run / "run.json").read_bytes()

    assert main(["state", "doctor", "--dry-run"]) == 0

    assert (run / "run.json").read_bytes() == before
    assert _session_status(session_id) == "running"
    assert "run.json: (dry-run) would settle=1" in capsys.readouterr().out


def test_a_run_json_written_inside_the_threshold_is_left(runs_root, capsys):
    """An invocation that joined the run id rewrote its run.json and may not have written its
    session yet; the age threshold is what keeps that run out."""
    old = time.time() - 48 * HOUR
    run = _run(runs_root, started_at=time.time())
    _seed(run.name, _ended(old, _ended_process_markers()))
    before = (run / "run.json").read_bytes()

    assert main(["state", "doctor"]) == 0

    assert (run / "run.json").read_bytes() == before
    assert "skipped_recent=1" in capsys.readouterr().out.split("run.json:")[1]


def test_a_run_json_rewritten_while_it_is_judged_is_left(runs_root, monkeypatch):
    """An invocation joins the run id after the run.json was read: the write is made only over
    the record that was judged."""
    old = time.time() - 48 * HOUR
    run = _run(runs_root, started_at=old)
    _seed(run.name, _ended(old, _ended_process_markers()))
    joined = {"run_id": run.name, "status": "running", "started_at": time.time(), "ended_at": None}
    judge = state_module._recorded_process_state

    def judge_while_a_run_joins(meta):
        (run / "run.json").write_text(json.dumps(joined))
        return judge(meta)

    monkeypatch.setattr(state_module, "_recorded_process_state", judge_while_a_run_joins)

    assert main(["state", "doctor"]) == 0

    assert _manifest(run) == joined
