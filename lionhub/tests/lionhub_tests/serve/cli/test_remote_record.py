# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""The local record of a remote run: a run directory and an invocations row that open when
the run starts and close from the remote's own record, and that the local sweeps and kill
paths never treat as a process on this machine."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from lionagi.ln._proc import current_pid_markers
from lionhub.orchestration._remote_names import REMOTE_SKILL
from lionhub.orchestration.scheduler import lifecycle
from lionhub.serve.cli import _remote_record as record
from lionhub.serve.cli import kill as kill_cli
from lionhub.serve.cli import remote as remote_cli
from lionhub.state.db import StateDB
from lionhub.state.reasons import RunReasons

TOKEN = "example-remote-value"  # noqa: S105 (a test value, never a real credential)
HEAD = "0123456789abcdef0123456789abcdef01234567"
INV = "0123abcd4567"


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    (home / ".lionagi").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LIONAGI_HOME", str(home / ".lionagi"))
    monkeypatch.delenv("LIONAGI_STUDIO_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("LIONAGI_RUN_ID", raising=False)
    monkeypatch.setenv("LIONAGI_REMOTE_LEGBOX_TOKEN", TOKEN)
    remotes = {
        name: {"url": "http://127.0.0.1:1", "token_env": "LIONAGI_REMOTE_LEGBOX_TOKEN"}
        for name in ("legbox", "otherbox")
    }
    (home / ".lionagi" / "remotes.yaml").write_text(json.dumps(remotes))
    monkeypatch.setattr("lionhub.orchestration.runs.RUNS_ROOT", tmp_path / "runs")
    monkeypatch.setattr("lionhub.state.db.DEFAULT_DB_PATH", tmp_path / "state.db")
    monkeypatch.setattr("lionhub.state.db.settings", SimpleNamespace(LIONAGI_STATE_DB_URL=None))
    monkeypatch.setattr(remote_cli, "_refused_inside_an_agent", lambda: False)
    return tmp_path


def _fake_host(
    monkeypatch: pytest.MonkeyPatch,
    *,
    statuses: dict[str, list[str]] | None = None,
    leg_host: bool = True,
    outputs: list[dict] | None = None,
    kept: dict[str, bytes] | None = None,
    unknown: tuple[str, ...] = (),
) -> list[tuple[str, str]]:
    """Answer `_call` as a run host would; return the requests it was sent, in order.

    Each run's status list is read front to back and its last entry repeats.
    """
    seen: list[tuple[str, str]] = []
    queues = {inv: list(values) for inv, values in (statuses or {INV: ["completed"]}).items()}

    def _call(remote, method, path, body=None, *, upload=None, download=None, timeout=None):
        seen.append((method, path))
        if path == "/api/launches/capabilities":
            return {"leg_host": leg_host, "pinned_head": leg_host, "outputs": True}
        if path == "/api/launches/":
            reply = {"invocation_id": INV, "action_head": body["action_head"]}
            if "action_outputs" in body:
                reply["action_outputs"] = body["action_outputs"]
            return reply
        if method == "POST" and path.endswith("/cancel"):
            return {"status": "cancelling"}
        if path.startswith("/api/invocations/"):
            inv = path.rsplit("/", 1)[-1]
            if inv in unknown:
                raise remote_cli.RemoteError("no such run", status=404)
            queue = queues.get(inv) or ["running"]
            return {"id": inv, "status": queue.pop(0) if len(queue) > 1 else queue[0]}
        if path == f"/api/launches/{INV}/result":
            return {"status": "completed", "result": "LGTM", "truncated": False, "outputs": outputs}
        if path.startswith("/api/leg-blobs/") and download is not None and kept:
            dest, digest, _size = download
            dest.write_bytes(kept[digest])
            return None
        raise AssertionError(f"unexpected request {method} {path}")

    monkeypatch.setattr(remote_cli, "_call", _call)
    return seen


def _run_args(**overrides: object) -> argparse.Namespace:
    values = {
        "remote": "legbox",
        "remote_action": "run",
        "agent": "reviewer",
        "repo": "lionagi",
        "head": HEAD,
        "poll": 0.0,
        "prompt": "look at the change",
        "account": None,
    }
    values.update(overrides)
    return argparse.Namespace(**values)


def _metadata(row: dict[str, Any]) -> dict[str, Any]:
    value = row["node_metadata"]
    return json.loads(value) if isinstance(value, str) else value


def _row(row_id: str) -> dict[str, Any]:
    async def _get() -> dict[str, Any]:
        async with StateDB() as db:
            return await db.get_invocation(row_id)

    return asyncio.run(_get())


def _all_rows(home: Path) -> list[dict[str, Any]]:
    if not (home / "state.db").exists():
        return []

    async def _get() -> list[dict[str, Any]]:
        async with StateDB() as db:
            return [db._row_to_dict(r) for r in await db.fetch_all("SELECT * FROM invocations", ())]

    return asyncio.run(_get())


def _remote_row(
    row_id: str,
    remote_id: str,
    *,
    caller: dict[str, Any],
    remote: str = "legbox",
    skill: str = "remote",
    started_at: float | None = None,
) -> None:
    async def _create() -> None:
        async with StateDB() as db:
            await db.create_invocation(
                {
                    "id": row_id,
                    "skill": skill,
                    "prompt": "look at the change",
                    "started_at": started_at or time.time(),
                    "status": "running",
                    "node_metadata": {
                        "action_kind": "agent",
                        "remote": remote,
                        "remote_invocation_id": remote_id,
                        "caller": caller,
                    },
                }
            )

    asyncio.run(_create())


def _dead_caller() -> dict[str, Any]:
    """The markers of a caller on this host whose process has ended since."""
    me = current_pid_markers()
    return {**me, "pid_create_time": me["pid_create_time"] - 1000.0}


def _manifest(home: Path, run_id: str) -> dict[str, Any]:
    return json.loads((home / "runs" / run_id / "run.json").read_text())


# -- li remote run keeps a record of the run while it runs ------------------------------------


def test_a_run_is_recorded_while_it_runs_and_closed_from_the_remotes_status(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_host(monkeypatch, statuses={INV: ["running", "completed"]})
    during: list[list[dict[str, Any]]] = []
    wait = remote_cli._wait

    def _watched(remote, inv_id, poll):
        during.append([row for row in _all_rows(home) if row["status"] == "running"])
        return wait(remote, inv_id, poll)

    monkeypatch.setattr(remote_cli, "_wait", _watched)
    assert remote_cli.run_remote(_run_args()) == 0

    (row,) = during[0]
    metadata = _metadata(row)
    assert row["skill"] == REMOTE_SKILL
    assert metadata["remote"] == "legbox" and metadata["remote_invocation_id"] == INV
    assert metadata["head"] == HEAD and metadata["repo"] == "lionagi"
    assert metadata["caller"]["pid"] == os.getpid()
    # Nothing the local kill and sweep paths would signal is recorded at the top level.
    assert not {"pid", "pgid", "pid_create_time"} & set(metadata)

    closed = _row(row["id"])
    assert closed["status"] == "completed"
    assert closed["status_reason_code"] == RunReasons.COMPLETED_OK
    assert closed["ended_at"] is not None
    manifest = _manifest(home, metadata["run_id"])
    assert manifest["kind"] == REMOTE_SKILL
    assert manifest["status"] == "completed" and manifest["remote_invocation_id"] == INV


def test_outputs_land_in_the_runs_artifacts_and_no_token_is_written_anywhere(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = b"findings"
    digest = hashlib.sha256(data).hexdigest()
    kept = [{"path": "out/report.md", "sha256": digest, "size": len(data)}]
    _fake_host(monkeypatch, outputs=kept, kept={digest: data})

    assert remote_cli.run_remote(_run_args(outputs=["out/report.md"], output_dir=None)) == 0

    (row,) = _all_rows(home)
    run_id = _metadata(row)["run_id"]
    assert (home / "runs" / run_id / "artifacts" / "out" / "report.md").read_bytes() == data
    assert _manifest(home, run_id)["outputs"] == kept
    # The token is in this process's environment; it reaches no file this run wrote. The
    # control file proves the same scan finds it where it is.
    control = home / "control"
    control.write_text(TOKEN)
    holding = [p for p in home.rglob("*") if p.is_file() and TOKEN.encode() in p.read_bytes()]
    assert holding == [control]


def test_a_launch_that_fails_leaves_a_failed_run_and_no_row(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    _fake_host(monkeypatch, leg_host=False)
    assert remote_cli.run_remote(_run_args()) == 1
    assert "is not a leg host" in capsys.readouterr().err
    (run_dir,) = (home / "runs").iterdir()
    manifest = _manifest(home, run_dir.name)
    assert manifest["status"] == "failed" and "is not a leg host" in manifest["error"]
    assert _all_rows(home) == []


def _kept_report(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    data = b"findings"
    digest = hashlib.sha256(data).hexdigest()
    kept = [{"path": "out/report.md", "sha256": digest, "size": len(data)}]
    _fake_host(monkeypatch, outputs=kept, kept={digest: data})
    return kept


def test_a_run_with_a_row_has_its_run_json_closed_once_by_the_row_close(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kept = _kept_report(monkeypatch)
    closes: list[tuple[str, dict[str, Any]]] = []
    close_manifest = record.close_manifest

    def _counted(run_id: str, status: str, **kwargs: Any) -> bool:
        closes.append((status, kwargs))
        return close_manifest(run_id, status, **kwargs)

    monkeypatch.setattr(record, "close_manifest", _counted)

    assert remote_cli.run_remote(_run_args(outputs=["out/report.md"], output_dir=None)) == 0

    (row,) = _all_rows(home)
    assert row["status"] == "completed"
    # One write, made by the row close, and it carries what only the normal path knows.
    assert closes == [("completed", {"outputs": kept, "error": None})]
    assert _manifest(home, _metadata(row)["run_id"])["outputs"] == kept


def test_a_run_whose_row_cannot_be_closed_still_records_its_outputs(
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    caplog: pytest.LogCaptureFixture,
) -> None:
    kept = _kept_report(monkeypatch)

    async def _refused(*args: Any, **kwargs: Any) -> bool:
        raise RuntimeError("database is locked")

    monkeypatch.setattr(record, "close_row", _refused)

    assert remote_cli.run_remote(_run_args(outputs=["out/report.md"], output_dir=None)) == 0

    (row,) = _all_rows(home)
    # The row is left for the next li remote command; the run.json is closed here.
    assert row["status"] == "running"
    manifest = _manifest(home, _metadata(row)["run_id"])
    assert manifest["status"] == "completed" and manifest["outputs"] == kept
    assert "was not closed (database is locked)" in capsys.readouterr().err + caplog.text


def test_closing_a_row_writes_the_outputs_and_error_it_is_given_to_the_run_json(
    home: Path,
) -> None:
    rec = record.start_run({"remote": "legbox", "remote_invocation_id": INV})
    _remote_row("aaaa0001aaaa0001", INV, caller=current_pid_markers())
    row = _row("aaaa0001aaaa0001")
    row["node_metadata"] = {**_metadata(row), "run_id": rec.run_id}
    outputs = [{"path": "gone.md", "error": "absent"}]

    async def _close() -> bool:
        async with StateDB() as db:
            return await record.close_row(
                db, row, "failed", actor="test", outputs=outputs, error="exit 3"
            )

    assert asyncio.run(_close()) is True
    assert _row("aaaa0001aaaa0001")["status"] == "failed"
    manifest = _manifest(home, rec.run_id)
    assert manifest["status"] == "failed"
    assert manifest["outputs"] == outputs and manifest["error"] == "exit 3"


def test_a_row_another_path_closed_has_its_run_json_closed_with_the_rows_status(
    home: Path,
) -> None:
    rec = record.start_run({"remote": "otherbox", "remote_invocation_id": INV})
    _remote_row("aaaa0001aaaa0001", INV, caller=current_pid_markers())
    # Another path closes the row first, through a row that names no run directory.
    earlier = _row("aaaa0001aaaa0001")
    row = {**earlier, "node_metadata": {**_metadata(earlier), "run_id": rec.run_id}}
    outputs = [{"path": "a.md"}]

    async def _close(target: dict[str, Any], status: str, **given: Any) -> bool:
        async with StateDB() as db:
            return await record.close_row(db, target, status, actor="test", **given)

    assert asyncio.run(_close(earlier, "cancelled")) is True
    assert _manifest(home, rec.run_id)["status"] == "running"

    assert asyncio.run(_close(row, "completed", outputs=outputs, error="exit 3")) is False
    assert _row("aaaa0001aaaa0001")["status"] == "cancelled"
    manifest = _manifest(home, rec.run_id)
    # The status the row holds, never the one this later close read from the remote.
    assert manifest["status"] == "cancelled"
    assert manifest["outputs"] == outputs and manifest["error"] == "exit 3"


class _UnmovedDB:
    """A store whose status update moves nothing, as when a transition is refused, and whose
    row reads *reads* when that is given; every other call goes to the real store."""

    def __init__(self, db: Any, reads: str | None = None) -> None:
        self._db = db
        self._reads = reads

    async def update_status(self, *args: Any, **kwargs: Any) -> bool:
        return False

    async def get_invocation(self, row_id: str) -> dict[str, Any]:
        found = await self._db.get_invocation(row_id)
        return found if self._reads is None else {**found, "status": self._reads}

    def __getattr__(self, name: str) -> Any:
        return getattr(self._db, name)


# None reads the real row, which runs; "pending" stands for any other status that is not terminal.
@pytest.mark.parametrize("reads", [None, "pending"])
@pytest.mark.parametrize("given", [{"outputs": [{"path": "a.md"}]}, {}])
def test_a_row_that_did_not_move_and_is_not_terminal_leaves_its_run_json_running(
    home: Path, caplog: pytest.LogCaptureFixture, given: dict[str, Any], reads: str | None
) -> None:
    rec = record.start_run({"remote": "legbox", "remote_invocation_id": INV})
    _remote_row("aaaa0001aaaa0001", INV, caller=current_pid_markers())
    row = _row("aaaa0001aaaa0001")
    row["node_metadata"] = {**_metadata(row), "run_id": rec.run_id}

    async def _close() -> bool:
        async with StateDB() as db:
            return await record.close_row(
                _UnmovedDB(db, reads), row, "completed", actor="test", **given
            )

    assert asyncio.run(_close()) is False
    assert _row("aaaa0001aaaa0001")["status"] == "running"
    manifest = _manifest(home, rec.run_id)
    assert (manifest["status"], manifest["ended_at"]) == ("running", None)
    named = f"run {rec.run_id}: run.json was not closed" in caplog.text
    assert named is bool(given)


@pytest.mark.parametrize(
    ("given", "warned"),
    [({"outputs": [{"path": "a.md"}]}, True), ({"error": "exit 3"}, True), ({}, False)],
)
def test_a_run_json_that_cannot_be_closed_is_named_when_it_was_to_carry_outputs_or_error(
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    given: dict[str, Any],
    warned: bool,
) -> None:
    _remote_row("aaaa0001aaaa0001", INV, caller=current_pid_markers())
    row = _row("aaaa0001aaaa0001")
    row["node_metadata"] = {**_metadata(row), "run_id": "no-such-run"}

    def _unwritable(run_id: str, status: str, **kwargs: Any) -> bool:
        raise OSError("no space left on device")

    monkeypatch.setattr(record, "close_manifest", _unwritable)

    async def _close() -> bool:
        async with StateDB() as db:
            return await record.close_row(db, row, "failed", actor="test", **given)

    assert asyncio.run(_close()) is True
    assert _row("aaaa0001aaaa0001")["status"] == "failed"
    assert ("run no-such-run: run.json was not closed" in caplog.text) is warned


class _AnsweringConnection:
    """Stands in for http.client.HTTPConnection: each request is answered 400 with ``detail``."""

    detail: Any = ""

    def __init__(self, host: str, port: int, timeout: float | None = None) -> None:
        self.sock = SimpleNamespace(getpeername=lambda: ("127.0.0.1", port))

    def connect(self) -> None:
        pass

    def request(self, method: str, path: str, body: Any = None, headers: Any = None) -> None:
        pass

    def getresponse(self) -> SimpleNamespace:
        body = json.dumps({"detail": self.detail}).encode()
        return SimpleNamespace(status=400, read=lambda: body)

    def close(self) -> None:
        pass


def test_a_failed_launch_keeps_no_escape_sequence_and_no_token_from_the_remotes_error(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    detail = f"bad request\x1b]52;c;aGk=\x07\x1b[2J for {TOKEN}"
    monkeypatch.setattr(_AnsweringConnection, "detail", detail)
    monkeypatch.setattr(remote_cli.http.client, "HTTPConnection", _AnsweringConnection)

    assert remote_cli.run_remote(_run_args()) == 1

    err = capsys.readouterr().err
    (run_dir,) = (home / "runs").iterdir()
    saved = _manifest(home, run_dir.name)["error"]
    for text in (err, saved):
        assert "answered HTTP 400: bad request" in text
        assert "\x1b" not in text and "\x07" not in text
        assert "\\x1b]52;c;aGk=\\x07\\x1b[2J" in text
        assert TOKEN not in text and "for [token]" in text
    # The same scan finds the token in a file that holds it.
    control = home / "control"
    control.write_text(TOKEN)
    holding = [p for p in home.rglob("*") if p.is_file() and TOKEN.encode() in p.read_bytes()]
    assert holding == [control]


def test_remote_text_escapes_controls_and_format_characters_and_keeps_letters() -> None:
    remote = remote_cli.Remote(
        "legbox", "http", "127.0.0.1", 1, "LIONAGI_REMOTE_LEGBOX_TOKEN", TOKEN
    )
    letters = "caf" + chr(0xE9) + " " + chr(0x4E2D) + chr(0x6587)
    sent = letters + chr(0x202E) + "x" + chr(0x2028) + "\n\t" + chr(0xD800)
    assert remote_cli._remote_text(remote, sent) == letters + "\\u202ex\\u2028\\n\\t\\ud800"
    assert remote_cli._remote_text(remote, {"code": 7}) == "{'code': 7}"
    assert remote_cli._remote_text(remote, "a" * 600) == "a" * 500 + "..."
    assert remote_cli._remote_text(remote, f"echo {TOKEN}") == "echo [token]"


def test_a_remotes_status_and_output_error_are_printed_escaped(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    remote = remote_cli.load_remote("legbox")
    stored = {"status": "fail\x1b[2Jed", "result": None}
    monkeypatch.setattr(remote_cli, "_call", lambda *args, **kwargs: stored)
    assert remote_cli._show_result(remote, INV)[0] == 1
    entries = [{"path": "out/a.md", "error": "gone\x1b]0;title\x07"}]
    assert remote_cli._fetch_outputs(remote, entries, ["out/a.md"], home) is False
    err = capsys.readouterr().err
    assert "\x1b" not in err and "\x07" not in err
    assert f"remote leg {INV} ended fail\\x1b[2Jed" in err
    assert "output out/a.md: not kept: gone\\x1b]0;title\\x07" in err


def test_an_interrupted_run_is_cancelled_and_its_row_closed_cancelled(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _fake_host(monkeypatch, statuses={INV: ["cancelled"]})

    def _interrupt(remote, inv_id, poll):
        raise KeyboardInterrupt

    monkeypatch.setattr(remote_cli, "_wait", _interrupt)
    assert remote_cli.run_remote(_run_args()) == 130
    assert ("POST", f"/api/invocations/{INV}/cancel") in seen
    (row,) = _all_rows(home)
    assert row["status"] == "cancelled"
    assert row["status_reason_code"] == RunReasons.CANCELLED_SIGINT


# -- whether the process that recorded a row is still there -----------------------------------


def test_a_callers_end_is_judged_by_its_pid_and_its_start_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    me = current_pid_markers()
    assert record.caller_gone({"caller": me}) is False
    # The pid now names a process started at another time: the caller is gone.
    assert record.caller_gone({"caller": _dead_caller()}) is True
    # Another host, or an incomplete identity, cannot be judged from here.
    assert record.caller_gone({"caller": {**me, "pid_host": "elsewhere.invalid"}}) is None
    assert record.caller_gone({"caller": {**me, "pid": None}}) is None
    assert record.caller_gone({"caller": {**me, "pid_create_time": None}}) is None
    assert record.caller_gone({}) is None
    monkeypatch.setattr(record, "process_create_time", lambda pid: ("gone", None))
    assert record.caller_gone({"caller": me}) is True


# -- the local sweeps leave a remote row alone ------------------------------------------------


def test_li_kill_loads_the_remote_record_only_on_the_remote_path() -> None:
    """Importing `li kill` leaves the remote-run record, and what it imports, unloaded."""
    probe = (
        "import sys\n"
        "import lionhub.serve.cli.kill\n"
        "import lionhub.orchestration.scheduler.lifecycle\n"
        "loaded = 'lionhub.serve.cli._remote_record' in sys.modules\n"
        "names = 'lionhub.orchestration._remote_names' in sys.modules\n"
        "print(loaded, names)\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", probe], capture_output=True, text=True, timeout=120, check=False
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.split() == ["False", "True"]


def test_the_lifecycle_reaper_leaves_a_remote_row_alone(home: Path) -> None:
    long_ago = time.time() - 10_000
    _remote_row("aaaa0001aaaa0001", "bbbb0001", caller=_dead_caller(), started_at=long_ago)
    # The control: the same row under another skill is reaped.
    _remote_row(
        "aaaa0002aaaa0002",
        "bbbb0002",
        caller=_dead_caller(),
        skill="launch:agent",
        started_at=long_ago,
    )
    reaped = asyncio.run(
        lifecycle.reap_stale_invocations(deadline_seconds=1, zero_session_grace_seconds=1)
    )
    assert reaped == 1
    assert _row("aaaa0001aaaa0001")["status"] == "running"
    assert _row("aaaa0002aaaa0002")["status"] == "timed_out"


def test_the_stale_sweep_leaves_a_remote_row_alone(
    home: Path, caplog: pytest.LogCaptureFixture
) -> None:
    long_ago = time.time() - 10_000
    _remote_row("aaaa0001aaaa0001", "bbbb0001", caller=_dead_caller(), started_at=long_ago)
    _remote_row(
        "aaaa0002aaaa0002",
        "bbbb0002",
        caller=_dead_caller(),
        skill="launch:agent",
        started_at=long_ago,
    )
    assert asyncio.run(kill_cli._do_kill_all_stale(threshold_seconds=0)) == 0
    assert "1 running remote run row(s) were not swept" in caplog.text
    assert _row("aaaa0001aaaa0001")["status"] == "running"
    assert _row("aaaa0002aaaa0002")["status"] == "cancelled"


# -- li kill reaches the run on its remote, or refuses ---------------------------------------


def test_li_kill_cancels_the_remote_run_and_closes_its_row(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _remote_row("aaaa0001aaaa0001", INV, caller=current_pid_markers())
    seen = _fake_host(monkeypatch, statuses={INV: ["running", "cancelled"]})
    monkeypatch.setattr(remote_cli.time, "sleep", lambda seconds: None)

    assert asyncio.run(kill_cli._do_kill("aaaa0001aaaa0001")) == 0

    assert seen[0] == ("POST", f"/api/invocations/{INV}/cancel")
    row = _row("aaaa0001aaaa0001")
    assert row["status"] == "cancelled"
    assert row["status_reason_code"] == RunReasons.CANCELLED_MANUAL_KILL


def test_li_kill_without_the_remotes_token_stops_nothing_and_says_so(
    home: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _remote_row("aaaa0001aaaa0001", INV, caller=current_pid_markers())
    seen = _fake_host(monkeypatch)
    monkeypatch.delenv("LIONAGI_REMOTE_LEGBOX_TOKEN")

    assert asyncio.run(kill_cli._do_kill("aaaa0001aaaa0001")) == 1

    assert "was not stopped" in caplog.text
    assert seen == []
    assert _row("aaaa0001aaaa0001")["status"] == "running"


def test_li_kill_of_a_run_that_does_not_end_leaves_its_row_running(
    home: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _remote_row("aaaa0001aaaa0001", INV, caller=current_pid_markers())
    seen = _fake_host(monkeypatch, statuses={INV: ["running"]})
    row = _row("aaaa0001aaaa0001")
    row["node_metadata"] = _metadata(row)

    async def _kill() -> int:
        async with StateDB() as db:
            return await remote_cli.kill_remote_row(db, row, wait_seconds=0, poll=0)

    assert asyncio.run(_kill()) == 1
    assert "had not ended" in caplog.text
    assert seen[0] == ("POST", f"/api/invocations/{INV}/cancel")
    assert _row("aaaa0001aaaa0001")["status"] == "running"


def test_a_kill_preview_of_a_remote_run_names_the_cancel_and_sends_nothing(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    _remote_row("aaaa0001aaaa0001", INV, caller=current_pid_markers())
    seen = _fake_host(monkeypatch)
    assert (
        asyncio.run(
            kill_cli._do_kill_preview("aaaa0001aaaa0001", recursive=False, grace_seconds=5.0)
        )
        == 0
    )
    assert f"would ask remote 'legbox' to cancel {INV}" in capsys.readouterr().out
    assert seen == []
    assert _row("aaaa0001aaaa0001")["status"] == "running"


# -- a row whose caller has died closes from the remote's record ------------------------------


def test_li_remote_closes_rows_whose_caller_died_from_the_remotes_record(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    dead = _dead_caller()
    _remote_row("aaaa0001aaaa0001", "bbbb0001", caller=dead)  # ended on the remote
    _remote_row("aaaa0002aaaa0002", "bbbb0002", caller=dead)  # the remote has no record
    _remote_row("aaaa0003aaaa0003", "bbbb0003", caller=current_pid_markers())  # caller alive
    _remote_row("aaaa0004aaaa0004", "bbbb0004", caller=dead)  # still running there
    _remote_row("aaaa0005aaaa0005", "bbbb0005", caller=dead, remote="otherbox")
    seen = _fake_host(
        monkeypatch,
        statuses={"bbbb0001": ["completed"], "bbbb0004": ["running"]},
        unknown=("bbbb0002",),
    )

    remote_cli._settle_orphans(remote_cli.load_remote("legbox"))

    assert {path for _method, path in seen} == {
        "/api/invocations/bbbb0001",
        "/api/invocations/bbbb0002",
        "/api/invocations/bbbb0004",
    }
    # Reading only: a remote run is never cancelled because its caller died.
    assert {method for method, _path in seen} == {"GET"}
    assert _row("aaaa0001aaaa0001")["status"] == "completed"
    failed = _row("aaaa0002aaaa0002")
    assert failed["status"] == "failed"
    assert failed["status_reason_code"] == RunReasons.FAILED_EXCEPTION
    assert _row("aaaa0003aaaa0003")["status"] == "running"
    assert _row("aaaa0004aaaa0004")["status"] == "running"
    assert _row("aaaa0005aaaa0005")["status"] == "running"
    err = capsys.readouterr().err
    assert "bbbb0001: closed completed" in err and "bbbb0002: closed failed" in err


# -- the request asked for goes first, and the sweep of earlier runs is bounded ---------------


@pytest.mark.parametrize(
    ("action", "first"),
    [
        ("cancel", ("POST", f"/api/invocations/{INV}/cancel")),
        ("status", ("GET", f"/api/invocations/{INV}")),
        ("output", ("GET", f"/api/launches/{INV}/result")),
    ],
)
def test_the_request_asked_for_is_sent_before_earlier_runs_are_swept(
    home: Path, monkeypatch: pytest.MonkeyPatch, action: str, first: tuple[str, str]
) -> None:
    _remote_row("aaaa0001aaaa0001", "bbbb0001", caller=_dead_caller())
    seen = _fake_host(monkeypatch, statuses={"bbbb0001": ["completed"], INV: ["completed"]})
    args = argparse.Namespace(remote="legbox", remote_action=action, invocation_id=INV)

    assert remote_cli.run_remote(args) == 0

    assert seen[0] == first
    assert ("GET", "/api/invocations/bbbb0001") in seen[1:]
    assert _row("aaaa0001aaaa0001")["status"] == "completed"


def test_the_sweep_reads_no_row_once_its_time_is_spent(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _remote_row("aaaa0001aaaa0001", "bbbb0001", caller=_dead_caller())
    seen = _fake_host(monkeypatch, statuses={"bbbb0001": ["completed"]})
    monkeypatch.setattr(remote_cli, "_SWEEP_SECONDS", 0.0)

    remote_cli._settle_orphans(remote_cli.load_remote("legbox"))

    assert seen == []
    # Left running for the next command to read.
    assert _row("aaaa0001aaaa0001")["status"] == "running"


def test_each_read_of_the_sweep_is_bounded_by_the_time_left(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _remote_row("aaaa0001aaaa0001", "bbbb0001", caller=_dead_caller())
    _remote_row("aaaa0002aaaa0002", "bbbb0002", caller=_dead_caller())
    _fake_host(monkeypatch, statuses={"bbbb0001": ["running"], "bbbb0002": ["running"]})
    answer = remote_cli._call
    timeouts: list[float] = []

    def _timed(remote, method, path, body=None, **kwargs):
        timeouts.append(kwargs["timeout"])
        return answer(remote, method, path, body, **kwargs)

    monkeypatch.setattr(remote_cli, "_call", _timed)

    remote_cli._settle_orphans(remote_cli.load_remote("legbox"))

    assert len(timeouts) == 2
    assert all(0 < left <= remote_cli._SWEEP_SECONDS for left in timeouts)
    assert timeouts[1] <= timeouts[0]


def test_a_request_opens_its_connection_with_the_timeout_it_was_given(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[float | None] = []

    class _Refusing:
        def __init__(self, host: str, port: int, timeout: float | None = None) -> None:
            opened.append(timeout)

        def connect(self) -> None:
            raise OSError("connection refused")

        def close(self) -> None:
            pass

    monkeypatch.setattr(remote_cli.http.client, "HTTPConnection", _Refusing)
    remote = remote_cli.load_remote("legbox")
    for timeout in (2.5, None):
        kwargs = {} if timeout is None else {"timeout": timeout}
        with pytest.raises(remote_cli.RemoteError, match="cannot reach"):
            remote_cli._call(remote, "GET", f"/api/invocations/{INV}", **kwargs)
    assert opened == [2.5, remote_cli._TIMEOUT_SECONDS]
