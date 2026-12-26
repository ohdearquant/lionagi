# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Named interactive sessions (ADR-0143). A stand-in provider program on PATH records its
argv and environment; sessions are recorded in a store under the test's own directory. The
stand-in runs as a real child process, so liveness is judged on real pids and start times."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import signal
import sqlite3
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

import lionhub.agent.subscription_accounts as accounts
from lionhub.agent import interactive_sessions as sessions
from lionhub.agent.interactive_sessions import InteractiveSessionError
from lionhub.state.db import StateDB

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")

TOKEN = "tok-not-a-real-token-0123456789"
OTHER_TOKEN = "tok-not-a-real-token-9876543210"

_FAKE = """#!{python}
import datetime, json, os, sys, time
record = {{"argv": sys.argv[1:], "env": dict(os.environ), "cwd": os.getcwd()}}
with open(os.environ["FAKE_RECORD"], "a") as handle:
    handle.write(json.dumps(record) + "\\n")
thread = os.environ.get("FAKE_THREAD")
if thread and sys.argv[1:2] != ["resume"]:
    day = os.path.join(os.environ["CODEX_HOME"], "sessions", "2026", "12", "03")
    os.makedirs(day, exist_ok=True)
    now = datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")
    payload = {{"id": thread, "cwd": os.getcwd(), "timestamp": now}}
    meta = {{"type": "session_meta", "payload": payload}}
    with open(os.path.join(day, "rollout-2026-12-03T00-00-00-" + thread + ".jsonl"), "w") as f:
        f.write(json.dumps(meta) + "\\n")
time.sleep(float(os.environ.get("FAKE_SLEEP", "0")))
if os.environ.get("FAKE_SIGNAL"):
    os.kill(os.getpid(), int(os.environ["FAKE_SIGNAL"]))
sys.exit(int(os.environ.get("FAKE_EXIT", "0")))
"""


