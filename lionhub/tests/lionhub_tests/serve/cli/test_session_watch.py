# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""``li session watch`` and ``li session note`` (ADR-0143 D9, D10).

A watch pass reads a session's messages from a team inbox or a command, and hands the live
session one wake through a delivery command. These tests drive real team files and a
stand-in delivery command that records what it was given, and can fail or hang.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from lionhub.agent.interactive_sessions import InteractiveSessionError
from lionhub.serve.cli import session_watch as watch
from lionhub.serve.cli import team
from lionhub.serve.mcp.verbs import ABSENT, VERBS
from lionhub.state.db import StateDB

cli_main = importlib.import_module("lionhub.serve.cli.main")

DELIVER = """\
import json, os, sys, time
out = sys.argv[1]
prompt = sys.stdin.read()
with open(out, "a", encoding="utf-8") as f:
    f.write(json.dumps({"argv": sys.argv[2:], "stdin": prompt}) + "\\n")
mode = os.environ.get("DELIVER_MODE", "ok")
if mode == "fail":
    sys.stderr.write("no such pane\\nsecond line\\n")
    sys.exit(3)
if mode == "hang":
    time.sleep(30)
"""


@pytest.fixture
def env(tmp_path, monkeypatch):
    path = tmp_path / "state.db"
    monkeypatch.setattr("lionhub.state.db.DEFAULT_DB_PATH", path)
    monkeypatch.setattr("lionhub.state.db.settings", SimpleNamespace(LIONAGI_STATE_DB_URL=None))
    teams = tmp_path / "teams"
    teams.mkdir()
    monkeypatch.setattr(team, "TEAMS_DIR", teams)
    script = tmp_path / "deliver.py"
    script.write_text(DELIVER, encoding="utf-8")
    out = tmp_path / "delivered.jsonl"
    monkeypatch.delenv("DELIVER_MODE", raising=False)
    return SimpleNamespace(
        db=path,
        teams=teams,
        out=out,
        deliver=[sys.executable, str(script), str(out)],
        store=lambda: StateDB(path),
        tmp=tmp_path,
    )


def _run(coro):
    return asyncio.run(coro)


def _me() -> tuple[int, float]:
    from lionagi.ln._proc import process_create_time

    return os.getpid(), process_create_time(os.getpid())[1]


def _session(env, **values) -> None:
    """A session named work whose program is this test process, so it reads as live."""
    pid, started = _me()

    async def go():
        row = {
            "id": os.urandom(8).hex(),
            "name": "work",
            "provider": "claude_code",
            "model": "sonnet",
            "cwd": "/srv/work",
            "terminal": "/dev/ttys004",
            "provider_session_id": "conv-1",
            "holder_pid": pid,
            "holder_started": started,
            "pid": pid,
            "pid_started": started,
            "started_at": time.time() - 60,
            "updated_at": time.time() - 60,
            **values,
        }
        columns = ", ".join(row)
        params = ", ".join(f":{key}" for key in row)
        async with StateDB(env.db) as db:
            await db.execute(f"INSERT INTO interactive_sessions ({columns}) VALUES ({params})", row)

    _run(go())


def _team(env, *messages: dict) -> None:
    data = {"id": "t1", "name": "crew", "members": ["work", "boss"], "messages": list(messages)}
    (env.teams / "t1.json").write_text(json.dumps(data), encoding="utf-8")


def _messages(env) -> list[dict]:
    return json.loads((env.teams / "t1.json").read_text(encoding="utf-8"))["messages"]


def _send(env, content: str, *, sender: str = "boss", to="work") -> dict:
    message = team._build_message(sender, to, content)
    existing = _messages(env) if (env.teams / "t1.json").exists() else []
    _team(env, *existing, message)
    return message


def _delivered(env) -> list[dict]:
    if not env.out.exists():
        return []
    return [json.loads(line) for line in env.out.read_text(encoding="utf-8").splitlines()]


def _pass(env, source: str = "team:crew/work", **options):
    options.setdefault("deliver", env.deliver)
    return _run(watch.watch_pass("work", watch.parse_source(source), store=env.store, **options))


