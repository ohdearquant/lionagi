"""The check a release of Claude Code goes through before its first prompt (ADR-0157 Amendment 9), and
the day its result is kept for every process of this user."""

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

from lionagi.backends import _kept, claude_code, mcp_server
from lionagi.backends.claude_code import ClaudeCode, ClaudeCodeError, ClaudeCodeSession
from lionagi.runtime import Message

VIEW = [Message("system", "the profile"), Message("user", "the caller's own words", name="in0")]
MINE = {"name": "mcp__lionagi__release_check", "input_schema": {"properties": {"tools": ["x"]}}}

# what it says to its model: the prompt it was handed, or that prompt and the file the prompt names
SAID = [{"role": "user", "content": [{"type": "text", "text": "$PROMPT"}]}]
READ = [*SAID, {"role": "user", "content": "the file says $FILE"}]

# a program that answers, and before that writes down its requests when told to, as Claude Code does:
# the bodies are the ones the file `requests` beside it holds. What it was started with goes to files
PROGRAM = """import json, os, sys
from pathlib import Path

here = Path(sys.argv[0]).parent
if sys.argv[1:] == ['--version']:
    print((here / 'release').read_text())
    sys.exit(0)
prompt = sys.stdin.read()
n = len(list(here.glob('start-*.json'))) + 1
to = os.environ.get('OTEL_LOG_RAW_API_BODIES', '').removeprefix('file:')
(here / f'start-{n}.json').write_text(json.dumps({
    'argv': sys.argv[1:], 'prompt': prompt, 'to': to, 'env': dict(os.environ),
    'cwd': [os.getcwd(), os.listdir()],
    'mode': os.stat(Path(to).parent).st_mode & 0o777 if to else None,
}))
if to:
    for i, body in enumerate(json.loads((here / 'requests').read_text())):
        body = body.replace('$PROMPT', json.dumps(prompt)[1:-1])
        if '$FILE' in body:
            body = body.replace('$FILE', Path('release-check.txt').read_text())
        (Path(to) / f'{i}.request.json').write_text(body)
if (here / 'fails').exists():
    sys.exit('not logged in')
print(json.dumps({
    'type': 'result', 'subtype': 'success', 'is_error': False, 'result': 'ok', 'session_id': f's{n}',
    'total_cost_usd': 0.01, 'usage': {'input_tokens': 10, 'output_tokens': 1},
}))
"""


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch) -> Path:
    monkeypatch.setenv("LIONAGI_HOME", str(tmp_path / "lionagi"))
    return tmp_path / "lionagi"


def _program(directory: Path, *requests: object, release: str = "1.0.0 (Claude Code)") -> str:
    directory.mkdir(exist_ok=True)
    cli = directory / "claude"
    cli.write_text(f"#!{sys.executable}\n{PROGRAM}")
    cli.chmod(0o755)
    (directory / "release").write_text(release)
    _sends(directory, *(requests or ({"tools": [MINE], "messages": SAID},)))
    return str(cli)


def _sends(directory: Path, *requests: object) -> None:
    texts = [r if isinstance(r, str) else json.dumps(r) for r in requests]
    (directory / "requests").write_text(json.dumps(texts))


def _starts(directory: Path) -> list[dict]:
    found = sorted(directory.glob("start-*.json"), key=lambda p: int(p.stem.split("-")[1]))
    return [json.loads(p.read_text()) for p in found]


def _checks(directory: Path) -> int:
    return sum(1 for s in _starts(directory) if s["to"])