def _role(**keys: str) -> str:
    lines = "".join(f"{k}: {v}\n" for k, v in keys.items())
    return f"---\n{lines}---\nYou are a role.\n"


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A home with profiles, an accounts directory, two Codex homes and the stand-ins."""
    home = tmp_path / "home"
    agents = home / ".lionagi" / "agents"
    agents.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LIONAGI_HOME", str(home / ".lionagi"))
    monkeypatch.setattr("lionagi._paths.LIONAGI_HOME", home / ".lionagi")
    logins = tmp_path / "logins"
    logins.mkdir()
    monkeypatch.setenv(accounts.LOGINS_DIR_ENV, str(logins))
    (logins / "claude-alpha").write_text(TOKEN)
    (logins / "claude-beta").write_text(OTHER_TOKEN)
    codex = {}
    for name in ("one", "two"):
        directory = tmp_path / f"codex-{name}"
        directory.mkdir()
        (directory / "config.toml").write_text("")
        codex[name] = directory.resolve()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for program in ("claude", "codex"):
        path = bin_dir / program
        path.write_text(_FAKE.format(python=sys.executable))
        path.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("FAKE_RECORD", str(tmp_path / "launches.jsonl"))
    monkeypatch.setenv("CODEX_HOME", str(codex["one"]))
    for name in (
        "LIONAGI_SUBAGENT_ACCOUNT",
        "LIONAGI_SUBAGENT_ACCOUNT_CAP",
        "FAKE_SLEEP",
        "FAKE_SIGNAL",
    ):
        monkeypatch.delenv(name, raising=False)
    work = tmp_path / "work"
    work.mkdir()
    db_path = tmp_path / "state.db"

    class Env:
        pass

    e = Env()
    e.tmp, e.agents, e.logins, e.codex, e.work, e.db_path = (
        tmp_path,
        agents,
        logins,
        codex,
        work,
        db_path,
    )
    e.store = lambda: StateDB(db_path)
    e.profile = lambda name, **keys: (agents / f"{name}.md").write_text(_role(**keys))
    e.launches = lambda: [
        json.loads(line) for line in (tmp_path / "launches.jsonl").read_text().splitlines()
    ]
    return e


def _run(coro):
    return asyncio.run(coro)


async def _rows(env) -> list[dict]:
    async with env.store() as db:
        return await db.fetch_all("SELECT * FROM interactive_sessions ORDER BY started_at")


async def _start(env, name="work", *, profile="worker", terminal="/dev/ttys001", **kw):
    return await sessions.start_session(
        name, profile=profile, terminal=terminal, cwd=env.work, store=env.store, **kw
    )


def _dead_process() -> tuple[int, float]:
    """A pid and start time of a process that has exited."""
    from lionagi.ln._proc import process_create_time

    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.2)"])
    _, started = process_create_time(child.pid)
    child.wait()
    return child.pid, started


async def _insert(env, **values):
    row = {
        "id": values.pop("id", os.urandom(8).hex()),
        "name": "work",
        "provider": "claude_code",
        "cwd": str(env.work),
        "terminal": "/dev/ttys001",
        "started_at": time.time() - 60,
        "updated_at": time.time() - 60,
        **values,
    }
    columns = ", ".join(row)
    params = ", ".join(f":{key}" for key in row)
    async with env.store() as db:
        await db.execute(f"INSERT INTO interactive_sessions ({columns}) VALUES ({params})", row)
    return row["id"]


# ---- names and profiles -----------------------------------------------------------------


@pytest.mark.parametrize("name", ["", "Work", "-x", "a b", "x" * 65, "a/b", None, 3])
def test_a_name_outside_the_pattern_is_refused(name):
    with pytest.raises(InteractiveSessionError) as caught:
        sessions.validate_session_name(name)
    assert caught.value.kind == "invalid_input"


def test_a_profile_on_another_provider_is_refused_and_records_nothing(env):
    env.profile("worker", model="openai/gpt-4o")
    with pytest.raises(InteractiveSessionError, match="Claude Code or Codex"):
        _run(_start(env))
    assert not env.db_path.exists() or _run(_rows(env)) == []


# ---- start ------------------------------------------------------------------------------


def test_start_runs_claude_with_a_minted_conversation_id_and_records_the_session(env):
    env.profile("worker", model="claude_code/sonnet", effort="high", account="alpha")
    assert _run(_start(env)) == 0
    (launch,) = env.launches()
    (row,) = _run(_rows(env))
    conversation = row["provider_session_id"]
    assert launch["argv"] == ["--session-id", conversation, "--model", "sonnet", "--effort", "high"]
    assert launch["cwd"] == str(env.work.resolve())
    assert (row["name"], row["profile"], row["provider"], row["account"]) == (
        "work",
        "worker",
        "claude_code",
        "alpha",
    )
    assert (row["end_reason"], row["exit_code"], row["launch"]) == ("exited", 0, 1)
    assert row["ended_at"] is not None and row["pid"] and row["pid_started"]
    assert row["holder_pid"] == os.getpid()


def test_the_token_reaches_the_child_and_nothing_else(env):
    """The record, the argv and every column hold the account's name; only the child's
    environment holds its token."""
    env.profile("worker", model="claude_code/sonnet", account="alpha")
    _run(_start(env))
    (launch,) = env.launches()
    assert launch["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == TOKEN
    assert TOKEN not in json.dumps(launch["argv"])
    stored = json.dumps(_run(_rows(env)))
    assert "alpha" in stored and TOKEN not in stored
    with sqlite3.connect(env.db_path) as conn:
        dump = "\n".join(conn.iterdump())
    assert TOKEN not in dump


@pytest.mark.parametrize("account", [None, "alpha"], ids=["machine-login", "capped-account"])
def test_the_child_does_not_inherit_the_admission_names(env, monkeypatch, account):
    """Inherited from the caller, or set by a capped account for admission: either way the
    names are taken out before the child starts."""
    monkeypatch.setenv("LIONAGI_SUBAGENT_ACCOUNT", "claude_code.zeta")
    monkeypatch.setenv("LIONAGI_SUBAGENT_ACCOUNT_CAP", "3")
    keys = {"account": account} if account else {}
    if account:
        _cap(env, account, 2)
    env.profile("worker", model="claude_code/sonnet", **keys)
    _run(_start(env))
    (launch,) = env.launches()
    assert "LIONAGI_SUBAGENT_ACCOUNT" not in launch["env"]
    assert "LIONAGI_SUBAGENT_ACCOUNT_CAP" not in launch["env"]


# Every value is a stand-in. DEPLOY_HOOK is a credential only because the settings declare it.
_WITHHELD_FROM_EVERY_CHILD = {
    "GH_TOKEN": "stand-in-1",
    "SSH_AUTH_SOCK": "stand-in-2",
    "DEPLOY_HOOK": "stand-in-3",
    "LIONAGI_STATE_DB_URL": "sqlite+aiosqlite:///stand-in-4",
    "LIONAGI_STATE_AUTO_MIGRATE": "1",
    "LIONAGI_STUDIO_AUTH_TOKEN": "stand-in-5",
    "LIONAGI_REMOTE_BOX_TOKEN": "stand-in-6",
}


@pytest.mark.parametrize("resume", [False, True], ids=["start", "resume"])
@pytest.mark.parametrize(
    ("model", "kept", "withheld"),
    [
        ("claude_code/sonnet", ["ANTHROPIC_API_KEY"], ["OPENAI_API_KEY", "ACME_API_KEY"]),
        (
            "codex/gpt-6",
            ["OPENAI_API_KEY", "CODEX_API_KEY", "ACME_API_KEY"],
            ["ANTHROPIC_API_KEY"],
        ),
    ],
    ids=["claude", "codex"],
)
def test_a_session_is_handed_its_own_login_and_no_other_credential(
    env, monkeypatch, model, kept, withheld, resume
):
    """What a non-interactive child agent is not handed, a session is not handed either."""
    (env.agents.parent / "settings.yaml").write_text(
        "secrets:\n  lookup:\n    argv: [/nonexistent/lookup, '{name}']\n    names: [DEPLOY_HOOK]\n"
    )
    (env.codex["one"] / "config.toml").write_text(
        '[model_providers.acme]\nname = "acme"\nenv_key = "ACME_API_KEY"\n'
    )
    monkeypatch.setenv("FAKE_THREAD", "01a00000-0000-7000-8000-000000000001")
    env.profile("worker", model=model)
    logins = {name: f"stand-in-{name}" for name in [*kept, *withheld]}
    parent = {**os.environ, **_WITHHELD_FROM_EVERY_CHILD, **logins, "EDITOR": "vi"}
    assert _run(_start(env, parent_env=parent)) == 0
    if resume:
        again = sessions.resume_session(
            "work", terminal="/dev/ttys001", store=env.store, parent_env=parent
        )
        assert _run(again) == 0
    child = env.launches()[-1]["env"]
    assert len(env.launches()) == (2 if resume else 1)
    assert {name: child.get(name) for name in kept} == {name: logins[name] for name in kept}
    assert child["EDITOR"] == "vi"
    assert not {*_WITHHELD_FROM_EVERY_CHILD, *withheld} & set(child)


_CODEX_LOGINS = ("CODEX_API_KEY", "CODEX_ACCESS_TOKEN", "OPENAI_API_KEY")


@pytest.fixture
def codex(env, monkeypatch):
    """A Codex profile whose sessions can be resumed, and no Codex login in the environment."""
    for name in _CODEX_LOGINS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("FAKE_THREAD", "01a00000-0000-7000-8000-000000000001")
    env.profile("worker", model="codex/gpt-6")
    env.resume = lambda **kw: _run(
        sessions.resume_session("work", terminal="/dev/ttys001", store=env.store, **kw)
    )
    env.handed = lambda: {
        name: value for name, value in env.launches()[-1]["env"].items() if name in _CODEX_LOGINS
    }
    return env


def test_a_resume_without_the_variable_the_session_signed_in_with_starts_nothing(
    codex, monkeypatch
):
    monkeypatch.setenv("CODEX_API_KEY", "stand-in-key")
    assert _run(_start(codex)) == 0
    assert _run(_rows(codex))[0]["login"] == "env:CODEX_API_KEY"
    monkeypatch.delenv("CODEX_API_KEY")
    with pytest.raises(InteractiveSessionError, match="CODEX_API_KEY") as caught:
        codex.resume()
    assert caught.value.kind == "conflict" and "stand-in-key" not in str(caught.value)
    assert len(codex.launches()) == 1
    monkeypatch.setenv("CODEX_API_KEY", "stand-in-key")
    monkeypatch.setenv("CODEX_ACCESS_TOKEN", "set-since")
    assert codex.resume() == 0
    assert codex.handed() == {"CODEX_API_KEY": "stand-in-key"}


def test_a_session_on_the_stored_login_is_not_moved_to_one_set_since(codex, monkeypatch):
    assert _run(_start(codex)) == 0
    assert _run(_rows(codex))[0]["login"] == "stored"
    monkeypatch.setenv("CODEX_API_KEY", "set-since")
    assert codex.resume() == 0
    assert codex.handed() == {}


@pytest.mark.parametrize("chosen", ["account", "home"])
def test_a_session_on_a_chosen_login_is_handed_none_from_the_environment(
    codex, monkeypatch, chosen
):
    home = str(codex.codex["two"])
    (codex.logins / accounts.ACCOUNTS_FILE).write_text(f'[codex.spare]\nhome = "{home}"\n')
    keys = {"account": "spare"} if chosen == "account" else {"codex_home": home}
    codex.profile("worker", model="codex/gpt-6", **keys)
    for name in _CODEX_LOGINS:
        monkeypatch.setenv(name, "stand-in")
    assert _run(_start(codex)) == 0
    assert codex.handed() == {}
    assert codex.resume() == 0
    assert codex.handed() == {}
    assert _run(_rows(codex))[0]["login"] == chosen


def test_a_resume_whose_configuration_selects_another_login_is_refused(codex, monkeypatch):
    monkeypatch.setenv("CODEX_API_KEY", "stand-in-1")
    monkeypatch.setenv("ACME_API_KEY", "stand-in-2")
    assert _run(_start(codex)) == 0
    (codex.codex["one"] / "config.toml").write_text(
        'model_provider = "acme"\n[model_providers.acme]\nname = "acme"\nenv_key = "ACME_API_KEY"\n'
    )
    with pytest.raises(InteractiveSessionError, match="CODEX_API_KEY.*ACME_API_KEY"):
        codex.resume()
    assert len(codex.launches()) == 1


def test_a_session_with_no_recorded_login_resumes_on_the_stored_one_and_says_so(
    codex, monkeypatch, caplog
):
    """A store written before the column has none; opening it for writing adds it."""
    monkeypatch.setenv("CODEX_API_KEY", "stand-in-key")
    assert _run(_start(codex)) == 0
    with sqlite3.connect(codex.db_path) as conn:
        conn.execute("ALTER TABLE interactive_sessions DROP COLUMN login")
    with caplog.at_level(logging.WARNING, logger=sessions.__name__):
        assert codex.resume() == 0
    assert codex.handed() == {}
    assert "CODEX_API_KEY" in caplog.text and "stand-in-key" not in caplog.text
    assert _run(_rows(codex))[0]["login"] is None


def test_the_store_holds_the_name_of_a_login_variable_and_never_its_value(codex, monkeypatch):
    monkeypatch.setenv("CODEX_API_KEY", "canary-7f3a")
    assert _run(_start(codex)) == 0
    assert codex.resume() == 0
    assert codex.handed() == {"CODEX_API_KEY": "canary-7f3a"}
    with sqlite3.connect(codex.db_path) as conn:
        stored = "\n".join(conn.iterdump())
    assert "env:CODEX_API_KEY" in stored and "canary-7f3a" not in stored


def _without_the_login_column(env):
    """A store holding one session, as a build that does not know the column leaves it."""
    pid, started = _dead_process()
    _run(sessions_ensure_table(env))
    _run(_insert(env, holder_pid=pid, holder_started=started, pid=pid, pid_started=started))
    with sqlite3.connect(env.db_path) as conn:
        conn.execute("ALTER TABLE interactive_sessions DROP COLUMN login")


def _columns(env):
    with sqlite3.connect(env.db_path) as conn:
        return [r[1] for r in conn.execute("PRAGMA table_info(interactive_sessions)")]


def test_writers_opening_at_once_add_the_login_column_once(env, monkeypatch):
    """The first holds the write lock from its look at the columns until it has added one."""
    _without_the_login_column(env)
    reconcile, looked = StateDB._reconcile_columns, []

    async def slow(self, conn):
        looked.append("in")
        await asyncio.sleep(0.2)
        await reconcile(self, conn)
        await asyncio.sleep(0.2)
        looked.append("out")

    monkeypatch.setattr(StateDB, "_reconcile_columns", slow)

    async def read():
        async with StateDB(env.db_path) as db:
            return await sessions.list_sessions(db, include_ended=True)

    async def both():
        return await asyncio.gather(read(), read())

    for (row,) in _run(both()):
        assert row["name"] == "work" and row["login"] is None
    assert looked == ["in", "out"] * 2
    assert _columns(env).count("login") == 1


@pytest.mark.parametrize("opened", ["readonly", "compatibility"])
def test_an_open_that_applies_no_schema_reads_without_the_login_column(env, opened):
    from lionhub.state.compat import CompatibilityProfile, read_closure

    _without_the_login_column(env)
    how = {"readonly": True}
    if opened == "compatibility":
        with sqlite3.connect(env.db_path) as conn:
            conn.execute("UPDATE schema_meta SET value = 'manager' WHERE key = 'lineage'")
            how = {
                "compatibility": CompatibilityProfile(
                    name="no-login-column",
                    version=1,
                    closure=read_closure(conn, ["interactive_sessions"]),
                    writes={},
                    operations={"probe"},
                )
            }

    async def read():
        async with StateDB(env.db_path, **how) as db:
            return await sessions.get_session(db, "work", persist=False)

    row = _run(read())
    assert row["name"] == "work" and row.get("login") is None
    assert "login" not in _columns(env)


def _allow_list(env):
    (env.agents.parent / "settings.yaml").write_text(
        "child_env:\n  mode: allow-list\n  pass: [FAKE_RECORD, FAKE_THREAD]\n"
    )


@pytest.mark.parametrize("resume", [False, True], ids=["start", "resume"])
def test_the_allow_list_applies_to_a_codex_session(codex, monkeypatch, resume):
    _allow_list(codex)
    monkeypatch.setenv("CODEX_API_KEY", "stand-in-key")
    monkeypatch.setenv("OPENAI_API_KEY", "not-its-login")
    monkeypatch.setenv("SOME_SETTING", "unlisted")
    assert _run(_start(codex)) == 0
    if resume:
        assert codex.resume() == 0
    child = codex.launches()[-1]["env"]
    assert 'shell_environment_policy.exclude=["CODEX_API_KEY"]' in codex.launches()[-1]["argv"]
    assert codex.handed() == {"CODEX_API_KEY": "stand-in-key"}
    assert child["CODEX_HOME"] == str(codex.codex["one"])
    assert "PATH" in child and "SOME_SETTING" not in child


def test_the_allow_list_stops_a_codex_session_with_two_logins(codex, monkeypatch):
    _allow_list(codex)
    monkeypatch.setenv("CODEX_API_KEY", "stand-in-1")
    monkeypatch.setenv("CODEX_ACCESS_TOKEN", "stand-in-2")
    with pytest.raises(InteractiveSessionError, match="could use either") as caught:
        _run(_start(codex))
    assert "stand-in" not in str(caught.value)
    assert not (codex.tmp / "launches.jsonl").exists()


def test_the_allow_list_refuses_a_claude_code_session(env):
    _allow_list(env)
    env.profile("worker", model="claude_code/sonnet")
    with pytest.raises(InteractiveSessionError, match="loads the project's Claude Code settings"):
        _run(_start(env))
    assert not (env.tmp / "launches.jsonl").exists()


def test_the_account_flag_overrides_the_profile(env):
    env.profile("worker", model="claude_code/sonnet", account="alpha")
    _run(_start(env, account="beta"))
    (launch,) = env.launches()
    assert launch["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == OTHER_TOKEN
    assert _run(_rows(env))[0]["account"] == "beta"


@pytest.mark.parametrize("resume", [False, True])
def test_a_keychain_refusal_off_the_loop_starts_no_program(env, monkeypatch, resume):
    caller = threading.get_ident()

    def refuse(account):
        assert threading.get_ident() != caller
        raise accounts.SubscriptionAccountError("simulated locked keychain")

    monkeypatch.setattr(accounts, "_read_keychain", refuse)
    (env.logins / accounts.ACCOUNTS_FILE).write_text(
        '[claude_code.prompt]\nkeychain = { service = "test", account = "fixture" }\n'
    )
    if resume:
        _run(sessions_ensure_table(env))
        _run(
            _insert(
                env,
                account="prompt",
                provider_session_id="recorded",
                pid=42,
                ended_at=time.time(),
                end_reason="exited",
            )
        )
        launch = sessions.resume_session("work", terminal="/dev/ttys001", store=env.store)
    else:
        env.profile("worker", model="claude_code/sonnet", account="prompt")
        launch = _start(env)

    with pytest.raises(InteractiveSessionError, match="simulated locked keychain") as caught:
        _run(launch)
    assert caught.value.kind == "invalid_input"
    assert not (env.tmp / "launches.jsonl").exists()
    assert [row["launch"] for row in _run(_rows(env))] == ([1] if resume else [])


def test_an_account_that_does_not_resolve_refuses_and_records_nothing(env):
    env.profile("worker", model="claude_code/sonnet")
    with pytest.raises(InteractiveSessionError) as caught:
        _run(_start(env, account="missing"))
    assert caught.value.kind == "invalid_input"
    assert not (env.tmp / "launches.jsonl").exists()
    assert not env.db_path.exists() or _run(_rows(env)) == []


def test_the_exit_code_is_returned_and_recorded(env, monkeypatch):
    env.profile("worker", model="claude_code/sonnet")
    monkeypatch.setenv("FAKE_EXIT", "3")
    assert _run(_start(env)) == 3
    assert _run(_rows(env))[0]["exit_code"] == 3


def test_a_program_ended_by_a_signal_exits_as_a_shell_reports_it(env, monkeypatch):
    """The row keeps -N, which no exit code can be; the command exits with 128 + N."""
    env.profile("worker", model="claude_code/sonnet")
    monkeypatch.setenv("FAKE_SIGNAL", str(int(signal.SIGTERM)))
    assert _run(_start(env)) == 128 + signal.SIGTERM
    row = _run(_rows(env))[0]
    assert (row["exit_code"], row["end_reason"]) == (-signal.SIGTERM, "exited")
    assert (
        _run(sessions.resume_session("work", terminal="/dev/ttys001", store=env.store))
        == 128 + signal.SIGTERM
    )


# ---- one live session per name and per terminal -----------------------------------------


def _live_holder() -> tuple[int, float]:
    from lionagi.ln._proc import process_create_time

    return os.getpid(), process_create_time(os.getpid())[1]


@pytest.mark.parametrize(
    ("held", "start"),
    [
        ({"name": "work", "terminal": "/dev/ttys009"}, {"name": "work"}),
        ({"name": "other", "terminal": "/dev/ttys001"}, {"name": "work"}),
    ],
    ids=["name", "terminal"],
)
def test_a_live_session_holds_its_name_and_its_terminal(env, held, start):
    env.profile("worker", model="claude_code/sonnet")
    holder, started = _live_holder()
    _run(sessions_ensure_table(env))
    _run(_insert(env, holder_pid=holder, holder_started=started, **held))
    with pytest.raises(InteractiveSessionError) as caught:
        _run(_start(env, **start))
    assert caught.value.kind == "conflict"
    assert len(_run(_rows(env))) == 1
    assert not (env.tmp / "launches.jsonl").exists()


async def sessions_ensure_table(env):
    async with env.store():
        pass


def test_a_dead_session_is_closed_and_frees_its_name(env):
    env.profile("worker", model="claude_code/sonnet")
    pid, started = _dead_process()
    _run(sessions_ensure_table(env))
    stale = _run(_insert(env, holder_pid=pid, holder_started=started, pid=pid, pid_started=started))
    assert _run(_start(env)) == 0
    rows = {row["id"]: row for row in _run(_rows(env))}
    assert rows[stale]["end_reason"] == "found_dead" and rows[stale]["ended_at"] is not None
    assert len(rows) == 2


# ---- liveness is judged on every read ---------------------------------------------------


def test_a_read_closes_a_dead_session_at_the_time_of_the_read(env):
    pid, started = _dead_process()
    _run(sessions_ensure_table(env))
    _run(_insert(env, holder_pid=pid, holder_started=started, pid=pid, pid_started=started))

    async def read():
        async with env.store() as db:
            return await sessions.list_sessions(db, include_ended=True)

    before = time.time()
    (row,) = _run(read())
    assert row["state"] == "ended" and row["end_reason"] == "found_dead"
    assert before <= row["ended_at"] <= time.time()
    assert _run(_rows(env))[0]["end_reason"] == "found_dead"


def test_a_read_only_store_reports_a_dead_session_without_writing(env):
    pid, started = _dead_process()
    _run(sessions_ensure_table(env))
    _run(_insert(env, holder_pid=pid, holder_started=started, pid=pid, pid_started=started))

    async def read():
        async with StateDB(env.db_path, readonly=True) as db:
            listed = await sessions.list_sessions(db, persist=False, include_ended=True)
            shown = await sessions.get_session(db, "work", persist=False)
            return listed, shown

    (listed,), shown = _run(read())
    for row in (listed, shown):
        assert (row["state"], row["end_reason"], row["recorded"]) == ("ended", "found_dead", False)
    assert _run(_rows(env))[0]["ended_at"] is None


def test_a_live_child_reads_live_even_after_its_launcher_is_gone(env):
    holder, holder_started = _dead_process()
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        from lionagi.ln._proc import process_create_time

        _, child_started = process_create_time(child.pid)
        _run(sessions_ensure_table(env))
        _run(
            _insert(
                env,
                holder_pid=holder,
                holder_started=holder_started,
                pid=child.pid,
                pid_started=child_started,
            )
        )

        async def read():
            async with env.store() as db:
                return await sessions.list_sessions(db)

        (row,) = _run(read())
        assert row["state"] == "live"
    finally:
        child.kill()
        child.wait()


def test_a_store_without_the_table_reads_as_no_sessions(env):
    """An 11 store last opened by a build without the table, read without applying the
    schema: no sessions and no session named, never an error."""
    _run(sessions_ensure_table(env))
    with sqlite3.connect(env.db_path) as conn:
        conn.execute("DROP TABLE interactive_sessions")

    async def read():
        async with StateDB(env.db_path, readonly=True) as db:
            listed = await sessions.list_sessions(db, persist=False, include_ended=True)
            try:
                await sessions.get_session(db, "work", persist=False)
            except InteractiveSessionError as exc:
                return listed, exc.kind
            return listed, None

    assert _run(read()) == ([], "not_found")
    with sqlite3.connect(env.db_path) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "interactive_sessions" not in tables


def test_a_compatibility_open_without_the_table_reads_as_no_sessions(env):
    """The compatibility open, used by an application that manages the store itself, never
    creates tables either; it answers the same way."""
    from lionhub.state.compat import CompatibilityProfile, read_closure

    _run(sessions_ensure_table(env))
    with sqlite3.connect(env.db_path) as conn:
        conn.execute("DROP TABLE interactive_sessions")
        conn.execute("UPDATE schema_meta SET value = 'manager' WHERE key = 'lineage'")
        profile = CompatibilityProfile(
            name="sessions-absent",
            version=1,
            closure=read_closure(conn, ["sessions"]),
            writes={},
            operations={"probe"},
        )

    async def read():
        async with StateDB(env.db_path, compatibility=profile) as db:
            listed = await sessions.list_sessions(db, persist=False, include_ended=True)
            try:
                await sessions.get_session(db, "work", persist=False)
            except InteractiveSessionError as exc:
                return listed, exc.kind
            return listed, None

    assert _run(read()) == ([], "not_found")
    with sqlite3.connect(env.db_path) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "interactive_sessions" not in tables


def test_a_start_on_a_store_without_the_table_is_refused_before_the_slot(env, monkeypatch):
    """A store that holds no sessions table (opened without applying the schema) refuses a
    start as unavailable, naming the table, before the account's slot is taken and before
    anything is launched."""
    env.profile("worker", model="claude_code/sonnet", account="alpha")
    _cap(env, "alpha", 1)
    _run(sessions_ensure_table(env))
    with sqlite3.connect(env.db_path) as conn:
        conn.execute("DROP TABLE interactive_sessions")
    taken = []
    take_slot = sessions._take_slot

    async def counting(launch):
        taken.append(launch)
        return await take_slot(launch)

    monkeypatch.setattr(sessions, "_take_slot", counting)
    with pytest.raises(InteractiveSessionError) as caught:
        _run(
            sessions.start_session(
                "work",
                profile="worker",
                terminal="/dev/ttys001",
                cwd=env.work,
                store=lambda: StateDB(env.db_path, readonly=True),
            )
        )
    assert caught.value.kind == "unavailable"
    assert "interactive_sessions" in str(caught.value)
    assert taken == []
    assert not (env.tmp / "launches.jsonl").exists()


# ---- the account's slot -----------------------------------------------------------------


def _cap(env, name: str, cap: int) -> None:
    (env.logins / accounts.ACCOUNTS_FILE).write_text(
        f"[claude_code.{name}]\nmax_concurrent = {cap}\n"
    )


async def _wait_for_pid(env, name="work", timeout=20.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        async with env.store() as db:
            row = await db.fetch_one(
                "SELECT pid FROM interactive_sessions WHERE name = :n AND ended_at IS NULL",
                {"n": name},
            )
        if row and row["pid"]:
            return row["pid"]
        await asyncio.sleep(0.05)
    raise AssertionError("the session never recorded its process")


def test_the_slot_is_held_while_the_session_lives_and_freed_when_it_ends(env, monkeypatch):
    env.profile("worker", model="claude_code/sonnet", account="alpha")
    _cap(env, "alpha", 1)
    monkeypatch.setenv("FAKE_SLEEP", "30")

    async def scenario():
        running = asyncio.ensure_future(_start(env))
        await _wait_for_pid(env)
        with pytest.raises(InteractiveSessionError) as caught:
            await _start(env, "second", terminal="/dev/ttys002")
        assert caught.value.kind == "conflict"
        result = await sessions.end_session("work", store=env.store, grace=5.0)
        assert await running == 128 + signal.SIGTERM
        return result

    result = _run(scenario())
    assert (result["ended"], result["outcome"]) == (True, "ended")
    names = [row["name"] for row in _run(_rows(env))]
    assert names == ["work"]  # the refused start recorded nothing
    row = _run(_rows(env))[0]
    assert row["end_reason"] == "ended"
    monkeypatch.setenv("FAKE_SLEEP", "0")
    assert _run(_start(env, "third", terminal="/dev/ttys003")) == 0


_HOLDER = textwrap.dedent(
    """
    import sys
    from lionagi.ln.concurrency import run_async
    from lionhub.agent.interactive_sessions import start_session
    from lionhub.state.db import StateDB

    sys.exit(run_async(start_session(
        "held", profile="worker", terminal="/dev/ttys009", cwd=sys.argv[2],
        store=lambda: StateDB(sys.argv[1]),
    )))
    """
)


def test_the_slot_is_freed_and_the_session_found_dead_when_its_processes_are_gone(env, monkeypatch):
    """The launching li and its child are killed outright, as when the terminal closes: the
    slot stays held while the child runs, and once both are gone the next read closes the
    session as found dead and the account admits again."""
    env.profile("worker", model="claude_code/sonnet", account="alpha")
    _cap(env, "alpha", 1)
    monkeypatch.setenv("FAKE_SLEEP", "60")
    holder = subprocess.Popen(
        [sys.executable, "-c", _HOLDER, str(env.db_path), str(env.work)],
        start_new_session=True,
    )
    try:
        child = _run(_wait_for_pid(env, "held"))
        monkeypatch.setenv("FAKE_SLEEP", "0")
        os.kill(holder.pid, signal.SIGKILL)
        holder.wait()
        # The launcher is gone; its child still runs, so the slot is still held.
        with pytest.raises(InteractiveSessionError) as caught:
            _run(_start(env, "second", terminal="/dev/ttys002"))
        assert caught.value.kind == "conflict"
        os.kill(child, signal.SIGKILL)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                os.kill(child, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        assert _run(_start(env, "third", terminal="/dev/ttys003")) == 0

        async def read():
            async with env.store() as db:
                return await sessions.get_session(db, "held")

        row = _run(read())
        assert (row["state"], row["end_reason"]) == ("ended", "found_dead")
    finally:
        if holder.poll() is None:
            os.killpg(holder.pid, signal.SIGKILL)
            holder.wait()


# ---- the launch file ---------------------------------------------------------------------


def _launch_dir(env, row_id: str) -> Path:
    return env.tmp / "home" / ".lionagi" / "sessions" / row_id


def _gone(pid: int, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


# The store's third open in a start is the write of the program's pid. It waits, as a store
# held by another writer would, until the test kills this launcher.
_STALLED_HOLDER = textwrap.dedent(
    """
    import sys, time
    from lionagi.ln.concurrency import run_async
    from lionhub.agent.interactive_sessions import start_session
    from lionhub.state.db import StateDB

    opened = []

    def store():
        opened.append(1)
        if len(opened) == 3:
            time.sleep(600)
        return StateDB(sys.argv[1])

    sys.exit(run_async(start_session(
        "held", profile="worker", terminal="/dev/ttys009", cwd=sys.argv[2], store=store,
    )))
    """
)


def test_a_launcher_killed_before_it_records_its_program_leaves_the_program_to_end(
    env, monkeypatch
):
    env.profile("worker", model="claude_code/sonnet")
    monkeypatch.setenv("FAKE_SLEEP", "60")
    holder = subprocess.Popen(
        [sys.executable, "-c", _STALLED_HOLDER, str(env.db_path), str(env.work)],
        start_new_session=True,
    )
    try:
        sessions_dir = env.tmp / "home" / ".lionagi" / "sessions"
        deadline = time.monotonic() + 20
        files = []
        while not files and time.monotonic() < deadline:
            files = list(sessions_dir.glob("*/launch.json"))
            time.sleep(0.05)
        (launch_file,) = files
        record = json.loads(launch_file.read_text())
        os.kill(holder.pid, signal.SIGKILL)
        holder.wait()
        child = record["pid"]
        assert (record["launch"], record["group"]) == (1, holder.pid)
        (row,) = _run(_rows(env))
        # The store never learned the program's pid, and the launcher is gone.
        assert row["pid"] is None and row["ended_at"] is None
        assert row["id"] == launch_file.parent.name
        os.kill(child, 0)

        result = _run(sessions.end_session("held", store=env.store, grace=5.0))

        assert (result["ended"], result["outcome"], result["signalled"]) == (True, "ended", True)
        assert result["session"]["pid"] == child
        assert _gone(child)
        assert not launch_file.parent.exists()
    finally:
        if holder.poll() is None:
            holder.kill()
            holder.wait()
        try:
            os.killpg(holder.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


@pytest.mark.parametrize(
    "case",
    [
        "adopted",
        "dead_pid",
        "another_start",
        "another_group",
        "started_before_its_launcher",
        "row_recorded_after_the_program_started",
        "another_launch",
    ],
)
def test_a_launch_file_is_adopted_only_for_the_program_of_that_launch(env, case):
    """A row whose launcher is gone with no pid recorded takes the pid from its launch file
    only when that pid is alive with the start time the launcher read, in the launcher's
    group, started after the launcher, and was written for the row's current launch.
    Otherwise it is closed as found dead, and nothing named in the file is touched.

    The row's wall-clock ``started_at`` does not decide it: on Linux the process table's
    start times can read up to a second earlier than the wall clock, so a program started
    just after its row was recorded can show a start time before it, and is still adopted."""
    holder, holder_started = _dead_process()
    sleeper = _sleeper_in(0) if case == "another_group" else _sleeper()
    try:
        from lionagi.ln._proc import process_create_time

        _, sleeper_started = process_create_time(sleeper.pid)
        pid, started = sleeper.pid, sleeper_started
        if case == "dead_pid":
            pid, started = _dead_process()
        if case == "another_start":
            # The pid as another process held it before: alive now, as something else.
            started = sleeper_started - 5
        if case == "started_before_its_launcher":
            holder_started = sleeper_started + 1
        created = time.time() - 60
        if case == "row_recorded_after_the_program_started":
            created = sleeper_started + 0.5
        row_id = _run(
            _insert(env, holder_pid=holder, holder_started=holder_started, started_at=created)
        )
        directory = sessions._make_launch_dir(row_id)
        assert directory == _launch_dir(env, row_id)
        sessions._write_launch_file(
            directory,
            launch=2 if case == "another_launch" else 1,
            group=os.getpgrp(),
            pid=pid,
            started=started,
        )

        row = _run(_judged(env))

        if case in ("adopted", "row_recorded_after_the_program_started"):
            assert (row["state"], row["pid"], row["ended_at"]) == ("live", sleeper.pid, None)
            assert row["pid_started"] == pytest.approx(sleeper_started, abs=0.1)
        else:
            assert (row["state"], row["end_reason"], row["pid"]) == ("ended", "found_dead", None)
        assert not directory.exists()
        assert sleeper.poll() is None
    finally:
        sleeper.kill()
        sleeper.wait()


def test_the_launch_file_lives_while_the_launcher_runs_and_goes_with_its_end(env, monkeypatch):
    env.profile("worker", model="claude_code/sonnet")
    monkeypatch.setenv("FAKE_SLEEP", "30")

    async def scenario():
        running = asyncio.ensure_future(_start(env))
        pid = await _wait_for_pid(env)
        (row,) = await _rows(env)
        directory = _launch_dir(env, row["id"])
        record = json.loads((directory / "launch.json").read_text())
        assert (record["launch"], record["group"], record["pid"]) == (1, os.getpgrp(), pid)
        assert record["pid_started"] == pytest.approx(row["pid_started"], abs=0.1)
        assert os.lstat(directory).st_mode & 0o777 == 0o700
        await sessions.end_session("work", store=env.store, grace=5.0)
        assert await running == 128 + signal.SIGTERM
        return directory

    directory = _run(scenario())
    assert not directory.exists()
    assert directory.parent.is_dir()


# ---- end ---------------------------------------------------------------------------------


def test_end_never_signals_a_pid_that_is_not_the_recorded_process(env):
    """A pid reused by another process carries another start time: nothing is signalled."""
    holder, holder_started = _live_holder()
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        _run(sessions_ensure_table(env))
        _run(
            _insert(
                env,
                holder_pid=holder,
                holder_started=holder_started,
                pid=other.pid,
                pid_started=1.0,
            )
        )
        result = _run(sessions.end_session("work", store=env.store, grace=0.5))
        assert other.poll() is None
        assert result["session"]["state"] == "ended"
    finally:
        other.kill()
        other.wait()


def _sleeper_in(group: int = 0) -> subprocess.Popen:
    """A sleeping process that leads a new process group, or joins *group*."""
    return subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"], process_group=group
    )


@pytest.mark.parametrize("leader", ["launcher", "another_process", "reused_launcher_pid"])
def test_end_signals_a_process_group_only_when_the_session_owns_it(env, leader):
    """A launcher run by a shell with job control leads the group its program runs in, and
    `end` stops that whole job. A launcher started by a script or a supervisor shares a group
    led by another process: only the program is stopped, and the group's leader and its other
    members run on. A leader that holds the launcher's pid with another start time is another
    process, and its group is left alone in the same way."""
    from lionagi.ln._proc import process_create_time

    started: list[subprocess.Popen] = []
    try:
        head = _sleeper_in()
        started.append(head)
        if leader == "another_process":
            launcher, sibling = _sleeper_in(head.pid), _sleeper_in(head.pid)
            started += [launcher, sibling]
            untouched = [head, launcher, sibling]
        else:
            launcher = head
            untouched = [] if leader == "launcher" else [head]
        child = _sleeper_in(head.pid)
        started.append(child)
        launcher_started = process_create_time(launcher.pid)[1]
        if leader == "reused_launcher_pid":
            launcher_started -= 1000.0
        _run(sessions_ensure_table(env))
        _run(
            _insert(
                env,
                holder_pid=launcher.pid,
                holder_started=launcher_started,
                pid=child.pid,
                pid_started=process_create_time(child.pid)[1],
            )
        )

        result = _run(sessions.end_session("work", store=env.store, grace=5.0))

        assert (result["ended"], result["outcome"], result["signalled"]) == (True, "ended", True)
        assert child.wait(timeout=10) == -signal.SIGTERM
        if leader == "launcher":
            assert launcher.wait(timeout=10) == -signal.SIGTERM
        for process in untouched:
            assert process.poll() is None, f"pid {process.pid} was signalled"
    finally:
        for process in started:
            if process.poll() is None:
                process.kill()
            process.wait()


_IGNORES_SIGTERM = (
    "import signal, time\n"
    "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
    "print('ready', flush=True)\n"
    "time.sleep(30)\n"
)


def test_sigkill_reaches_the_group_after_sigterm_ended_the_launcher_that_led_it(env):
    """SIGTERM ends the launcher that leads the session's group, while the program and another
    member of that group ignore it. SIGKILL still goes to the whole group, judged before the
    launcher went, so neither outlives the end."""
    from lionagi.ln._proc import process_create_time

    def ignoring_sigterm(group: int) -> subprocess.Popen:
        process = subprocess.Popen(
            [sys.executable, "-c", _IGNORES_SIGTERM],
            process_group=group,
            stdout=subprocess.PIPE,
            text=True,
        )
        started.append(process)
        assert process.stdout.readline().strip() == "ready"
        return process

    started: list[subprocess.Popen] = []
    try:
        launcher = _sleeper_in()
        started.append(launcher)
        child = ignoring_sigterm(launcher.pid)
        member = ignoring_sigterm(launcher.pid)
        _run(sessions_ensure_table(env))
        _run(
            _insert(
                env,
                holder_pid=launcher.pid,
                holder_started=process_create_time(launcher.pid)[1],
                pid=child.pid,
                pid_started=process_create_time(child.pid)[1],
            )
        )

        result = _run(sessions.end_session("work", store=env.store, grace=1.0))

        assert (result["ended"], result["outcome"], result["signalled"]) == (True, "ended", True)
        assert launcher.wait(timeout=10) == -signal.SIGTERM
        assert child.wait(timeout=10) == -signal.SIGKILL
        assert member.wait(timeout=10) == -signal.SIGKILL
    finally:
        for process in started:
            if process.poll() is None:
                process.kill()
            process.wait()
            if process.stdout is not None:
                process.stdout.close()


@pytest.mark.parametrize("leader", ["program", "launcher"])
def test_sigkill_reaches_a_member_that_outlived_sigterm_after_the_program_exited(env, leader):
    """SIGTERM ends the program, and the launcher when it leads the group, while another
    member of the session's group ignores it. That member is still killed once the grace is
    over, though the program it could be judged by has gone."""
    from lionagi.ln._proc import process_create_time

    started: list[subprocess.Popen] = []
    try:
        if leader == "program":
            holder, holder_started = _live_holder()
            child = _sleeper_in()
            started.append(child)
            group = child.pid
            ends_on_sigterm = [child]
        else:
            launcher = _sleeper_in()
            started.append(launcher)
            holder, holder_started = launcher.pid, process_create_time(launcher.pid)[1]
            child = _sleeper_in(launcher.pid)
            started.append(child)
            group = launcher.pid
            ends_on_sigterm = [launcher, child]
        member = subprocess.Popen(
            [sys.executable, "-c", _IGNORES_SIGTERM],
            process_group=group,
            stdout=subprocess.PIPE,
            text=True,
        )
        started.append(member)
        assert member.stdout.readline().strip() == "ready"
        _run(sessions_ensure_table(env))
        _run(
            _insert(
                env,
                holder_pid=holder,
                holder_started=holder_started,
                pid=child.pid,
                pid_started=process_create_time(child.pid)[1],
            )
        )

        result = _run(sessions.end_session("work", store=env.store, grace=1.0))

        assert (result["ended"], result["outcome"], result["signalled"]) == (True, "ended", True)
        for process in ends_on_sigterm:
            assert process.wait(timeout=10) == -signal.SIGTERM
        assert member.wait(timeout=10) == -signal.SIGKILL
    finally:
        for process in started:
            if process.poll() is None:
                process.kill()
            process.wait()
            if process.stdout is not None:
                process.stdout.close()


def test_sigkill_to_the_program_alone_is_waited_for_before_the_record_is_closed(env, monkeypatch):
    """The launcher runs inside a group led by another process, so only the program is
    signalled, and it ignores SIGTERM. A process sent SIGKILL can still be seen for a moment,
    so the first reads after it are made to see the program. The end waits for SIGKILL to
    take it before reading it a last time: the record closes as ended, and the group's leader
    and its other member run on."""
    from lionagi.ln._proc import process_create_time

    real_signal, real_alive = sessions._signal, sessions._process_alive
    lingering = {"reads": 0, "killed": False}

    def signal_and_note(pid, signum, group):
        real_signal(pid, signum, group)
        lingering["killed"] = lingering["killed"] or signum == signal.SIGKILL

    def alive_a_moment_after_sigkill(pid, started):
        if lingering["killed"] and pid == child.pid and lingering["reads"] < 3:
            lingering["reads"] += 1
            return True
        return real_alive(pid, started)

    monkeypatch.setattr(sessions, "_signal", signal_and_note)
    monkeypatch.setattr(sessions, "_process_alive", alive_a_moment_after_sigkill)
    started: list[subprocess.Popen] = []
    try:
        head = _sleeper_in()
        started.append(head)
        launcher, sibling = _sleeper_in(head.pid), _sleeper_in(head.pid)
        started += [launcher, sibling]
        child = subprocess.Popen(
            [sys.executable, "-c", _IGNORES_SIGTERM],
            process_group=head.pid,
            stdout=subprocess.PIPE,
            text=True,
        )
        started.append(child)
        assert child.stdout.readline().strip() == "ready"
        _run(sessions_ensure_table(env))
        _run(
            _insert(
                env,
                holder_pid=launcher.pid,
                holder_started=process_create_time(launcher.pid)[1],
                pid=child.pid,
                pid_started=process_create_time(child.pid)[1],
            )
        )

        result = _run(sessions.end_session("work", store=env.store, grace=1.0))

        assert (result["ended"], result["outcome"], result["signalled"]) == (True, "ended", True)
        assert result["session"]["state"] == "ended"
        assert lingering == {"reads": 3, "killed": True}
        assert child.wait(timeout=10) == -signal.SIGKILL
        for process in (head, launcher, sibling):
            assert process.poll() is None, f"pid {process.pid} was signalled"
    finally:
        for process in started:
            if process.poll() is None:
                process.kill()
            process.wait()
            if process.stdout is not None:
                process.stdout.close()


def test_end_closes_a_session_whose_process_cannot_be_checked_and_signals_nothing(env, monkeypatch):
    """A pid whose start time cannot be read (another user's process) reads as live and keeps
    the name, so `end` must be able to close it by name, and it must signal nothing."""
    import lionagi.ln._proc as proc

    holder, holder_started = _live_holder()
    unreadable = 4_194_301
    real = proc.process_create_time
    monkeypatch.setattr(
        proc,
        "process_create_time",
        lambda pid: ("unknown", None) if pid == unreadable else real(pid),
    )
    signalled: list[tuple[int, int]] = []
    monkeypatch.setattr(
        sessions, "_signal", lambda pid, signum, group: signalled.append((pid, signum))
    )
    _run(sessions_ensure_table(env))
    _run(
        _insert(
            env,
            holder_pid=holder,
            holder_started=holder_started,
            pid=unreadable,
            pid_started=1.0,
        )
    )

    async def state() -> str:
        async with env.store() as db:
            return (await sessions.get_session(db, "work"))["state"]

    assert _run(state()) == "live"
    result = _run(sessions.end_session("work", store=env.store, grace=0.2))
    assert (result["ended"], result["outcome"]) == (True, "closed_unchecked")
    assert result["session"]["state"] == "ended"
    assert result["session"]["end_reason"] == "ended"
    assert result["signalled"] is False
    assert signalled == []


def test_end_of_a_session_whose_program_has_exited_records_exited(env, monkeypatch):
    """The program is gone and its launcher, still alive, has not yet recorded that: the end
    signals nothing and records the reason the launcher would, never `ended`."""
    holder, holder_started = _live_holder()
    pid, started = _dead_process()
    signalled: list[tuple[int, int]] = []
    monkeypatch.setattr(
        sessions, "_signal", lambda pid, signum, group: signalled.append((pid, signum))
    )
    _run(sessions_ensure_table(env))
    _run(
        _insert(env, holder_pid=holder, holder_started=holder_started, pid=pid, pid_started=started)
    )
    assert _run(_judged(env))["state"] == "ending"

    result = _run(sessions.end_session("work", store=env.store, grace=0.2))

    assert (result["ended"], result["outcome"], result["signalled"]) == (False, "exited", False)
    assert (result["session"]["state"], result["session"]["end_reason"]) == ("ended", "exited")
    assert signalled == []


def test_end_that_loses_sight_of_the_process_after_sigterm_closes_unchecked(env, monkeypatch):
    """The process table stops answering once SIGTERM is sent: no SIGKILL follows, and the
    record is closed as unchecked, never as ended."""
    import lionagi.ln._proc as proc

    holder, holder_started = _live_holder()
    child = _sleeper()
    _, child_started = proc.process_create_time(child.pid)
    signalled: list[tuple[int, int]] = []
    real = proc.process_create_time
    monkeypatch.setattr(
        proc,
        "process_create_time",
        lambda pid: ("unknown", None) if pid == child.pid and signalled else real(pid),
    )
    monkeypatch.setattr(
        sessions, "_signal", lambda pid, signum, group: signalled.append((pid, signum))
    )
    try:
        _run(sessions_ensure_table(env))
        _run(
            _insert(
                env,
                holder_pid=holder,
                holder_started=holder_started,
                pid=child.pid,
                pid_started=child_started,
            )
        )
        assert _run(_judged(env))["state"] == "live"

        result = _run(sessions.end_session("work", store=env.store, grace=0.2))

        assert (result["ended"], result["outcome"]) == (True, "closed_unchecked")
        assert result["signalled"] is True
        assert signalled == [(child.pid, signal.SIGTERM)]
    finally:
        child.kill()
        child.wait()


def test_end_of_an_ended_session_reports_it_as_it_is(env):
    env.profile("worker", model="claude_code/sonnet")
    _run(_start(env))
    result = _run(sessions.end_session("work", store=env.store))
    assert (result["ended"], result["outcome"]) == (False, "exited")


def test_end_of_an_unknown_name_is_not_found(env):
    _run(sessions_ensure_table(env))
    with pytest.raises(InteractiveSessionError) as caught:
        _run(sessions.end_session("nobody", store=env.store))
    assert caught.value.kind == "not_found"


# ---- resume ------------------------------------------------------------------------------


def test_resume_relaunches_the_conversation_on_another_account_and_records_the_move(env):
    env.profile("worker", model="claude_code/sonnet", account="alpha")
    _run(_start(env))
    assert (
        _run(
            sessions.resume_session(
                "work", terminal="/dev/ttys004", account="beta", store=env.store
            )
        )
        == 0
    )
    first, second = env.launches()
    conversation = _run(_rows(env))[0]["provider_session_id"]
    assert second["argv"] == ["--resume", conversation, "--model", "sonnet"]
    assert second["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == OTHER_TOKEN
    assert second["cwd"] == first["cwd"]
    (row,) = _run(_rows(env))
    moves = json.loads(row["accounts"])
    assert [(m["from"], m["to"]) for m in moves] == [("alpha", "beta")]
    assert (row["account"], row["launch"], row["terminal"]) == ("beta", 2, "/dev/ttys004")
    assert row["end_reason"] == "exited"


def test_resume_defaults_to_the_account_it_last_ran_on(env):
    env.profile("worker", model="claude_code/sonnet", account="alpha")
    _run(_start(env))
    _run(sessions.resume_session("work", terminal="/dev/ttys001", store=env.store))
    assert env.launches()[1]["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == TOKEN


def test_resume_refuses_while_the_session_is_live(env):
    holder, started = _live_holder()
    _run(sessions_ensure_table(env))
    _run(_insert(env, holder_pid=holder, holder_started=started, provider_session_id="c-1"))
    with pytest.raises(InteractiveSessionError) as caught:
        _run(sessions.resume_session("work", terminal="/dev/ttys002", store=env.store))
    assert caught.value.kind == "conflict"
    assert not (env.tmp / "launches.jsonl").exists()


# ---- codex -------------------------------------------------------------------------------


def test_a_codex_session_records_the_thread_its_rollout_names(env, monkeypatch):
    env.profile("worker", model="codex/gpt-5.5", effort="high")
    monkeypatch.setenv("FAKE_THREAD", "0199-thread-a")
    _run(_start(env))
    (launch,) = env.launches()
    assert launch["argv"] == ["-m", "gpt-5.5", "-c", 'model_reasoning_effort="high"']
    (row,) = _run(_rows(env))
    assert (row["provider_session_id"], row["codex_home"]) == (
        "0199-thread-a",
        str(env.codex["one"]),
    )
    _run(sessions.resume_session("work", terminal="/dev/ttys001", store=env.store))
    assert env.launches()[1]["argv"] == ["resume", "0199-thread-a"]


def test_a_codex_session_without_a_rollout_cannot_be_resumed(env):
    env.profile("worker", model="codex/gpt-5.5")
    _run(_start(env))
    assert _run(_rows(env))[0]["provider_session_id"] is None
    with pytest.raises(InteractiveSessionError, match="no recorded conversation id"):
        _run(sessions.resume_session("work", terminal="/dev/ttys001", store=env.store))


def test_a_codex_resume_on_another_home_is_refused_with_the_reason(env, monkeypatch):
    (env.logins / accounts.ACCOUNTS_FILE).write_text(
        f'[codex.spare]\nhome = "{env.codex["two"]}"\n'
    )
    env.profile("worker", model="codex/gpt-5.5")
    monkeypatch.setenv("FAKE_THREAD", "0199-thread-b")
    _run(_start(env))
    with pytest.raises(InteractiveSessionError, match="only in the home that wrote it") as caught:
        _run(
            sessions.resume_session(
                "work", terminal="/dev/ttys001", account="spare", store=env.store
            )
        )
    assert caught.value.kind == "conflict"
    assert len(env.launches()) == 1
    assert _run(_rows(env))[0]["launch"] == 1


def test_a_thread_another_session_recorded_is_not_taken_again(env, monkeypatch):
    env.profile("worker", model="codex/gpt-5.5")
    monkeypatch.setenv("FAKE_THREAD", "0199-thread-c")
    _run(_start(env))
    # The second launch writes no rollout; the first one's file is still there and newer
    # than nothing, and it belongs to the first session.
    monkeypatch.delenv("FAKE_THREAD")
    _run(_start(env, "other", terminal="/dev/ttys002"))
    rows = {row["name"]: row for row in _run(_rows(env))}
    assert rows["work"]["provider_session_id"] == "0199-thread-c"
    assert rows["other"]["provider_session_id"] is None


def _rollout(home: Path, thread: str, cwd: Path, *, started: float) -> Path:
    """A rollout for *thread* in *cwd* whose conversation started at *started*, written now."""
    from datetime import UTC, datetime

    day = home / "sessions" / "2026" / "12" / "03"
    day.mkdir(parents=True, exist_ok=True)
    stamp = datetime.fromtimestamp(started, UTC).isoformat().replace("+00:00", "Z")
    meta = {"type": "session_meta", "payload": {"id": thread, "cwd": str(cwd), "timestamp": stamp}}
    path = day / f"rollout-2026-12-03T00-00-00-{thread}.jsonl"
    path.write_text(json.dumps(meta) + "\n")
    return path


def test_an_older_rollout_written_during_the_launch_is_never_claimed(env):
    home, since = env.codex["one"], time.time()
    # Begun an hour ago and written to just now, as a conversation still running would be.
    _rollout(home, "0199-older", env.work, started=since - 3600)
    assert sessions._codex_thread(str(home), str(env.work), since, set()) is None
    _rollout(home, "0199-this-launch", env.work, started=since + 0.5)
    assert sessions._codex_thread(str(home), str(env.work), since, set()) == "0199-this-launch"


def test_two_sessions_that_find_the_same_rollout_leave_it_on_one_row(env, monkeypatch):
    since = time.time() - 1
    _run(sessions_ensure_table(env))
    first = _run(_insert(env, name="a", terminal="/dev/ttys001", provider="codex"))
    second = _run(_insert(env, name="b", terminal="/dev/ttys002", provider="codex"))
    _rollout(env.codex["one"], "0199-shared", env.work, started=time.time())

    # Both launchers read what is taken before either writes.
    async def nothing_taken(db):
        return set()

    monkeypatch.setattr(sessions, "_codex_threads_taken", nothing_taken)
    home, cwd = str(env.codex["one"]), str(env.work)
    claimed = [
        _run(sessions._record_codex_thread(env.store, row, home, cwd, since))
        for row in (first, second)
    ]

    assert claimed == ["0199-shared", None]
    rows = {row["name"]: row["provider_session_id"] for row in _run(_rows(env))}
    assert rows == {"a": "0199-shared", "b": None}


_THREAD_INDEX = "idx_interactive_sessions_codex_thread"


def _thread_index_present(env) -> bool:
    """Read the store's indexes without StateDB, whose open would build the one asked about."""
    conn = sqlite3.connect(env.db_path)
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' "
            "AND tbl_name = 'interactive_sessions'"
        ).fetchall()
    finally:
        conn.close()
    names = {row[0] for row in rows}
    # Control: the table's other indexes are there, so an absence below is the index's own.
    assert "idx_interactive_sessions_live_name" in names, names
    return _THREAD_INDEX in names