def _watch_row(env, source: str = "team:crew/work") -> dict:
    async def go():
        async with StateDB(env.db) as db:
            row = await db.fetch_one(
                "SELECT * FROM interactive_session_watches WHERE session = 'work' AND source = :s",
                {"s": source},
            )
            return dict(row) if row else {}

    return _run(go())


# ---- a pass -----------------------------------------------------------------------------


def test_a_pass_wakes_the_session_with_ids_and_senders_and_never_a_body(env):
    _session(env)
    first = _send(env, "SECRET BODY one")
    second = _send(env, "SECRET BODY two", to="*")
    _send(env, "for someone else", to="boss")
    before = _messages(env)

    result = _pass(env)

    assert result["result"] == "delivered"
    assert result["delivered"] == [first["id"], second["id"]]
    (call,) = _delivered(env)
    assert call["stdin"] == (
        f"[inbox] 2 new for work: {first['id']} from boss, {second['id']} from boss\n"
    )
    assert "SECRET" not in call["stdin"]
    assert _messages(env) == before, "the watcher must never mark a team message read"
    row = _watch_row(env)
    assert (row["heartbeat_result"], row["heartbeat_delivered"]) == ("delivered", 2)
    assert row["intent"] is None and row["holder_pid"] is None


def test_the_next_pass_delivers_only_what_is_new_and_an_empty_one_is_idle(env):
    _session(env)
    _send(env, "one")
    _pass(env)
    later = _send(env, "two")
    assert _pass(env)["delivered"] == [later["id"]]
    assert _pass(env)["result"] == "idle"
    assert len(_delivered(env)) == 2
    assert _watch_row(env)["heartbeat_result"] == "idle"


def test_a_message_the_session_has_read_passes_the_cursor_without_a_wake(env):
    _session(env)
    message = _send(env, "already seen")
    _team(env, {**message, "read_by": {"work": "2026-12-03T00:00:00+00:00"}})
    assert _pass(env)["result"] == "idle"
    assert _delivered(env) == []
    assert _watch_row(env)["last_id"] == message["id"]


def test_a_session_that_is_not_live_gets_no_wake_and_the_cursor_stays(env):
    _session(env, ended_at=time.time() - 5, end_reason="exited")
    _send(env, "one")
    assert _pass(env)["result"] == "not_live"
    assert _delivered(env) == []
    row = _watch_row(env)
    assert (row["last_id"], row["heartbeat_result"]) == (None, "not_live")


def test_an_unknown_session_is_not_found(env):
    _send(env, "one")
    with pytest.raises(InteractiveSessionError) as caught:
        _pass(env)
    assert caught.value.kind == "not_found"


# ---- failure, timeout, crash --------------------------------------------------------------


def test_a_failed_delivery_fails_the_pass_records_the_error_and_keeps_the_cursor(env, monkeypatch):
    _session(env)
    message = _send(env, "one")
    monkeypatch.setenv("DELIVER_MODE", "fail")
    result = _pass(env)
    assert result["result"] == "failed"
    assert result["error"] == "the delivery command exited 3: no such pane"
    row = _watch_row(env)
    assert (row["last_id"], row["heartbeat_result"]) == (None, "failed")
    assert row["last_error"] == result["error"]

    monkeypatch.setenv("DELIVER_MODE", "ok")
    retried = _pass(env)
    assert (retried["result"], retried["delivered"]) == ("delivered", [message["id"]])
    assert _delivered(env)[-1]["stdin"].endswith(" (repeat)\n")
    row = _watch_row(env)
    assert (row["last_id"], row["last_error"]) == (message["id"], None)


def test_a_delivery_that_hangs_is_cut_at_the_timeout(env, monkeypatch):
    _session(env)
    _send(env, "one")
    monkeypatch.setenv("DELIVER_MODE", "hang")
    started = time.monotonic()
    result = _pass(env, timeout=0.5)
    assert time.monotonic() - started < 10
    assert result["error"] == "the delivery command ran past 0.5 s"
    assert _watch_row(env)["last_id"] is None


