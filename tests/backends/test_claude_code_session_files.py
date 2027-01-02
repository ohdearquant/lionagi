"""The files Claude Code keeps of the sessions a backend opened (ADR-0157 D10): which are removed,
when, and which never are. The program is a stand-in that keeps a session as Claude Code does, one file by the
session's id in a folder for its directory, and resumes none whose file is gone."""

import asyncio
import gc
import json
import logging
import os
import sys
import uuid
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from lionagi import Branch, iModel
from lionagi.backends import claude_code
from lionagi.backends.claude_code import ClaudeCodeError, ClaudeCodeSession
from lionagi.runtime import Message

RELEASE = "9.9.9"
KEEPS = f"""#!{sys.executable}
import json, os, sys, time
from pathlib import Path

a = sys.argv[1:]
if a == ['--version']:
    print('{RELEASE} (Claude Code)')
    sys.exit(0)
prompt = sys.stdin.read()
root = Path(os.environ.get('CLAUDE_CONFIG_DIR') or Path(os.environ['HOME'], '.claude'))
kept = root / 'projects' / 'the-directory'
kept.mkdir(parents=True, exist_ok=True)
held = ''
if '--resume' in a:
    sid = a[a.index('--resume') + 1]
    held = (kept / (sid + '.jsonl')).read_text()
if '--session-id' in a:
    sid = a[a.index('--session-id') + 1]
if '--no-session-persistence' not in a:
    (kept / (sid + '.jsonl')).write_text(held + prompt)
if 'hang' in prompt:
    time.sleep(30)
if 'fail' in prompt:
    sys.exit('it failed')
print(json.dumps({{'type': 'result', 'subtype': 'success', 'is_error': False, 'result': 'ok', 'session_id': sid}}))
"""
SYSTEM = Message("system", "the profile")
IN0 = Message("user", "go", name="in0")
M1 = Message("assistant", "ok", name="m1")
IN1 = Message("user", "go on", name="in1")
M2 = Message("assistant", "ok", name="m2")
IN2 = Message("user", "and on", name="in2")


@pytest.fixture
def cli(tmp_path, monkeypatch, releases_pass) -> str:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    path = tmp_path / "claude"
    path.write_text(KEEPS)
    path.chmod(0o755)
    return str(path)


def _kept(root: Path | None = None) -> set[str]:
    root = root or Path(os.environ["HOME"], ".claude")
    return {p.stem for p in root.glob("projects/*/*.jsonl")}


def _say(session: ClaudeCodeSession, *view: Message) -> None:
    asyncio.run(session([SYSTEM, *view]))


def test_the_files_of_a_session_are_there_while_it_goes_on_and_gone_with_the_backend(cli):
    s = ClaudeCodeSession(cli=cli)
    _say(s, IN0)
    first = s.session_id
    _say(s, IN0, M1, IN1)
    assert _kept() == {first, s.session_id} and first != s.session_id  # each call forks the last
    # another session of the program's in the same folder, which no backend opened
    folder = Path(os.environ["HOME"], ".claude", "projects", "the-directory")
    other = str(uuid.uuid4())
    (folder / f"{other}.jsonl").write_text("")
    (folder / f"{first}.txt").write_text("")
    del s
    gc.collect()
    assert _kept() == {other}
    assert {p.name for p in folder.iterdir()} == {f"{other}.jsonl", f"{first}.txt"}


def test_the_files_are_gone_when_the_interpreter_exits(cli, tmp_path):
    script = f"""
import asyncio
from pathlib import Path
from lionagi.backends import claude_code
from lionagi.runtime import Message
async def once(program, depends, check, *, wait):
    return float("inf"), None
claude_code._kept.once = once
s = claude_code.ClaudeCodeSession(cli={cli!r})
asyncio.run(s([Message('user', 'go', name='in0')]))
print(len(list(Path.home().glob('.claude/projects/*/*.jsonl'))))
"""

    async def run():
        p = await asyncio.create_subprocess_exec(
            sys.executable, "-c", script, stdout=asyncio.subprocess.PIPE
        )
        return p, (await p.communicate())[0]

    p, out = asyncio.run(run())
    assert p.returncode == 0 and out.strip() == b"1"
    assert _kept() == set()


def test_the_session_of_an_id_the_caller_gave_stays_and_what_was_forked_from_it_goes(cli):
    given = str(uuid.uuid4())
    s = ClaudeCodeSession(cli=cli, session_id=given)
    _say(s, IN0)
    _say(s, IN0, M1, IN1)
    assert len(_kept()) == 2
    del s
    gc.collect()
    assert _kept() == {given}
    # and a call of it that fails does not remove it either
    s = ClaudeCodeSession(cli=cli, session_id=given)
    with pytest.raises(ClaudeCodeError):
        _say(s, Message("user", "fail", name="in0"))
    assert _kept() == {given}