def test_the_store_holds_a_codex_thread_on_one_row(env):
    from sqlalchemy.exc import IntegrityError

    _run(_insert(env, name="a", terminal="/dev/ttys001", provider="codex", provider_session_id="t"))
    with pytest.raises(IntegrityError):
        _run(
            _insert(
                env, name="b", terminal="/dev/ttys002", provider="codex", provider_session_id="t"
            )
        )
    # Only Codex threads are held to one row, and a row that has no thread yet holds none.
    _run(
        _insert(
            env, name="c", terminal="/dev/ttys003", provider="claude_code", provider_session_id="t"
        )
    )
    _run(_insert(env, name="d", terminal="/dev/ttys004", provider="codex"))
    _run(_insert(env, name="e", terminal="/dev/ttys005", provider="codex"))
    assert sorted(row["name"] for row in _run(_rows(env))) == ["a", "c", "d", "e"]


def test_a_claim_the_store_refuses_as_a_second_holder_is_read_as_taken(env, monkeypatch):
    """Two launchers can both pass the claim's NOT EXISTS before either commits where the
    store lets writes overlap (PostgreSQL); the later one then meets the unique index. SQLite
    serializes the writes, so the guard is cut from the statement here to send the second
    claim to the index, as that race would."""
    since = time.time() - 1
    first = _run(_insert(env, name="a", terminal="/dev/ttys001", provider="codex"))
    second = _run(_insert(env, name="b", terminal="/dev/ttys002", provider="codex"))
    _rollout(env.codex["one"], "0199-shared", env.work, started=time.time())

    async def nothing_taken(db):
        return set()

    monkeypatch.setattr(sessions, "_codex_threads_taken", nothing_taken)
    unguarded = sessions._CLAIM_CODEX_THREAD.split(" AND NOT EXISTS (")[0]
    assert unguarded != sessions._CLAIM_CODEX_THREAD
    monkeypatch.setattr(sessions, "_CLAIM_CODEX_THREAD", unguarded)
    refused = []
    write = sessions._write

    async def watched(db, sql, params):
        try:
            return await write(db, sql, params)
        except Exception as exc:
            refused.append(type(exc).__name__)
            raise

    monkeypatch.setattr(sessions, "_write", watched)
    home, cwd = str(env.codex["one"]), str(env.work)
    claimed = [
        _run(sessions._record_codex_thread(env.store, row, home, cwd, since))
        for row in (first, second)
    ]

    assert claimed == ["0199-shared", None]
    assert refused == ["IntegrityError"]
    rows = {row["name"]: row["provider_session_id"] for row in _run(_rows(env))}
    assert rows == {"a": "0199-shared", "b": None}