def test_a_crash_between_delivery_and_commit_repeats_the_wake_once_marked_repeat(env, monkeypatch):
    _session(env)
    message = _send(env, "one")
    real = watch._beat

    async def die_before_the_commit(db, session, key, result, *args, **kwargs):
        if result == "delivered":
            raise RuntimeError("the watcher died here")
        return await real(db, session, key, result, *args, **kwargs)

    monkeypatch.setattr(watch, "_beat", die_before_the_commit)
    with pytest.raises(RuntimeError, match="died here"):
        _pass(env)
    monkeypatch.setattr(watch, "_beat", real)
    assert json.loads(_watch_row(env)["intent"])["last_id"] == message["id"]

    later = _send(env, "two")
    again = _pass(env)
    assert again["delivered"] == [message["id"], later["id"]]
    assert again["repeat"] is True
    assert _delivered(env)[-1]["stdin"].endswith(" (repeat)\n")
    assert _pass(env)["result"] == "idle", "the repeat is delivered once"
    assert len(_delivered(env)) == 2


def test_min_interval_holds_across_separate_passes(env):
    _session(env)
    _send(env, "one")
    assert _pass(env, min_interval=3600)["result"] == "delivered"
    _send(env, "two")
    assert _pass(env, min_interval=3600)["result"] == "deferred"
    assert len(_delivered(env)) == 1
    assert _watch_row(env)["heartbeat_result"] == "deferred"
    assert _pass(env)["result"] == "delivered"


def test_a_failed_delivery_is_retried_no_sooner_than_min_interval(env, monkeypatch):
    _session(env)
    message = _send(env, "one")
    monkeypatch.setenv("DELIVER_MODE", "fail")
    results = [_pass(env, min_interval=3600)["result"] for _ in range(3)]
    assert results == ["failed", "deferred", "deferred"]
    assert len(_delivered(env)) == 1, "a broken delivery command runs once per interval"
    assert _watch_row(env)["last_error"] == "the delivery command exited 3: no such pane"

    monkeypatch.setenv("DELIVER_MODE", "ok")
    retried = _pass(env)
    assert (retried["result"], retried["delivered"]) == ("delivered", [message["id"]])
    assert retried["repeat"] is True


# ---- one watcher --------------------------------------------------------------------------


def _hold(env, pid: int, started: float) -> None:
    async def go():
        async with StateDB(env.db) as db:
            await db.execute(
                "INSERT INTO interactive_session_watches (session, source, holder_pid, "
                "holder_started, updated_at) VALUES ('work', 'team:crew/work', :p, :s, :n)",
                {"p": pid, "s": started, "n": time.time()},
            )

    _run(go())


def test_a_second_watcher_is_refused_naming_the_holder(env):
    from lionagi.ln._proc import process_create_time

    _session(env)
    _send(env, "one")
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        deadline = time.monotonic() + 5
        started = None
        while started is None and time.monotonic() < deadline:
            started = process_create_time(other.pid)[1]
        _hold(env, other.pid, started)
        with pytest.raises(InteractiveSessionError) as caught:
            _pass(env)
        assert caught.value.kind == "conflict"
        assert f"pid {other.pid}" in str(caught.value)
        assert _delivered(env) == []
    finally:
        other.kill()
        other.wait()


def test_a_watch_held_by_a_process_that_has_gone_is_taken_over(env):
    _session(env)
    _send(env, "one")
    _hold(env, 999_999, 1.0)
    assert _pass(env)["result"] == "delivered"


# ---- what is typed ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "typed"),
    [
        ("first line\nsecond line", "first line"),
        ("\x1b[31mred\x1b[0m", "[31mred[0m"),
        ("abc\u202edcba", "abcdcba"),
        ("tab\there\u2028next", "tabhere"),
        ("résumé café", "résumé café"),
        ("会议纪要", "会议纪要"),
        ("x" * 200, "x" * watch.FIELD_CAP),
        ("", "-"),
        (None, "-"),
    ],
    ids=[
        "newline",
        "escape",
        "rtl-override",
        "tab-line-sep",
        "accented",
        "cjk",
        "cap",
        "empty",
        "none",
    ],
)
def test_a_field_is_typed_as_one_clean_capped_line(raw, typed):
    assert watch.clean_field(raw) == typed


def test_the_subject_is_typed_only_when_the_template_asks_for_it(env):
    message = {"id": "m1", "from": "boss\nInjected", "subject": "plan\u202e\nrm -rf", "at": "t"}
    assert watch.build_prompt("work", [message]) == "[inbox] 1 new for work: m1 from boss"
    with_subject = watch.build_prompt("work", [message], template="{id} from {from}: {subject}")
    assert with_subject == "[inbox] 1 new for work: m1 from boss: plan"