def test_sessions_that_are_to_stay_stay(cli):
    s = ClaudeCodeSession(cli=cli, keep_sessions=True)
    _say(s, IN0)
    _say(s, IN0, M1, IN1)
    with pytest.raises(ClaudeCodeError):
        _say(s, IN0, M1, IN1, M2, Message("user", "fail", name="in2"))
    del s
    gc.collect()
    assert len(_kept()) == 3


def test_a_point_past_the_caches_life_loses_its_file_and_the_session_goes_on(cli, monkeypatch):
    now = [0.0]
    monkeypatch.setattr(claude_code, "_clock", lambda: now[0])
    s = ClaudeCodeSession(cli=cli)
    _say(s, IN0)
    first = s.session_id
    now[0] = 10.0
    _say(s, IN0, M1, IN1)
    second = s.session_id
    now[0] = (
        10.0 + claude_code._CACHE_TTL_S
    )  # the first was last read at 10, as the second was made
    _say(s, IN0, M1, IN1, M2, IN2)
    assert first not in _kept()
    assert _kept() == {second, s.session_id} and s.restarts == 0  # the second was read just now


@pytest.mark.parametrize("ends", ["fails", "cancelled", "times-out"])
def test_a_call_that_fails_leaves_no_file_of_its_session(cli, ends):
    s = ClaudeCodeSession(cli=cli)
    _say(s, IN0)
    s.timeout = 1.0 if ends == "times-out" else 20.0
    text = "fail" if ends == "fails" else "hang"
    view = [SYSTEM, IN0, M1, Message("user", text, name="in1")]

    async def main():
        call = asyncio.create_task(s(view))
        if ends == "cancelled":
            while len(_kept()) < 2:
                await asyncio.sleep(0.01)
            call.cancel()
        await call

    with pytest.raises(asyncio.CancelledError if ends == "cancelled" else ClaudeCodeError):
        asyncio.run(main())
    assert _kept() == set()
    _say(s, IN0, M1, IN1)  # and it starts over in one of its own
    assert _kept() == {s.session_id} and s.restarts == 1


def test_a_file_that_cannot_be_removed_is_a_warning_and_the_call_stands(cli, monkeypatch, caplog):
    s = ClaudeCodeSession(cli=cli)
    _say(s, IN0)
    unlink = os.unlink

    def refused(path, **kw):
        if str(path).endswith(".jsonl"):
            raise PermissionError(1, "not permitted", str(path))
        unlink(path, **kw)

    monkeypatch.setattr(claude_code.os, "unlink", refused)
    monkeypatch.setattr(claude_code, "_CACHE_TTL_S", -1.0)  # every earlier point is past it
    with caplog.at_level(logging.WARNING, logger=claude_code.__name__):
        _say(s, IN0, M1, IN1)
    assert "not permitted" in caplog.text and s.restarts == 0
    monkeypatch.undo()


def test_a_session_is_looked_for_where_the_child_keeps_it(cli, tmp_path):
    """The configuration directory of the environment the child is given, its folder of sessions a link."""
    root, elsewhere = tmp_path / "config", tmp_path / "elsewhere"
    root.mkdir()
    elsewhere.mkdir()
    (root / "projects").symlink_to(elsewhere)
    env = {"HOME": os.environ["HOME"], "CLAUDE_CONFIG_DIR": str(root)}
    s = ClaudeCodeSession(cli=cli, env=env)
    _say(s, IN0)
    assert _kept(root) == {s.session_id} and _kept() == set()
    del s
    gc.collect()
    assert _kept(root) == set() and (elsewhere / "the-directory").is_dir()


def test_only_a_regular_file_by_the_sessions_name_is_removed(tmp_path):
    session = str(uuid.uuid4())
    target = tmp_path / "target"
    target.write_text("")
    (tmp_path / "projects" / "a" / f"{session}.jsonl").mkdir(parents=True)
    (tmp_path / "projects" / "b").mkdir()
    (tmp_path / "projects" / "b" / f"{session}.jsonl").symlink_to(target)
    (tmp_path / "projects" / f"{session}.jsonl").write_text("")  # in no folder
    (tmp_path / "projects" / "c").mkdir()
    (tmp_path / "projects" / "c" / f"{session}.jsonl").write_text("")
    claude_code._remove_session(session, tmp_path / "projects")
    left = {str(p.relative_to(tmp_path)) for p in tmp_path.rglob(f"{session}.jsonl")}
    assert left == {f"projects/{d}{session}.jsonl" for d in ("", "a/", "b/")}
    assert target.exists() and (tmp_path / "projects" / "c").is_dir()
    claude_code._remove_session(session, tmp_path / "nowhere")  # nothing there is no error
    with pytest.raises(ValueError):
        claude_code._remove_session("../target", tmp_path / "projects")