def test_a_store_already_holding_a_thread_on_two_rows_opens_and_names_them(env, caplog):
    _run(sessions_ensure_table(env))
    assert _thread_index_present(env)
    # A store from before the index, on which two launchers both took one thread.
    now = time.time()
    conn = sqlite3.connect(env.db_path)
    try:
        conn.execute(f"DROP INDEX {_THREAD_INDEX}")
        for row_id, name in (("row-a", "a"), ("row-b", "b"), ("row-c", "c")):
            conn.execute(
                "INSERT INTO interactive_sessions (id, name, provider, provider_session_id, cwd, "
                "terminal, started_at, updated_at) VALUES (?, ?, 'codex', ?, ?, ?, ?, ?)",
                (row_id, name, "t-2" if name == "c" else "t-1", str(env.work), name, now, now),
            )
        conn.commit()
    finally:
        conn.close()

    caplog.set_level(logging.WARNING, logger="lionagi.state.db")
    assert sorted(row["id"] for row in _run(_rows(env))) == ["row-a", "row-b", "row-c"]
    assert not _thread_index_present(env)
    (logged,) = [r.getMessage() for r in caplog.records if _THREAD_INDEX in r.getMessage()]
    assert "row-a" in logged and "row-b" in logged and "t-1" in logged
    assert "row-c" not in logged and "t-2" not in logged

    # Once all but one of the rows let the thread go, the next open builds the index.
    conn = sqlite3.connect(env.db_path)
    try:
        conn.execute(
            "UPDATE interactive_sessions SET provider_session_id = NULL WHERE id = 'row-b'"
        )
        conn.commit()
    finally:
        conn.close()
    _run(sessions_ensure_table(env))
    assert _thread_index_present(env)