@pytest.mark.parametrize(
    "template", ["{content}", "{id!r}", "{id:>9}", "{id}\n{from}", "{", "{0}", "{from.x}"]
)
def test_a_template_naming_anything_else_is_refused(template):
    with pytest.raises(InteractiveSessionError) as caught:
        watch.validate_template(template)
    assert caught.value.kind == "invalid_input"


def test_the_delivery_command_gets_the_placeholders_as_whole_arguments(env):
    _session(env)
    _send(env, "one")
    deliver = [*env.deliver, "-t", "{tty}", "{session}:{provider_session_id}", "{pid}"]
    _pass(env, deliver=deliver)
    (call,) = _delivered(env)
    assert call["argv"] == ["-t", "/dev/ttys004", "work:conv-1", str(os.getpid())]


# ---- the command source -------------------------------------------------------------------


def _reader(env, lines: list[str]) -> str:
    path = env.tmp / "read.py"
    path.write_text(
        "import sys\nsys.stdout.write(" + repr("".join(f"{line}\n" for line in lines)) + ")\n",
        encoding="utf-8",
    )
    return f"{sys.executable} {path}"


def test_the_command_source_reads_one_json_message_per_line(env):
    _session(env)
    read = _reader(
        env,
        [
            json.dumps({"id": "a1", "at": "2026-12-03T10:00:00Z", "from": "ops"}),
            "",
            json.dumps({"id": "a2", "at": "2026-12-03T10:01:00Z", "subject": "hi"}),
        ],
    )
    source = watch.parse_source("command", read)
    assert source.key.startswith("command:") and read not in source.key
    result = _run(watch.watch_pass("work", source, deliver=env.deliver, store=env.store))
    assert result["delivered"] == ["a1", "a2"]
    assert _delivered(env)[0]["stdin"] == "[inbox] 2 new for work: a1 from ops, a2 from -\n"


@pytest.mark.parametrize(
    "line",
    ["not json", json.dumps(["a"]), json.dumps({"id": "a"}), json.dumps({"id": 1, "at": "t"})],
    ids=["not-json", "not-object", "no-at", "id-not-text"],
)
def test_a_malformed_line_fails_the_pass_and_moves_nothing(env, line):
    _session(env)
    good = json.dumps({"id": "a1", "at": "t1"})
    source = watch.parse_source("command", _reader(env, [good, line]))
    result = _run(watch.watch_pass("work", source, deliver=env.deliver, store=env.store))
    assert result["result"] == "failed"
    assert "line 2" in result["error"]
    assert _delivered(env) == []
    assert _watch_row(env, source.key)["last_id"] is None


@pytest.mark.parametrize(
    ("spec", "read"),
    [
        ("team:crew", None),
        ("team:/work", None),
        ("inbox", None),
        ("command", None),
        ("team:a/b", "x"),
    ],
)
def test_a_source_that_is_not_one_is_refused(spec, read):
    with pytest.raises(InteractiveSessionError) as caught:
        watch.parse_source(spec, read)
    assert caught.value.kind == "invalid_input"


# ---- the note -----------------------------------------------------------------------------


def test_the_note_is_versioned_and_a_stale_writer_is_refused(env):
    _session(env)

    async def go():
        async with StateDB(env.db) as db:
            with pytest.raises(InteractiveSessionError) as missing:
                await watch.read_note(db, "work")
            assert missing.value.kind == "not_found"
            assert (await watch.write_note(db, "work", "v1", expected_version=0))["version"] == 1
            assert (await watch.write_note(db, "work", "v2", expected_version=1))["version"] == 2
            with pytest.raises(InteractiveSessionError) as stale:
                await watch.write_note(db, "work", "lost", expected_version=1)
            assert stale.value.kind == "conflict"
            assert "version 2" in str(stale.value)
            assert (await watch.write_note(db, "work", "v3"))["version"] == 3
            note = await watch.read_note(db, "work")
            assert (note["version"], note["text"]) == (3, "v3")
            with pytest.raises(InteractiveSessionError) as unknown:
                await watch.write_note(db, "nobody", "x")
            assert unknown.value.kind == "not_found"

    _run(go())


