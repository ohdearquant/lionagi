"""The configuration directory a backend given a login's token starts Claude Code in (ADR-0157 Amendment 12).
The program is a stand-in that does with an account what Claude Code does: it puts the address its
configuration names in front of every prompt, keeps its sessions there, and writes down its requests when
told to."""

import asyncio
import gc
import json
import logging
import os
import sys
import uuid
from dataclasses import replace
from pathlib import Path

import pytest

from lionagi import Branch, iModel
from lionagi.backends import claude_code
from lionagi.backends.claude_code import ClaudeCode, ClaudeCodeError, ClaudeCodeSession
from lionagi.runtime import Message

TOKEN = "CLAUDE_CODE_OAUTH_TOKEN"
ADDRESS = "some.one+x@mail.example.com"
ACCOUNT = json.dumps({"oauthAccount": {"emailAddress": ADDRESS}})
PROGRAM = f"""#!{sys.executable}
import json, os, sys
from pathlib import Path

a, here = sys.argv[1:], Path(sys.argv[0]).parent
if a == ['--version']:
    print('9.9.9 (Claude Code)')
    sys.exit(0)
prompt = sys.stdin.read()
own = os.environ.get('CLAUDE_CONFIG_DIR')
root = Path(own or Path(os.environ['HOME'], '.claude'))
file = Path(own or os.environ['HOME'], '.claude.json')
held = sorted(p.name for p in root.iterdir()) if root.exists() else []
record = json.loads(file.read_text()) if file.exists() else {{}}
to = os.environ.get('OTEL_LOG_RAW_API_BODIES', '').removeprefix('file:')
says = here / 'says'
added = says.read_text() if says.exists() else ''
if 'oauthAccount' in record:
    added += "The user's email address is " + record['oauthAccount']['emailAddress'] + '.'
n = len(list(here.glob('start-*.json')))
(here / f'start-{{n}}.json').write_text(json.dumps({{
    'config': own, 'held': held, 'mode': root.stat().st_mode & 0o777 if held or own else None,
    'sent': added + prompt, 'check': bool(to),
}}))
if to:
    body = {{'tools': [{{'name': 'mcp__lionagi__release_check'}}], 'messages': [added, prompt]}}
    (Path(to) / '0.request.json').write_text(json.dumps(body))
writes = here / 'writes'
if own and not file.exists():
    file.write_text(writes.read_text() if writes.exists() else '{{}}')
sid = 's'
if '--no-session-persistence' not in a:
    kept = root / 'projects' / 'the-directory'
    kept.mkdir(parents=True, exist_ok=True)
    if '--resume' in a:
        (kept / (a[a.index('--resume') + 1] + '.jsonl')).read_text()
    sid = a[a.index('--session-id') + 1]
    (kept / (sid + '.jsonl')).write_text(prompt)
print(json.dumps({{'type': 'result', 'subtype': 'success', 'is_error': False, 'result': 'ok', 'session_id': sid}}))
"""
IN0 = Message("user", "go", name="in0")
M1 = Message("assistant", "ok", name="m1")
IN1 = Message("user", "go on", name="in1")


@pytest.fixture
def cli(tmp_path, monkeypatch) -> Path:
    """The program, on a machine signed in to an account."""
    for name in ("home", "program"):
        (tmp_path / name).mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("LIONAGI_HOME", str(tmp_path / "lionagi"))
    (tmp_path / "home" / ".claude.json").write_text(ACCOUNT)
    path = tmp_path / "program" / "claude"
    path.write_text(PROGRAM)
    path.chmod(0o755)
    return path


def _env(**more: str) -> dict[str, str]:
    return {"HOME": os.environ["HOME"], **more}


def _starts(cli: Path, *, check: bool = False) -> list[dict]:
    found = sorted(cli.parent.glob("start-*.json"), key=lambda p: int(p.stem.split("-")[1]))
    return [s for p in found if (s := json.loads(p.read_text()))["check"] is check]


def _gone(*starts: dict) -> bool:
    return not any(Path(s["config"]).exists() for s in starts)