def test_the_thread_index_is_declared_alike_in_every_schema_path():
    """The reference schema, the metadata new stores are built from, and the migration
    existing stores are opened with, for both dialects."""
    import sqlalchemy as sa

    from lionhub.state.db import _SCHEMA_PATH
    from lionhub.state.schema_meta import metadata
    from lionhub.state.schema_migrations import MIGRATION_INDEXES

    def flat(sql: str) -> str:
        return re.sub(r"\s+", "", sql).lower().replace("ifnotexists", "").rstrip(";")

    expected = flat(
        f"CREATE UNIQUE INDEX {_THREAD_INDEX} "
        "ON interactive_sessions(provider_session_id) WHERE provider = 'codex'"
    )
    found = {}
    raw = sqlite3.connect(":memory:")
    try:
        lines = _SCHEMA_PATH.read_text().splitlines()
        raw.executescript(
            "\n".join(ln for ln in lines if not ln.strip().upper().startswith("PRAGMA"))
        )
        (found["schema.sql"],) = raw.execute(
            "SELECT sql FROM sqlite_master WHERE name = ?", (_THREAD_INDEX,)
        ).fetchone()
    finally:
        raw.close()
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        metadata.create_all(conn)
        found["metadata"] = conn.execute(
            sa.text("SELECT sql FROM sqlite_master WHERE name = :name"), {"name": _THREAD_INDEX}
        ).scalar_one()
    for dialect in ("sqlite", "postgresql"):
        (found[dialect],) = (sql for sql in MIGRATION_INDEXES[dialect] if _THREAD_INDEX in sql)
    assert {source: flat(sql) for source, sql in found.items()} == dict.fromkeys(found, expected)