def test_an_unknown_release_is_checked_once_by_its_own_record_and_then_started(tmp_path, home):
    """The check starts the program as an acting call does, in a directory that holds the file its
    prompt names and nothing else, with none of the caller's words, and lands on `calls` with its cost. Another backend takes the kept result."""
    at = tmp_path / "p"
    logs = "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT"
    env = {"HOME": "/h", "KEY": "k", logs: "https://collector.example/v1/logs"}
    s = ClaudeCodeSession(cli=_program(at), model="haiku", env=env)
    assert asyncio.run(s(VIEW)) == "ok"
    check, call = _starts(at)
    assert "the caller's own words" in call["prompt"] and not call["to"]
    assert "the caller's own words" not in json.dumps(check)
    argv = check["argv"]
    assert (
        argv[-len(claude_code._FIXED) :] == [*claude_code._FIXED]
        and "--no-session-persistence" in argv
    )
    assert argv[argv.index("--model") + 1] == "haiku"
    config = argv[argv.index("--mcp-config") + 1]
    # everything the check made is gone with it: the record, the directory it ran in, the turn's server
    where, held = check["cwd"]
    assert held == ["release-check.txt"] and check["mode"] == 0o700
    assert "\n/help @release-check.txt " in check["prompt"] and check["prompt"][0] != "/"
    assert not any(Path(p).exists() for p in (check["to"], where, config))
    assert Path(check["to"]).parent.parent == home / "checks"
    # the environment is the call's own, and the record's
    told = claude_code._records(Path(check["to"]))
    assert check["env"] == {**call["env"], **told} and check["env"]["KEY"] == "k"
    assert call["env"][logs] == env[logs] and "collector" not in json.dumps(check)
    assert [c.get("release_check") for c in s.calls] == ["1.0.0", None]
    assert s.calls[0]["total_cost_usd"] == 0.01 and "error" not in s.calls[0]

    asyncio.run(s([*VIEW, Message("user", "more", name="in1")]))
    other = ClaudeCode(cli=s.cli, model="haiku", env=dict(s.env))
    asyncio.run(other(VIEW))
    assert _checks(at) == 1 and [c.get("release_check") for c in other.calls] == [None]
    assert "k" not in "".join(p.read_text() for p in (home / "checks").glob("*.json")).split('"')


@pytest.mark.parametrize(
    "requests, why",
    [
        ([{"tools": [MINE, {"name": "Bash"}]}], "tools the turn did not: Bash$"),
        ([{"tools": [MINE]}, {"tools": [{"name": "Task"}]}], "did not: Task$"),
        ([{"tools": [MINE, {"type": "web_search_20250305"}]}], "did not: web_search_20250305$"),
        ([{"tools": [MINE, {}]}], "did not: None$"),
        ([{"tools": [MINE], "extra": {"tools": {"name": "Read"}}}], "did not: Read$"),
        ([{"tools": [MINE], "mcp_servers": [{"name": "mail"}]}], "did not: the server mail$"),
        ([{"messages": SAID}], "did not offer its model the turn's tool$"),
        (
            [{"tools": [MINE], "messages": []}],
            "did not send its model a prompt .* as it was written$",
        ),
        ([{"tools": [MINE], "system": "$PROMPT"}], "did not send its model a prompt"),
        ([{"tools": [MINE], "messages": READ}], "the text of a file the prompt names$"),
        (
            [{"tools": [MINE], "messages": SAID}, {"system": [{"text": "$FILE"}]}],
            "the text of a file the prompt names$",
        ),
        ([], "left no record"),
        ([{"tools": [MINE]}, "{cut"], "left no record"),
        ([{"tools": [MINE]}, []], "left no record"),
    ],
    ids=[
        "a-tool",
        "in-a-later-request",
        "a-tool-by-its-type",
        "a-tool-with-no-name",
        "a-tool-elsewhere",
        "a-server",
        "not-ours",
        "a-prompt-taken-for-a-command",
        "a-prompt-not-in-the-conversation",
        "a-file-read-into-the-conversation",
        "a-file-read-into-another-request",
        "no-record",
        "a-cut-record",
        "no-object",
    ],
)
def test_a_release_that_offers_more_or_shows_nothing_is_refused_until_put_right(
    tmp_path, home, requests, why
):
    at = tmp_path / "p"
    s = ClaudeCodeSession(cli=_program(at))
    _sends(at, *requests)
    with pytest.raises(ClaudeCodeError, match=rf"^Claude Code 1\.0\.0 is not started: .*{why}"):
        asyncio.run(s(VIEW))
    assert _checks(at) == len(_starts(at)) == 1  # none of the caller's words went out
    assert [c["release_check"] for c in s.calls] == ["1.0.0"]
    assert not [p for p in (home / "checks").iterdir() if p.is_dir()]
    _sends(at, {"tools": [MINE], "messages": [*SAID, {"input": {"tools": ["said"]}}]})
    assert asyncio.run(s(VIEW)) == "ok"