def test_two_writers_of_one_version_cannot_both_land(env, monkeypatch):
    """The second writer read the same version as the first: its insert collides."""
    _session(env)

    async def go():
        async with StateDB(env.db) as db:
            await watch.write_note(db, "work", "v1")

            async def stale_version(db, name):
                return 0

            monkeypatch.setattr(watch, "_note_version", stale_version)
            with pytest.raises(InteractiveSessionError) as caught:
                await watch.write_note(db, "work", "other")
            assert caught.value.kind == "conflict"

    _run(go())


# ---- the command line, monitor and the other surfaces -------------------------------------


def test_li_session_watch_once_prints_the_wake_without_a_delivery_command(env, capfd):
    _session(env)
    message = _send(env, "one")
    assert cli_main.main(["session", "watch", "work", "--source", "team:crew/work", "--once"]) == 0
    out = capfd.readouterr().out
    assert f"[inbox] 1 new for work: {message['id']} from boss" in out
    assert f"work <- team:crew/work: delivered 1 ({message['id']})" in out


def test_li_session_watch_once_exits_1_when_the_delivery_fails(env, monkeypatch):
    _session(env)
    _send(env, "one")
    monkeypatch.setenv("DELIVER_MODE", "fail")
    argv = ["session", "watch", "work", "--source", "team:crew/work", "--once"]
    deliver = " ".join(env.deliver)
    assert cli_main.main([*argv, "--deliver", deliver]) == 1


def test_li_session_note_sets_and_prints_the_note(env, capfd):
    _session(env)
    text = env.tmp / "note.md"
    text.write_text("posture: watching\n", encoding="utf-8")
    assert cli_main.main(["session", "note", "work", "--set", str(text)]) == 0
    assert "version 1" in capfd.readouterr().out
    assert (
        cli_main.main(["session", "note", "work", "--set", str(text), "--expected-version", "0"])
        == 1
    )
    capfd.readouterr()
    assert cli_main.main(["session", "note", "work"]) == 0
    assert capfd.readouterr().out == "posture: watching\n"


def test_monitor_shows_each_watch_heartbeat(env):
    from lionhub.serve.cli import monitor

    _session(env)
    _send(env, "one")
    _send(env, "two")
    _pass(env)

    async def go():
        async with StateDB(env.db) as db:
            return await monitor._gather_live_sessions(db)

    (row,) = _run(go())
    (beat,) = row["watches"]
    assert (beat["source"], beat["result"], beat["delivered"]) == ("team:crew/work", "delivered", 2)
    line = monitor._format_session_line([row])
    assert "watch team:crew/work delivered 2, " in line


@pytest.mark.parametrize("sub", ["watch", "note"])
def test_watch_and_note_have_no_machine_result_and_are_absent_from_mcp(capfd, sub):
    capfd.readouterr()
    assert cli_main.main(["session", sub, "work", "--machine"]) == 0
    envelope = json.loads(capfd.readouterr().out.splitlines()[0])
    assert (envelope["ok"], envelope["error"]["kind"]) == (False, "unavailable")
    assert f"session.{sub}" not in VERBS
    assert f"session.{sub}" in {absent.name for absent in ABSENT}


def test_the_watch_is_absent_from_mcp_because_it_runs_commands():
    (absent,) = [a for a in ABSENT if a.name == "session.watch"]
    assert "commands" in absent.reason


def test_a_read_only_store_without_the_watch_table_reads_as_no_watches(env):
    _session(env)

    async def go():
        async with StateDB(env.db) as db:
            await db.execute("DROP TABLE interactive_session_watches")
        async with StateDB(env.db, readonly=True) as db:
            return await watch.watches_for(db, ["work"])

    assert _run(go()) == {}


def test_the_watch_table_holds_no_command_text(env):
    _session(env)
    read = _reader(env, [json.dumps({"id": "a1", "at": "t1"})])
    source = watch.parse_source("command", read)
    _run(watch.watch_pass("work", source, deliver=env.deliver, store=env.store))
    row = _watch_row(env, source.key)
    assert all(str(env.tmp) not in str(value) for value in row.values())
    assert Path(env.tmp / "read.py").exists()