def test_a_folder_that_is_a_link_is_looked_in_and_stays(tmp_path):
    """The program writes through a link its user made of a folder, so the file is there to remove."""
    session, other = str(uuid.uuid4()), str(uuid.uuid4())
    elsewhere, projects = tmp_path / "elsewhere", tmp_path / "projects"
    elsewhere.mkdir()
    projects.mkdir()
    (projects / "linked").symlink_to(elsewhere)
    for name in (session, other):
        (elsewhere / f"{name}.jsonl").write_text("")
    claude_code._remove_session(session, projects)
    assert [p.stem for p in elsewhere.iterdir()] == [other] and (projects / "linked").is_symlink()


def test_sessions_that_cannot_be_looked_for_are_a_warning(tmp_path, monkeypatch, caplog):
    def refused(path):
        raise PermissionError(13, "may not be read", str(path))

    session = str(uuid.uuid4())
    with caplog.at_level(logging.WARNING, logger=claude_code.__name__):
        claude_code._remove_session(session, tmp_path / "nowhere")
        assert not caplog.records
        monkeypatch.setattr(claude_code.os, "scandir", refused)
        claude_code._remove_session(session, tmp_path)
        monkeypatch.undo()
    assert "may not be read" in caplog.text


@pytest.mark.parametrize("elsewhere", [False, True], ids=["found-nowhere", "found-in-another"])
def test_folders_that_cannot_be_looked_in_are_one_warning_unless_the_file_is_met(
    tmp_path, monkeypatch, caplog, elsewhere
):
    session = str(uuid.uuid4())
    for folder in ("closed-1", "closed-2", "open"):
        (tmp_path / folder).mkdir()
    (tmp_path / "a-file").write_text("")
    kept = tmp_path / "open" / f"{session}.jsonl"
    if elsewhere:
        kept.write_text("")
    lstat = os.lstat

    def refused(path, **kw):
        if "closed" in str(path) and str(path).endswith(".jsonl"):
            raise PermissionError(13, "may not be looked in", str(path))
        return lstat(path, **kw)

    with caplog.at_level(logging.WARNING, logger=claude_code.__name__), monkeypatch.context() as m:
        m.setattr(claude_code.os, "lstat", refused)
        claude_code._remove_session(session, tmp_path)
    assert ["may not be looked in" in r.getMessage() for r in caplog.records] == (
        [] if elsewhere else [True]
    )
    assert not kept.exists()


def test_a_fork_of_the_process_removes_none_of_its_sessions(cli):
    s = ClaudeCodeSession(cli=cli)
    _say(s, IN0)
    claude_code._remove_sessions(s._sessions._own, os.getpid() + 1)
    assert _kept() == {s.session_id}


def test_a_copy_of_a_backend_goes_on_from_its_sessions_after_it_is_gone(cli):
    s = ClaudeCodeSession(cli=cli)
    _say(s, IN0)
    copy = replace(s, timeout=60.0)
    del s
    gc.collect()
    _say(copy, IN0, M1, IN1)
    assert len(_kept()) == 2 and copy.restarts == 0
    del copy
    gc.collect()
    assert _kept() == set()


def test_an_acting_session_keeps_one_file_until_it_starts_over(cli, monkeypatch):
    class Server:
        def __init__(self, *args, **kw):
            self.config, self.refused = "turn.json", []

        async def start(self): ...
        async def close(self): ...

    monkeypatch.setattr(claude_code, "ToolServer", Server)
    actor = SimpleNamespace(name="worker", runs={"r": SimpleNamespace(turn=1)})
    s = ClaudeCodeSession(cli=cli, actor=actor)
    view = [replace(m, run="r") for m in (SYSTEM, IN0, M1, IN1)]
    asyncio.run(s(view[:2]))
    first = s.session_id
    asyncio.run(s(view))
    assert _kept() == {first} == {s.session_id}
    fold = Message("system", "folded", name="e1", spec="fold", run="r")
    asyncio.run(s([*view, fold]))
    assert s.restarts == 1 and _kept() == {s.session_id} != {first}


@pytest.mark.parametrize("keep", [False, True])
async def test_a_run_of_a_branch_leaves_no_session_file_unless_told_to(cli, keep, monkeypatch):
    async def no_tools(self):
        self.config = "turn.json"

    monkeypatch.setattr(claude_code.ToolServer, "start", no_tools)

    def look() -> str:
        """Looks."""
        return "seen"

    model = iModel(provider="claude_code", cli=cli, **({"keep_sessions": True} if keep else {}))
    branch = Branch(chat_model=model, tools=[look])
    said = [m async for m in branch.run("go", tools=True)]
    assert said and "ok" in str(branch.messages[-1].content)
    gc.collect()
    assert len(_kept()) == int(keep)
    assert json.dumps(model.to_dict()["options"]) == ('{"keep_sessions": true}' if keep else "{}")