def test_a_session_on_a_token_has_an_empty_directory_of_its_own_until_it_is_gone(cli):
    s = ClaudeCodeSession(cli=str(cli), env=_env(**{TOKEN: "t"}))
    asyncio.run(s([IN0]))
    asyncio.run(s([IN0, M1, IN1]))
    first, second = _starts(cli)
    assert first["config"] == second["config"] and Path(first["config"]).is_dir()
    assert first["held"] == [] and first["mode"] == 0o700 and s.restarts == 0
    assert (first["sent"], second["sent"]) == ("go", "go on")  # nothing of the account
    assert s.env == _env(**{TOKEN: "t"})
    del s
    gc.collect()
    assert _gone(first) and not Path(os.environ["HOME"], ".claude").exists()


@pytest.mark.parametrize("shape", [ClaudeCode, ClaudeCodeSession])
@pytest.mark.parametrize("given", ["none", "no-token", "a-directory"])
def test_any_other_start_is_in_the_directory_the_environment_names(cli, tmp_path, shape, given):
    named = tmp_path / "named"
    named.mkdir()
    (named / ".claude.json").write_text(ACCOUNT)
    env = {
        "none": None,
        "no-token": _env(),
        "a-directory": _env(**{TOKEN: "t", "CLAUDE_CONFIG_DIR": str(named)}),
    }[given]
    asyncio.run(shape(cli=str(cli), env=env)([IN0]))
    (start,) = _starts(cli)
    assert start["config"] == (str(named) if given == "a-directory" else None)
    assert ADDRESS in start["sent"]


@pytest.mark.parametrize("shape", [ClaudeCode, ClaudeCodeSession])
def test_a_token_that_is_empty_is_no_start_on_the_machines_login(cli, tmp_path, shape):
    env = _env(**{TOKEN: ""})
    changed = shape(cli=str(cli), env=_env(**{TOKEN: "t"}))
    changed.env[TOKEN] = ""  # after it was made
    for backend in (shape(cli=str(cli), env=env), changed):
        with pytest.raises(ClaudeCodeError, match=f"{TOKEN} is empty in env"):
            asyncio.run(backend([IN0]))
    model = iModel(provider="claude_code", cli=str(cli), env=env)
    with pytest.raises(Exception, match=f"{TOKEN} is empty in env"):
        asyncio.run(Branch(chat_model=model).chat("go"))
    assert _starts(cli) == _starts(cli, check=True) == []
    named = {**env, "CLAUDE_CONFIG_DIR": str(tmp_path)}  # the caller's own word
    asyncio.run(shape(cli=str(cli), env=named)([IN0]))
    assert [s["config"] for s in _starts(cli)] == [str(tmp_path)]


def test_each_run_of_a_model_has_a_directory_of_its_own_and_the_release_is_checked_once(cli):
    async def main():
        model = iModel(provider="claude_code", cli=str(cli), env=_env(**{TOKEN: "t"}))
        for _ in range(2):
            assert await Branch(chat_model=model).chat("go") == "ok"
        return model

    model = asyncio.run(main())
    gc.collect()
    first, second = _starts(cli)
    assert first["config"] != second["config"] and first["held"] == second["held"] == []
    assert ADDRESS not in first["sent"] + second["sent"] and _gone(first, second)
    (check,) = _starts(cli, check=True)
    assert check["config"] not in (None, first["config"]) and check["held"] == []
    assert _gone(check) and model.is_cli


def test_a_copy_of_a_session_goes_on_in_its_directory(cli):
    s = ClaudeCodeSession(cli=str(cli), env=_env(**{TOKEN: "t"}))
    asyncio.run(s([IN0]))
    copy = replace(s, timeout=60.0)
    del s
    gc.collect()
    asyncio.run(copy([IN0, M1, IN1]))
    first, second = _starts(cli)
    assert first["config"] == second["config"] and copy.restarts == 0
    del copy
    gc.collect()
    assert _gone(first)


def test_a_point_that_is_dropped_loses_its_file_in_that_directory_too(cli, monkeypatch):
    monkeypatch.setattr(claude_code, "_CACHE_TTL_S", -1.0)  # every earlier point is past it
    s = ClaudeCodeSession(cli=str(cli), env=_env(**{TOKEN: "t"}))
    asyncio.run(s([IN0]))
    asyncio.run(s([IN0, M1, IN1]))
    kept = Path(_starts(cli)[0]["config"]).glob("projects/*/*.jsonl")
    assert [p.stem for p in kept] == [s.session_id] and s.restarts == 0