# ---- a start time that could not be read -------------------------------------------------


def _sleeper() -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])


async def _judged(env, name="work") -> dict:
    async with env.store() as db:
        return await sessions.get_session(db, name)


@pytest.mark.parametrize("launcher", ["live", "gone"])
def test_a_launcher_with_no_recorded_start_time_cannot_be_judged_dead(env, launcher):
    """The launcher's start time was not readable when its row was written. Its pid exists:
    this process while it runs, or a later process holding the pid once it is gone. Which of
    the two cannot be told, so the row stays open."""
    other = _sleeper() if launcher == "gone" else None
    try:
        holder = os.getpid() if other is None else other.pid
        _run(sessions_ensure_table(env))
        _run(_insert(env, holder_pid=holder, holder_started=None))

        assert _run(_judged(env))["state"] == "starting"
        assert _run(_rows(env))[0]["ended_at"] is None
    finally:
        if other is not None:
            other.kill()
            other.wait()


def test_a_launcher_with_no_start_time_and_no_process_is_dead(env):
    pid, _ = _dead_process()
    _run(sessions_ensure_table(env))
    _run(_insert(env, holder_pid=pid, holder_started=None))

    row = _run(_judged(env))

    assert (row["state"], row["end_reason"]) == ("ended", "found_dead")