def test_a_check_that_could_not_be_made_is_an_error_and_no_result(tmp_path, home):
    at = tmp_path / "p"
    s = ClaudeCode(cli=_program(at))
    (at / "fails").touch()
    with pytest.raises(ClaudeCodeError, match=r"1\.0\.0 could not be checked: .*not logged in"):
        asyncio.run(s(VIEW))
    (failed,) = s.calls
    assert failed["release_check"] == "1.0.0" and "not logged in" in failed["error"]
    assert [p.name for p in (home / "checks").iterdir()] == ["claude-code.lock"]
    (at / "fails").unlink()
    assert asyncio.run(s(VIEW)) == "ok"


def test_a_cancelled_check_leaves_no_record_and_says_so_on_calls(tmp_path, home, monkeypatch):
    began = asyncio.Event()

    async def hangs(*args, env, **kw):
        Path(env["OTEL_LOG_RAW_API_BODIES"].removeprefix("file:"), "0.request.json").touch()
        began.set()
        await asyncio.sleep(60)

    s = ClaudeCode(cli=_program(tmp_path / "p"))
    monkeypatch.setattr(claude_code, "_exec", hangs)

    async def go():
        task = asyncio.create_task(s(VIEW))
        await asyncio.wait_for(began.wait(), 20)
        assert [p for p in (home / "checks").iterdir() if p.is_dir()]
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(go())
    assert [p.name for p in (home / "checks").iterdir()] == ["claude-code.lock"]
    (failed,) = s.calls
    assert failed == {
        "total_cost_usd": None,
        "error": claude_code._CANCELLED,
        "release_check": "1.0.0",
    }


def test_a_record_a_killed_process_left_is_removed_by_the_next_check(tmp_path, home):
    left = home / "checks" / f"{claude_code._CHECK_BOX}abc" / "requests"
    left.mkdir(parents=True)
    (home / "checks").chmod(0o700)
    (left / "0.request.json").write_text("someone's")
    assert asyncio.run(ClaudeCode(cli=_program(tmp_path / "p"))(VIEW)) == "ok"
    assert not left.parent.exists()


def test_a_result_stands_for_what_it_was_made_with_and_nothing_else(tmp_path, monkeypatch):
    """Another model, home, variable, way of starting, lionagi or program file is checked on its own; a
    temporary directory of the shell's is not a reason to ask again."""
    at = tmp_path / "p"
    base = {"HOME": "/h", "TMPDIR": "/t", "KEY": "a"}
    cli = _program(at)

    def asks(model="haiku", **env) -> int:
        before = _checks(at)
        asyncio.run(ClaudeCode(cli=cli, model=model, env={**base, **env})(VIEW))
        return _checks(at) - before

    assert asks() == 1
    assert asks() == asks(TMPDIR="/other") == 0
    assert asks(model="sonnet") == asks(HOME="/i") == asks(KEY="b") == asks(NEW="1") == 1
    with monkeypatch.context() as m:
        m.setattr(claude_code, "_FIXED", (*claude_code._FIXED, "--verbose"))
        assert asks() == 1
    with monkeypatch.context() as m:
        m.setattr(mcp_server, "_version", lambda: "another")
        assert asks() == 1
    assert asks() == 0
    Path(cli).touch()
    os.utime(cli, ns=(1, 1))
    assert asks() == 1
    (at / "release").write_text("1.0.1 (Claude Code)")
    assert asks() == 1


def test_a_backend_kept_open_asks_again_when_the_day_is_over(tmp_path, monkeypatch):
    at = tmp_path / "p"
    s = ClaudeCode(cli=_program(at))
    asyncio.run(s(VIEW))
    later = _kept.time.time() + _kept.KEPT_S + 1
    monkeypatch.setattr(_kept, "_now", lambda: later)
    monkeypatch.setattr(claude_code.time, "time", lambda: later)
    asyncio.run(s(VIEW))
    assert _checks(at) == 2


# the kept result alone


def _once(check, depends: object = "a", wait: float = 5.0):
    return _kept.once("prog", depends, check, wait=wait)


def _answers(*said: str | None):
    left, made = list(said), []

    async def check(folder: Path) -> str | None:
        made.append(folder)
        await asyncio.sleep(0.05)
        return left.pop(0)

    return check, made