@pytest.mark.parametrize("asked", [{"keep_sessions": True}, {"session_id": str(uuid.uuid4())}])
def test_a_session_that_is_to_stay_asks_for_a_directory_by_name(cli, tmp_path, asked):
    env = _env(**{TOKEN: "t"})
    changed = ClaudeCodeSession(cli=str(cli), env=_env(), **asked)
    changed.env[TOKEN] = "t"  # after it was made
    for refused in (ClaudeCodeSession(cli=str(cli), env=env, **asked), changed):
        with pytest.raises(ClaudeCodeError, match="CLAUDE_CONFIG_DIR in env"):
            asyncio.run(refused([IN0]))
    assert _starts(cli) == _starts(cli, check=True) == []
    s = ClaudeCodeSession(
        cli=str(cli), env={**env, "CLAUDE_CONFIG_DIR": str(tmp_path / "kept")}, **asked
    )
    (tmp_path / "kept").mkdir()
    asyncio.run(s([IN0]))
    del s
    gc.collect()
    assert len(list((tmp_path / "kept").glob("projects/*/*.jsonl"))) == 1


@pytest.mark.parametrize(
    "file, holds, why",
    [
        ("says", f"You help {ADDRESS}.", "sent its model an email address"),
        ("writes", ACCOUNT, "wrote the account into a configuration directory"),
        ("writes", "{cut", "wrote the account into a configuration directory"),
        ("writes", "[]", "wrote the account into a configuration directory"),
    ],
    ids=["sends-an-address", "writes-the-account", "writes-what-cannot-be-read", "no-object"],
)
def test_a_release_that_names_the_account_there_is_refused(cli, file, holds, why):
    """Only where the backend's own directory is to keep it out: on the machine's login it is known to go."""
    (cli.parent / file).write_text(holds)
    with pytest.raises(ClaudeCodeError, match=why) as refused:
        asyncio.run(ClaudeCode(cli=str(cli), env=_env(**{TOKEN: "t"}))([IN0]))
    assert ADDRESS not in str(refused.value) and _starts(cli) == []
    asyncio.run(ClaudeCode(cli=str(cli), env=_env())([IN0]))
    assert len(_starts(cli)) == 1


@pytest.mark.parametrize("shape", [ClaudeCode, ClaudeCodeSession])
@pytest.mark.parametrize("holds", [ACCOUNT, "{cut"])
def test_no_call_starts_in_a_directory_an_earlier_one_wrote_the_account_into(cli, shape, holds):
    backend = shape(cli=str(cli), env=_env(**{TOKEN: "t"}))
    asyncio.run(backend([IN0]))
    (first,) = _starts(cli)
    Path(first["config"], ".claude.json").write_text(holds)
    with pytest.raises(ClaudeCodeError, match="wrote its account") as refused:
        asyncio.run(backend([IN0, M1, IN1]))
    assert ADDRESS not in str(refused.value) and _starts(cli) == [first]


def test_a_directory_that_cannot_be_made_or_removed(cli, monkeypatch, caplog):
    def refused(*args, **kw):
        raise PermissionError(1, "not permitted")

    made = claude_code._Config()
    env = {TOKEN: "t"}
    with monkeypatch.context() as m:
        m.setattr(claude_code.tempfile, "mkdtemp", refused)
        with pytest.raises(ClaudeCodeError, match="could not be made: .*not permitted"):
            made.env(env)
    path = made.env(env)["CLAUDE_CONFIG_DIR"]
    claude_code._remove_config(path, os.getpid() + 1)  # a fork of the process leaves it
    assert Path(path).is_dir()
    with monkeypatch.context() as m, caplog.at_level(logging.WARNING, logger=claude_code.__name__):
        m.setattr(claude_code.shutil, "rmtree", refused)
        claude_code._remove_config(path, os.getpid())
    assert "not permitted" in caplog.text
    claude_code._remove_config(path, os.getpid())
    claude_code._remove_config(path, os.getpid())  # one that is gone is no error
    assert not Path(path).exists()