def test_a_child_with_no_recorded_start_time_reads_live_and_ends_unchecked(env, monkeypatch):
    holder, holder_started = _live_holder()
    child = _sleeper()
    signalled: list[tuple[int, int]] = []
    monkeypatch.setattr(
        sessions, "_signal", lambda pid, signum, group: signalled.append((pid, signum))
    )
    try:
        _run(sessions_ensure_table(env))
        _run(
            _insert(
                env,
                holder_pid=holder,
                holder_started=holder_started,
                pid=child.pid,
                pid_started=None,
            )
        )

        assert _run(_judged(env))["state"] == "live"
        result = _run(sessions.end_session("work", store=env.store, grace=0.2))

        assert (result["ended"], result["outcome"]) == (True, "closed_unchecked")
        assert signalled == []
        assert child.poll() is None
    finally:
        child.kill()
        child.wait()


# ---- the slot around the launch ----------------------------------------------------------


def test_a_program_that_cannot_be_started_gives_its_slot_back(env):
    env.profile("worker", model="claude_code/sonnet", account="alpha")
    _cap(env, "alpha", 1)

    def cannot_start(*args, **kwargs):
        raise OSError("no such program")

    with pytest.raises(InteractiveSessionError) as caught:
        _run(_start(env, popen=cannot_start))
    assert caught.value.kind == "unavailable"

    # The first caller, this process, is still alive; its slot is free all the same.
    assert _run(_start(env, "second", terminal="/dev/ttys002")) == 0
    reasons = {row["name"]: row["end_reason"] for row in _run(_rows(env))}
    assert reasons == {"work": "failed_to_start", "second": "exited"}