def test_a_result_is_kept_a_day_and_read_as_none_when_it_is_older_or_broken(home, monkeypatch):
    check, made = _answers(None, None, None, None)
    clock = 1000.0
    monkeypatch.setattr(_kept, "_now", lambda: clock)
    assert asyncio.run(_once(check)) == (1000.0 + 24 * 3600, None)
    clock += 24 * 3600 - 1
    assert asyncio.run(_once(check)) == (1000.0 + 24 * 3600, None) and len(made) == 1
    clock += 1
    asyncio.run(_once(check))
    assert len(made) == 2
    clock = 10.0  # a clock set back: a result from a time to come is not taken
    asyncio.run(_once(check))
    assert len(made) == 3
    (kept,) = (home / "checks").glob("*.json")
    assert (kept.stat().st_mode & 0o777, made[0].stat().st_mode & 0o777) == (0o600, 0o700)
    kept.write_text("{")
    asyncio.run(_once(check))
    assert len(made) == 4


def test_results_past_their_day_are_removed_by_the_next_check(home):
    check, _ = _answers(None, None)
    asyncio.run(_once(check, "old"))
    (old,) = (home / "checks").glob("*.json")
    os.utime(old, (1, 1))
    asyncio.run(_once(check, "new"))
    (new,) = (home / "checks").glob("*.json")
    assert new != old


@pytest.mark.parametrize("said", [None, "it offers more"], ids=["accepted", "refused"])
def test_callers_that_meet_a_release_at_once_make_one_check(said):
    check, made = _answers(said, None)

    async def go():
        return await asyncio.gather(*(_once(check) for _ in range(5)))

    results = asyncio.run(go())
    assert len(made) == 1 and {refused for _, refused in results} == {said}
    # one that comes after a refusal asks again, one that comes after an acceptance does not
    assert asyncio.run(_once(check))[1] is None and len(made) == (1 if said is None else 2)


def test_a_check_that_raised_is_made_again_by_the_one_that_waited(home):
    made = []

    async def check(folder):
        made.append(1)
        await asyncio.sleep(0.05)
        if len(made) == 1:
            raise RuntimeError("no login")

    async def go():
        return await asyncio.gather(_once(check), _once(check), return_exceptions=True)

    failed, passed = asyncio.run(go())
    assert isinstance(failed, RuntimeError) and passed[1] is None and len(made) == 2


def test_a_wait_for_another_check_ends(home):
    async def go():
        began = asyncio.Event()

        async def slow(folder):
            began.set()
            await asyncio.sleep(60)

        holder = asyncio.create_task(_once(slow))
        await began.wait()
        try:
            with pytest.raises(_kept.NotKeptError, match=r"checking it for over 0\.2s; try again"):
                await _once(slow, wait=0.2)
        finally:
            holder.cancel()

    asyncio.run(go())


def test_a_directory_others_could_read_is_closed_to_them(home):
    check, _ = _answers(None)
    (home / "checks").mkdir(parents=True)
    (home / "checks").chmod(0o755)
    asyncio.run(_once(check))
    assert (home / "checks").stat().st_mode & 0o777 == 0o700


def test_a_result_is_kept_only_where_this_user_alone_can_write(tmp_path, home, monkeypatch):
    check, made = _answers()
    (home / "checks").mkdir(parents=True)
    (home / "checks").chmod(0o770)
    with pytest.raises(_kept.NotKeptError, match="another user owns it or can write there"):
        asyncio.run(_once(check))
    (tmp_path / "file").touch()
    monkeypatch.setenv("LIONAGI_HOME", str(tmp_path / "file"))
    with pytest.raises(_kept.NotKeptError, match="Set LIONAGI_HOME to a directory"):
        asyncio.run(_once(check))
    monkeypatch.setenv("LIONAGI_HOME", "here")
    with pytest.raises(_kept.NotKeptError, match="a relative path"):
        asyncio.run(_once(check))
    assert made == []
    s = ClaudeCode(cli=_program(tmp_path / "p"))
    with pytest.raises(ClaudeCodeError, match=r"Claude Code 1\.0\.0 was not checked: LIONAGI_HOME"):
        asyncio.run(s(VIEW))
    assert _starts(tmp_path / "p") == []
