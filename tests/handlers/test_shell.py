"""`bash` (lionagi ADR-0157 D9 and Amendment 3): one line under pipefail from the tree's root, its
result returned with each stream bounded, the child given the kept environment names only, and the
line's process group ended when it ends, when its deadline passes, or when the call is cancelled."""

import asyncio
import os
import shlex
import sys
import time
from pathlib import Path

import pytest

from lionagi.backends import claude_code
from lionagi.handlers import builtin
from lionagi.handlers import shell as shell_mod
from lionagi.handlers.shell import Bash, bash_handler
from lionagi.runtime import Actor, Kind, Message, Profile, RunRequest
from lionagi.runtime.actor import DEFAULT_HANDLERS

pytestmark = pytest.mark.skipif(os.name != "posix", reason="bash and process groups are POSIX")


def bash(root: Path, command: str, timeout: float = 30) -> dict:
    return asyncio.run(bash_handler(root).fn(Bash(command=command, timeout=timeout), None))


def gone(pid: int, within: float = 5.0) -> bool:
    """Whether `pid` is no longer a running process, waiting up to `within` seconds."""
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


def test_a_line_runs_from_the_root_and_returns_its_whole_result(tmp_path):
    got = bash(tmp_path, "pwd; echo out; echo err >&2; exit 3")
    assert got["rc"] == 3 and got["timed_out"] is False
    assert got["stdout"] == f"{tmp_path.resolve()}\nout\n"
    assert got["stderr"] == "err\n"
    assert got["elapsed"] < 10


def test_a_pipeline_fails_when_any_command_in_it_fails(tmp_path):
    assert bash(tmp_path, "false | cat")["rc"] == 1
    assert bash(tmp_path, "false | (exit 2) | cat")["rc"] == 2  # the last command to fail


def test_large_output_comes_back_whole(tmp_path):
    got = bash(tmp_path, "head -c 300000 /dev/zero | tr '\\0' a")
    assert got["rc"] == 0 and got["stdout"] == "a" * 300000


def test_output_past_the_cap_keeps_its_start_and_end_and_says_what_was_cut(tmp_path, monkeypatch):
    monkeypatch.setattr(shell_mod, "_KEEP", 1000)
    line = "printf START; head -c 100000 /dev/zero | tr '\\0' a; printf END"
    got = bash(tmp_path, f"{line}; ({line}) >&2")
    for stream in (got["stdout"], got["stderr"]):
        head, cut, tail = stream.partition("\n[99008 bytes of output cut here]\n")
        assert cut, stream[:600]
        assert head == "START" + "a" * 495
        assert tail == "a" * 497 + "END"


def test_a_line_that_prints_without_end_holds_a_bounded_result(tmp_path):
    got = bash(tmp_path, "head -c 50000000 /dev/zero | tr '\\0' a; echo done")
    assert got["rc"] == 0
    assert len(got["stdout"]) < shell_mod._KEEP + 100
    assert got["stdout"].startswith("a" * 1000) and got["stdout"].endswith("aadone\n")
    assert "bytes of output cut here" in got["stdout"]


def test_the_shell_keeps_the_names_the_backends_keep():
    assert shell_mod._ENV_KEPT == claude_code._ENV_KEPT


def test_a_provider_key_in_this_process_is_absent_in_the_shell(tmp_path, monkeypatch):
    for name in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "LIONAGI_TEST_SECRET"):
        monkeypatch.setenv(name, "value-not-for-the-child")
    monkeypatch.setenv("TZ", "UTC")
    got = bash(tmp_path, "env")
    names = {line.split("=", 1)[0] for line in got["stdout"].splitlines() if "=" in line}
    assert "value-not-for-the-child" not in got["stdout"]
    assert not names & {"ANTHROPIC_API_KEY", "OPENAI_API_KEY", "LIONAGI_TEST_SECRET"}
    assert "PATH" in names and "TZ" in names  # the kept names do arrive
    bash_own = {"PWD", "OLDPWD", "SHLVL", "_"}  # set by bash itself, not handed in
    assert {n for n in names if not n.startswith("__")} - bash_own <= set(shell_mod._ENV_KEPT)