def test_a_session_that_never_started_cannot_be_resumed(env):
    """A Claude Code row holds the conversation id chosen before its launch; the program never
    ran, so there is no conversation behind that id and resume refuses."""
    env.profile("worker", model="claude_code/sonnet")

    def cannot_start(*args, **kwargs):
        raise OSError("no such program")

    with pytest.raises(InteractiveSessionError):
        _run(_start(env, popen=cannot_start))
    assert _run(_rows(env))[0]["provider_session_id"]

    with pytest.raises(InteractiveSessionError, match="never recorded its program") as caught:
        _run(sessions.resume_session("work", terminal="/dev/ttys001", store=env.store))
    assert caught.value.kind == "conflict"
    assert not (env.tmp / "launches.jsonl").exists()


def test_a_first_launch_found_dead_before_its_program_was_recorded_cannot_be_resumed(env):
    """The launcher was gone before it recorded the program's pid, so the row is closed as
    found dead with no pid: nothing shows a conversation behind its id, and resume refuses."""
    env.profile("worker", model="claude_code/sonnet")
    holder, holder_started = _dead_process()
    _run(sessions_ensure_table(env))
    _run(
        _insert(
            env,
            holder_pid=holder,
            holder_started=holder_started,
            provider_session_id="c-1",
            launch=1,
        )
    )
    row = _run(_judged(env))
    assert (row["state"], row["end_reason"], row["pid"]) == ("ended", "found_dead", None)

    with pytest.raises(InteractiveSessionError, match="never recorded its program") as caught:
        _run(sessions.resume_session("work", terminal="/dev/ttys001", store=env.store))
    assert caught.value.kind == "conflict"
    assert not (env.tmp / "launches.jsonl").exists()


def test_a_store_failure_after_the_spawn_keeps_the_slot_while_the_program_runs(env, monkeypatch):
    (env.logins / accounts.ACCOUNTS_FILE).write_text(
        f'[codex.alpha]\nhome = "{env.codex["one"]}"\nmax_concurrent = 1\n'
    )
    env.profile("worker", model="codex/gpt-5.5", account="alpha")
    monkeypatch.setenv("FAKE_SLEEP", "30")
    opened = {"n": 0}

    def failing_store():
        # Clearing, the insert and the pid write succeed; the first look for the Codex
        # thread, with the child running, finds the store gone.
        opened["n"] += 1
        if opened["n"] == 4:
            raise RuntimeError("the store went away")
        return StateDB(env.db_path)

    with pytest.raises(RuntimeError, match="the store went away"):
        _run(
            sessions.start_session(
                "work", profile="worker", terminal="/dev/ttys001", cwd=env.work, store=failing_store
            )
        )
    (row,) = _run(_rows(env))
    child = row["pid"]
    try:
        os.kill(child, 0)  # still running
        monkeypatch.setenv("FAKE_SLEEP", "0")
        with pytest.raises(InteractiveSessionError) as caught:
            _run(_start(env, "second", terminal="/dev/ttys002"))
        assert caught.value.kind == "conflict"
    finally:
        os.kill(child, signal.SIGKILL)


# ---- argv shapes -------------------------------------------------------------------------


def test_the_launch_argv_takes_no_prompt():
    launch = sessions.SessionLaunch(
        provider="claude_code",
        model="opus",
        effort=None,
        binary="claude",
        env={"CLAUDE_CODE_OAUTH_TOKEN": TOKEN},
        account="alpha",
        account_pool=None,
        account_cap=0,
        codex_home=None,
    )
    assert launch.argv("c-1", resume=False) == ["claude", "--session-id", "c-1", "--model", "opus"]
    assert launch.argv("c-1", resume=True) == ["claude", "--resume", "c-1", "--model", "opus"]
    assert TOKEN not in repr(launch)
