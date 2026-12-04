# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""``li session`` on its two channels (ADR-0143): the human commands, and the machine results
for list, show and end. start and resume need the caller's terminal and have none."""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import time
from types import SimpleNamespace

import pytest

from lionhub.serve.mcp.verbs import ABSENT, VERBS
from lionhub.state.db import StateDB

cli_main = importlib.import_module("lionhub.serve.cli.main")


@pytest.fixture
def store(tmp_path, monkeypatch):
    path = tmp_path / "state.db"
    monkeypatch.setattr("lionhub.state.db.DEFAULT_DB_PATH", path)
    monkeypatch.setattr("lionhub.state.db.settings", SimpleNamespace(LIONAGI_STATE_DB_URL=None))
    return path


def _machine(capfd, *argv: str) -> dict:
    capfd.readouterr()
    assert cli_main.main([*argv, "--machine"]) == 0
    return json.loads(capfd.readouterr().out.splitlines()[0])


def _insert(path, **values) -> None:
    async def go():
        row = {
            "id": os.urandom(8).hex(),
            "name": "work",
            "provider": "claude_code",
            "model": "sonnet",
            "account": "alpha",
            "cwd": "/srv/work",
            "terminal": "/dev/ttys001",
            "started_at": time.time() - 60,
            "updated_at": time.time() - 60,
            **values,
        }
        columns = ", ".join(row)
        params = ", ".join(f":{key}" for key in row)
        async with StateDB(path) as db:
            await db.execute(f"INSERT INTO interactive_sessions ({columns}) VALUES ({params})", row)

    asyncio.run(go())


def _live_holder() -> tuple[int, float]:
    from lionagi.ln._proc import process_create_time

    return os.getpid(), process_create_time(os.getpid())[1]


@pytest.mark.parametrize("sub", ["start", "resume"])
def test_start_and_resume_have_no_machine_result(capfd, sub):
    envelope = _machine(capfd, "session", sub, "work")
    assert envelope["ok"] is False
    assert envelope["error"]["kind"] == "unavailable"
    assert "terminal" in envelope["error"]["message"]


def test_the_mcp_surface_offers_list_show_and_end_only():
    assert {"session.list", "session.show", "session.end"} <= set(VERBS)
    absent = {a.name: a for a in ABSENT}
    for name in ("session.start", "session.resume"):
        assert name not in VERBS
        assert "terminal" in absent[name].reason


def test_list_without_a_store_says_nothing_has_been_recorded(capfd, store):
    envelope = _machine(capfd, "session", "list")
    sessions = envelope["data"]["sessions"]
    assert (sessions["available"], sessions["reason_code"]) == (False, "not_found")
    assert not store.exists()


def test_list_and_show_report_a_live_session(capfd, store):
    holder, started = _live_holder()
    _insert(store, holder_pid=holder, holder_started=started, provider_session_id="c-1")
    listed = _machine(capfd, "session", "list")["data"]["sessions"]
    assert listed["available"] is True
    (row,) = listed["value"]
    assert (row["name"], row["state"], row["account"]) == ("work", "starting", "alpha")
    shown = _machine(capfd, "session", "show", "work")["data"]
    assert (shown["provider_session_id"], shown["terminal"]) == ("c-1", "/dev/ttys001")
    assert "holder_pid" not in shown and "id" not in shown


def test_a_machine_read_reports_a_dead_session_without_writing(capfd, store):
    _insert(store, holder_pid=999_999, holder_started=1.0, pid=999_998, pid_started=1.0)
    listed = _machine(capfd, "session", "list", "--all")["data"]["sessions"]["value"]
    (row,) = listed
    assert (row["state"], row["end_reason"], row["end_recorded"]) == (
        "ended",
        "found_dead",
        False,
    )

    async def stored():
        async with StateDB(store) as db:
            return await db.fetch_one("SELECT ended_at FROM interactive_sessions")

    assert asyncio.run(stored())["ended_at"] is None


def test_show_of_an_unknown_name_is_not_found(capfd, store):
    _insert(store, name="other", ended_at=time.time(), end_reason="exited")
    envelope = _machine(capfd, "session", "show", "work")
    assert envelope["error"]["kind"] == "not_found"


def test_a_bad_name_is_invalid_input(capfd, store):
    envelope = _machine(capfd, "session", "show", "Not A Name")
    assert envelope["error"]["kind"] == "invalid_input"


def test_end_on_the_machine_channel_records_a_dead_session_as_found_dead(capfd, store):
    _insert(store, holder_pid=999_999, holder_started=1.0, pid=999_998, pid_started=1.0)
    data = _machine(capfd, "session", "end", "work")["data"]
    assert (data["ended"], data["outcome"]) == (False, "found_dead")
    assert data["session"]["end_reason"] == "found_dead"


def test_end_without_a_store_is_not_found(capfd, store):
    envelope = _machine(capfd, "session", "end", "work")
    assert envelope["error"]["kind"] == "not_found"
    assert not store.exists()


def test_start_without_a_terminal_refuses(capfd, store, monkeypatch):
    monkeypatch.setattr("os.isatty", lambda fd: False)
    assert cli_main.main(["session", "start", "work", "-a", "worker"]) == 1
    captured = capfd.readouterr()
    assert "needs a terminal" in captured.out + captured.err
    assert not store.exists()


def test_the_human_list_and_show(capfd, store):
    holder, started = _live_holder()
    _insert(store, holder_pid=holder, holder_started=started)
    capfd.readouterr()
    assert cli_main.main(["session", "list"]) == 0
    out = capfd.readouterr().out
    assert "work" in out and "claude_code/sonnet" in out and "alpha" in out
    assert cli_main.main(["session", "show", "work"]) == 0
    assert "account:" in capfd.readouterr().out


def test_monitor_shows_live_sessions_on_both_channels(capfd, store):
    holder, started = _live_holder()
    _insert(store, holder_pid=holder, holder_started=started)
    data = _machine(capfd, "monitor")["data"]
    sessions = data["interactive_sessions"]
    assert sessions["available"] is True
    assert [row["name"] for row in sessions["value"]] == ["work"]

    from lionhub.serve.cli.monitor import _run_table

    table = asyncio.run(_run_table(since=None, entity_type=None, project=None))
    assert "sessions: work (claude_code/sonnet, alpha) starting" in table