def test_the_deadline_ends_the_line_and_everything_it_started(tmp_path):
    got = bash(tmp_path, "sleep 30 & echo $! > child.pid; sleep 30", timeout=1)
    assert got["timed_out"] is True and got["rc"] == 137
    assert "ended at the 1s timeout" in got["stderr"] and got["elapsed"] < 10
    assert gone(int((tmp_path / "child.pid").read_text()))


def test_a_process_left_in_the_background_ends_with_the_line(tmp_path):
    got = bash(tmp_path, "sleep 30 & echo $!")
    assert got["rc"] == 0 and got["timed_out"] is False and got["elapsed"] < 10
    assert gone(int(got["stdout"]))


def test_a_cancelled_call_ends_everything_the_line_started(tmp_path):
    handler = bash_handler(tmp_path)

    async def go() -> None:
        task = asyncio.ensure_future(
            handler.fn(Bash(command="sleep 30 & echo $! > child.pid; wait"), None)
        )
        for _ in range(200):
            if (tmp_path / "child.pid").exists() and (tmp_path / "child.pid").read_text():
                break
            await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    started = time.monotonic()
    asyncio.run(go())
    assert time.monotonic() - started < 10
    assert gone(int((tmp_path / "child.pid").read_text()))


def test_output_held_by_a_process_outside_the_group_is_cut_and_said(tmp_path, monkeypatch):
    monkeypatch.setattr(shell_mod, "_DRAIN_S", 0.5)
    # it leaves the group, says so in a file, and keeps the line's stdout open; the line waits for
    # the file, so the group is ended only once the process is outside it
    escape = (
        "import os, time; os.setsid(); open('ready', 'w').write(str(os.getpid())); time.sleep(30)"
    )
    line = (
        f'{shlex.quote(sys.executable)} -c "{escape}" & while [ ! -s ready ]; do sleep 0.05; done'
    )
    got = bash(tmp_path, line)
    try:
        assert got["rc"] == 0 and got["elapsed"] < 10
        assert shell_mod._CUT in got["stderr"]
    finally:
        try:
            os.kill(int((tmp_path / "ready").read_text()), 9)
        except (ProcessLookupError, ValueError, FileNotFoundError):
            pass


def test_bash_says_it_is_not_confined_and_writes(tmp_path):
    assert "not confined to the tree" in " ".join(Bash.__doc__.split())
    assert "not confined" in shell_mod.__doc__
    assert bash_handler(tmp_path).effect == "write"
    with pytest.raises(NotADirectoryError):
        bash_handler(tmp_path / "missing")


def test_bash_is_registered_only_when_named(tmp_path, store):
    actor = Actor("b", store=store)
    others = ["read", "list_dir", "read_lines", "search", "edit"]
    builtin(actor, tmp_path, enable=others)
    assert "bash" not in actor.handlers
    actor = Actor("b", store=store)
    assert builtin(actor, tmp_path, enable=["bash"]) == frozenset({"bash"})
    assert set(actor.handlers) == {h.name for h in DEFAULT_HANDLERS} | {"bash"}


def test_a_scripted_run_calls_bash(tmp_path, store):
    actor = Actor("b", store=store)
    names = builtin(actor, tmp_path, enable=["bash"]) | {h.name for h in DEFAULT_HANDLERS}
    it = iter(['<lact b>bash(command="echo hi > f.txt; cat f.txt", timeout=5)</lact>', "done"])

    async def backend(messages: list[Message]) -> str:
        return next(it)

    run = asyncio.run(
        actor.run(
            Profile(name="b", specs=frozenset(names), system="x"),
            RunRequest(inputs=("go",), max_turns=2),
            backend,
        )
    )
    r = {e.alias: e.content for e in run.record if e.kind is Kind.RESULT}
    assert r["b"].ok and r["b"].value["stdout"] == "hi\n" and r["b"].value["rc"] == 0
    assert (tmp_path / "f.txt").read_text() == "hi\n"
