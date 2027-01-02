"""The Claude Code backend (lionagi ADR-0157 D6): the arguments it starts its program with, the
release it refuses, what each turn sends, when a session starts over, and a session that acts through
the turn's tool server."""

import asyncio
import json
import os
import re
import sys
import time
import uuid
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import BaseModel

from lionagi.backends import _agent, claude_code
from lionagi.backends.claude_code import ClaudeCode, ClaudeCodeError, ClaudeCodeSession
from lionagi.ln import _child
from lionagi.runtime import Actor, Exhausted, Kind, Message, Profile, Run, RunRequest

RELEASE = "9.9.9"
_VERSION = claude_code._version  # the real read of the program's release, for the cases about it


@pytest.fixture(autouse=True)
def program(monkeypatch, releases_pass):
    """Every backend here runs on a release that passes its check, unless a case says otherwise."""

    async def version(cli, env):
        return 0, f"{RELEASE} (Claude Code)"

    monkeypatch.setattr(claude_code, "_version", version)
    # the program's path names itself and no file is read for it, unless a case says otherwise
    monkeypatch.setattr(_agent, "identity", lambda cli, error: (cli, ()))


_IDENTITY = _agent.identity  # the real read of the file the program's path names


def _fake_exec(calls: list[dict]):
    async def fake(
        cli, args, prompt, *, model, timeout, cwd=None, env=None, persist=False, system=""
    ):
        n = len(calls)
        calls.append({"args": args, "prompt": prompt, "persist": persist, "system": system})
        # the CLI's own shape on a resumed session: usage is per call, cost and api time accumulate
        usage = {"input_tokens": 500 + 50 * n, "output_tokens": (4, 3, 3, 5)[n]}
        return "ok", {
            "usage": usage,
            "total_cost_usd": 0.001 * (n + 1),
            "duration_api_ms": 1000 * (n + 1),
        }

    return fake


def _after(args: list[str], flag: str) -> str:
    return args[args.index(flag) + 1]


def _last(args: list[str], flag: str) -> str:
    """The value of a flag's last occurrence: the one the program keeps."""
    return args[len(args) - 1 - args[::-1].index(flag) + 1]


SYSTEM = Message("system", "the profile")
IN0 = Message("user", "[in0] go", name="in0")
SYS1 = Message("system", "<system turn=1/4>", name="sys1")
M2 = Message("assistant", '<lact f1>read_file(path="a")</lact>', name="m2")
R3 = Message("user", "[r3 f1 read_file] the whole file", name="r3", spec="read_file")
SYS4 = Message("system", "<system turn=2/4>", name="sys4")
M5 = Message("assistant", '<lact h1>context.hide(refs=["r3"])</lact>', name="m5")
R6 = Message("user", "[r6 h1 context.hide] hidden: r3", name="r6", spec="context.hide")
SYS7 = Message("system", "<system turn=3/4>", name="sys7")


def _session(monkeypatch) -> tuple[ClaudeCodeSession, list[dict]]:
    calls: list[dict] = []
    monkeypatch.setattr(claude_code, "_exec", _fake_exec(calls))
    return ClaudeCodeSession(cli="/bin/claude"), calls


# a session that acts, its program faked: the actor holds run `r` live at turn 1, and the turn's tool
# server is a stand-in recording what the backend asked of it
ACTOR = SimpleNamespace(name="worker", runs={"r": SimpleNamespace(turn=1)})


@pytest.fixture
def servers(monkeypatch):
    made: list = []

    class Server:
        def __init__(self, actor, run, turn, *, name="lionagi"):
            self.run, self.turn, self.name = run, turn, name
            self.config = f"turn-{len(made)}.json"
            self.refused: list[str] = []
            self.state = "made"
            made.append(self)

        async def start(self):
            self.state = "open"
            return self

        async def close(self):
            self.state = "closed"

    monkeypatch.setattr(claude_code, "ToolServer", Server)
    return made


def _acting(**kw) -> ClaudeCodeSession:
    return ClaudeCodeSession(cli="/bin/claude", actor=ACTOR, **kw)


def _on(view: list[Message], run: str = "r") -> list[Message]:
    return [replace(m, run=run) for m in view]


def test_turn_one_opens_the_session_and_later_turns_resume_it_with_only_the_new_entries(
    monkeypatch,
):
    s, calls = _session(monkeypatch)
    asyncio.run(s([SYSTEM, IN0, SYS1]))
    asyncio.run(s([SYSTEM, IN0, M2, R3, SYS4]))
    first, second = calls
    assert "--resume" not in first["args"] and first["system"] == "the profile"
    assert first["prompt"] == "[in0] go\n\n<system turn=1/4>"
    # each call forks the point it resumes, which stays on disk as it was: the session goes on in the fork
    assert _after(second["args"], "--resume") == _after(first["args"], "--session-id")
    assert "--fork-session" in second["args"] and second["system"] == ""
    assert (
        _after(second["args"], "--session-id")
        == s.session_id
        != _after(first["args"], "--session-id")
    )
    assert second["prompt"] == "[r3 f1 read_file] the whole file\n\n<system turn=2/4>"
    assert first["persist"] and second["persist"]
    assert s.restarts == 0


@pytest.mark.parametrize("text", ["/help is a line of text", "\n  /compact", "\ufeff/clear", "/"])
def test_a_prompt_that_would_begin_with_a_slash_goes_as_a_transcript(monkeypatch, text):
    """The program takes a prompt that begins with a slash for a command of its own, so none does, when
    a session starts and when it goes on; a slash further in changes nothing."""
    s, calls = _session(monkeypatch)
    told = Message("user", text, name="in0")
    asyncio.run(s([SYSTEM, told, SYS1]))
    asyncio.run(s([SYSTEM, told, M2, replace(told, name="r3"), SYS4]))
    first, second = calls
    assert "--resume" not in first["args"] and "--resume" in second["args"] and s.restarts == 0
    for call, notice in ((first, SYS1), (second, SYS4)):
        assert call["prompt"] == (
            f"<USER>\n{text}\n</USER>\n\n<SYSTEM>\n{notice.content}\n</SYSTEM>\n\n<ASSISTANT>"
        )
    assert _agent.plain([IN0, told]) == f"[in0] go\n\n{text}"
    assert _agent.plain([Message("user", "a/b")]) == "a/b"


def test_a_failed_context_directive_does_not_restart_the_session(monkeypatch, tmp_path):
    """A hide of a ref that does not exist fails and leaves the view as it was: its result renders
    with no spec, so the session goes on; the control is the same hide of a real ref, which does."""
    from lionagi.runtime.actor import _messages
    from lionagi.runtime.record import fold
    from tests.runtime.test_actor import scripted
    from tests.runtime.test_chat import reader

    (tmp_path / "a").write_text("the file")

    async def run(turns: list[str]):
        actor, profile = reader(tmp_path)
        return await actor.run(profile, RunRequest(inputs=("go",), max_turns=3), scripted(*turns))

    reading = '<lact f1>read(path="a")</lact>'
    failed = asyncio.run(run([reading, '<lact h1>context.hide(refs=["nope"])</lact>', "done"]))
    landed = asyncio.run(run([reading, '<lact h1>context.hide(refs=["f1"])</lact>', "done"]))

    def hide(r):  # the hide's result entry and the spec its message carries
        e = next(e for e in r.record if e.kind is Kind.RESULT and e.alias == "h1")
        return e, next(m.spec for m in _messages(r, fold(r.record)) if m.name == e.name)

    assert not hide(failed)[0].content.ok and hide(failed)[1] is None
    assert hide(landed)[0].content.ok and hide(landed)[1] == "context.hide"
    s, calls = _session(monkeypatch)
    asyncio.run(s([SYSTEM, IN0, SYS1]))
    asyncio.run(s([SYSTEM, IN0, M2, R3, SYS4]))
    refused = Message("user", "[r6 h1 context.hide] error: no such ref: nope", name="r6", spec=None)
    asyncio.run(s([SYSTEM, IN0, M2, R3, M5, refused, SYS7]))
    assert s.restarts == 0 and "--resume" in calls[2]["args"]


def test_a_context_directive_that_frees_more_than_it_rewrites_restarts_the_session(monkeypatch):
    s, calls = _session(monkeypatch)
    big = replace(R3, content="[r3 f1 read_file] the whole file " + "x" * 5000)
    asyncio.run(s([SYSTEM, IN0, SYS1]))
    asyncio.run(s([SYSTEM, IN0, M2, big, SYS4]))
    old_id = s.session_id
    # turn 3: the hide landed, so r3 is out of the folded view and r6 carries the directive; no point
    # the session passed is intact (the first holds r3), so it starts over from the whole view
    asyncio.run(s([SYSTEM, IN0, M2, M5, R6, SYS7]))
    third = calls[2]
    assert s.restarts == 1 and s.session_id != old_id
    assert "--session-id" in third["args"] and "--resume" not in third["args"]
    assert third["system"] == "the profile"
    assert "the whole file" not in third["prompt"]  # the hidden result is gone
    assert "<ASSISTANT>\n<lact f1>" in third["prompt"]  # the model's own turns ride as a transcript
    assert third["prompt"].endswith("<ASSISTANT>")
    assert set(s.sent) == {"in0", "m2", "m5", "r6", "sys7"}
    # turn 4 resumes the new session with only what is new
    m8 = Message("assistant", "ok", name="m8")
    sys9 = Message("system", "<system turn=4/4>", name="sys9")
    asyncio.run(s([SYSTEM, IN0, M2, M5, R6, SYS7, m8, sys9]))
    fourth = calls[3]
    assert _after(fourth["args"], "--resume") == _after(third["args"], "--session-id")
    assert fourth["prompt"] == "<system turn=4/4>" and s.restarts == 1


def test_a_view_that_shrank_by_less_than_a_restart_repays_keeps_the_session(monkeypatch):
    s, calls = _session(monkeypatch)
    asyncio.run(s([SYSTEM, IN0, SYS1]))
    asyncio.run(s([SYSTEM, IN0, M2, R3, SYS4]))
    # the budget folded r3 out; the model asked nothing, so the CLI's history stands
    asyncio.run(s([SYSTEM, IN0, M2, Message("assistant", "y", name="m5"), SYS7]))
    third = calls[2]
    assert s.restarts == 0 and "--resume" in third["args"]
    assert third["prompt"] == "<system turn=3/4>"


def test_a_resumed_call_records_its_own_usage_and_the_cost_it_added(monkeypatch):
    s, _ = _session(monkeypatch)
    first_reply = asyncio.run(s([SYSTEM, IN0, SYS1]))
    second_reply = asyncio.run(s([SYSTEM, IN0, M2, R3, SYS4]))
    first, second = s.calls
    assert first["usage"]["output_tokens"] == 4 and second["usage"]["output_tokens"] == 3
    assert first["total_cost_usd"] == pytest.approx(0.001)
    assert second["total_cost_usd"] == pytest.approx(0.001)
    assert second["duration_api_ms"] == 1000
    assert second["cumulative"] == {"total_cost_usd": pytest.approx(0.002), "duration_api_ms": 2000}
    # the reply hands the run each call's own share, which its cost budget sums
    assert first_reply.cost == pytest.approx(0.001) and second_reply.cost == pytest.approx(0.001)


@pytest.mark.parametrize("acting", [False, True], ids=["chat", "acting"])
def test_a_failed_call_starts_its_session_over_from_the_view_and_never_goes_on_in_its_thread(
    monkeypatch, servers, acting
):
    """A session whose last call failed starts over from the view (ADR-0157 D6): the call after the
    failure opens a session of its own with the whole view, told as a restart, and its share is its
    own total. Neither the failed call's thread nor the point it resumed is gone on from, whether the
    session forked (the chat shape) or went on in place (acting)."""
    answers = iter(
        [
            ("ok", {"usage": {"input_tokens": 500}, "total_cost_usd": 0.1, "duration_api_ms": 100}),
            ClaudeCodeError(
                "claude reported error_max_turns: cap",
                {"usage": {"output_tokens": 5}, "total_cost_usd": 0.6, "duration_api_ms": 600},
            ),
            ("ok", {"usage": {"input_tokens": 700}, "total_cost_usd": 0.2, "duration_api_ms": 200}),
        ]
    )
    argvs: list[list[str]] = []
    prompts: list[str] = []
    told: list[str] = []

    async def fake(
        cli, args, prompt, *, model, timeout, cwd=None, env=None, persist=False, system=""
    ):
        argvs.append(args)
        told.append(system)
        prompts.append(prompt)
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(claude_code, "_exec", fake)
    s = _acting() if acting else ClaudeCodeSession(cli="/bin/claude")
    view = _on if acting else list
    asyncio.run(s(view([SYSTEM, IN0, SYS1])))
    with pytest.raises(ClaudeCodeError, match="error_max_turns"):
        asyncio.run(s(view([SYSTEM, IN0, M2, R3, SYS4])))
    planned = s.plan(view([IN0, M2, R3]))
    assert planned.restart and planned.frees == 0
    asyncio.run(s(view([SYSTEM, IN0, M2, R3, SYS4])))
    started, failed, after = argvs
    assert _after(failed, "--resume") == _after(started, "--session-id")
    assert ("--fork-session" in failed) is not acting  # an acting session went on in place
    assert "--resume" not in after and told == ["the profile", "", "the profile"]
    touched = {_after(a, "--session-id") for a in (started, failed) if "--session-id" in a}
    assert _after(after, "--session-id") not in touched
    assert prompts[2].startswith("<USER>\n[in0] go") and prompts[2].endswith(
        "<ASSISTANT>"
    )  # the whole view
    assert s.restarts == 1
    shares = [(c["total_cost_usd"], c["duration_api_ms"]) for c in s.calls]
    assert shares == [
        (pytest.approx(0.1), 100),
        (pytest.approx(0.5), 500),
        (pytest.approx(0.2), 200),
    ]
    assert "error_max_turns" in s.calls[1]["error"] and "error" not in s.calls[2]


def test_a_running_total_below_the_last_leaves_the_calls_share_unknown_and_never_negative(
    monkeypatch,
):
    """A failed call's envelope can print a running total below the one before it (the CLI's total is
    read from what it printed, and a failure is not measured to accumulate). That call's share is
    unknown, not the negative difference, so a spend row never counts it down; the call after it
    starts a session of its own, whose share is its whole total."""
    totals = iter([(0.4, 400), (0.1, 100), (0.45, 460)])

    async def fake(
        cli, args, prompt, *, model, timeout, cwd=None, env=None, persist=False, system=""
    ):
        cost, ms = next(totals)
        envelope = {
            "usage": {"input_tokens": 10, "output_tokens": 1},
            "total_cost_usd": cost,
            "duration_api_ms": ms,
        }
        if cost == 0.1:
            raise ClaudeCodeError("claude reported error_max_turns: cap", envelope)
        return "ok", envelope

    monkeypatch.setattr(claude_code, "_exec", fake)
    s = ClaudeCodeSession(cli="/bin/claude")
    asyncio.run(s([SYSTEM, IN0, SYS1]))
    with pytest.raises(ClaudeCodeError, match="error_max_turns"):
        asyncio.run(s([SYSTEM, IN0, M2, R3, SYS4]))
    asyncio.run(s([SYSTEM, IN0, M2, R3, SYS4]))
    shares = [(c["total_cost_usd"], c["duration_api_ms"]) for c in s.calls]
    assert shares == [(pytest.approx(0.4), 400), (None, None), (pytest.approx(0.45), 460)]
    assert [c["cumulative"]["total_cost_usd"] for c in s.calls] == [0.4, 0.1, 0.45]
    assert "error_max_turns" in s.calls[1]["error"] and "error" not in s.calls[2]


def test_another_run_on_the_same_backend_gets_its_own_session(monkeypatch):
    s, calls = _session(monkeypatch)
    asyncio.run(s([SYSTEM, IN0, SYS1]))
    other = Message("system", "another profile")
    asyncio.run(s([other, Message("user", "[in0] a different question", name="in0"), SYS1]))
    first, second = calls
    assert "--session-id" in second["args"] and "--resume" not in second["args"]
    assert _after(second["args"], "--session-id") != _after(first["args"], "--session-id")
    assert second["system"] == "another profile"
    assert second["prompt"] == "[in0] a different question\n\n<system turn=1/4>"
    assert s.restarts == 0  # another record, not a changed view
    asyncio.run(s([other, Message("user", "[in0] a third question", name="in0"), SYS1]))
    assert "--session-id" in calls[2]["args"] and calls[2]["prompt"].startswith(
        "[in0] a third question"
    )


def test_an_inputless_run_after_another_on_one_backend_is_planned_as_its_own_session(
    monkeypatch, store
):
    """A run with no inputs has an empty view before its first call, so no message names it; the actor
    names the run to `plan` itself. The earlier run's session and its count are never the ones
    planned: the second run starts its own session within its own, smaller budget."""
    calls: list[tuple[list[str], str]] = []

    async def fake(
        cli, args, prompt, *, model, timeout, cwd=None, env=None, persist=False, system=""
    ):
        calls.append((args, prompt))
        return "ok", {
            "usage": {"input_tokens": 4000 + (len(system) + len(prompt)) // 4},
            "total_cost_usd": 0.01,
        }

    monkeypatch.setattr(claude_code, "_exec", fake)
    actor, s = Actor("worker", store=store), ClaudeCodeSession(cli="/bin/claude")
    large = Profile("large", system="x" * 80_000)
    first = asyncio.run(actor.run(large, RunRequest(max_turns=1, context_budget=100_000), s))
    second = asyncio.run(
        actor.run(Profile("small"), RunRequest(max_turns=1, context_budget=10_000), s)
    )
    assert first.id != second.id and s._run == second.id and len(calls) == 2
    (one, _), (two, prompt) = calls
    assert "--resume" not in two and _after(two, "--session-id") != _after(one, "--session-id")
    assert (
        "context: ~0 / 10000 tokens" in prompt
    )  # its own view's figure, not the other run's count
    assert s.calls[0]["usage"]["input_tokens"] > 10_000 > s.calls[1]["usage"]["input_tokens"]


@pytest.mark.parametrize(("kind", "cost"), [(ClaudeCode, 0.4), (ClaudeCodeSession, 0.3)])
def test_a_run_ends_once_its_calls_have_cost_its_budget(monkeypatch, kind, cost):
    totals = iter(
        [0.1, 0.3, 0.6]
    )  # a session tells its whole cost so far, a call by itself its own

    async def fake(
        cli, args, prompt, *, model, timeout, cwd=None, env=None, persist=False, system=""
    ):
        return "still thinking", {"usage": {"input_tokens": 10}, "total_cost_usd": next(totals)}

    monkeypatch.setattr(claude_code, "_exec", fake)
    request = RunRequest(inputs=("go",), max_turns=5, cost_budget=0.25)
    run = asyncio.run(Actor("a").run(Profile("p"), request, kind(cli="/bin/claude")))
    assert run.outcome == Exhausted(2, "cost") and run.cost == pytest.approx(cost)


def test_two_runs_with_the_same_first_input_get_their_own_sessions(monkeypatch):
    """The actor names the run on every message; the session follows the run, not the content."""
    s, calls = _session(monkeypatch)
    in1a = Message("user", "[in1] FIRST_DETAILS", name="in1")
    in1b = Message("user", "[in1] SECOND_DETAILS", name="in1")
    sys2 = Message("system", "<system turn=1/4>", name="sys2")
    asyncio.run(s(_on([SYSTEM, IN0, in1a, sys2], "run-a")))
    asyncio.run(s(_on([SYSTEM, IN0, in1b, sys2], "run-b")))
    m3 = Message("assistant", '<lact f1>read_file(path="a")</lact>', name="m3")
    r4 = Message("user", "[r4 f1 read_file] the file", name="r4", spec="read_file")
    sys5 = Message("system", "<system turn=2/4>", name="sys5")
    asyncio.run(s(_on([SYSTEM, IN0, in1a, sys2, m3, r4, sys5], "run-a")))
    first, second, third = calls
    assert _after(first["args"], "--session-id") != _after(second["args"], "--session-id")
    assert "SECOND_DETAILS" in second["prompt"] and "FIRST_DETAILS" not in second["prompt"]
    assert _after(third["args"], "--resume") == _after(first["args"], "--session-id")
    assert "r4" in third["prompt"] and "FIRST_DETAILS" not in third["prompt"]
    assert s.restarts == 0


def test_cancelling_a_call_stops_the_child(tmp_path, monkeypatch):
    cli = tmp_path / "claude"
    cli.write_text("#!/bin/sh\nsleep 30\n")
    cli.chmod(0o755)
    procs = []
    real = _child.start

    async def capturing(*args, **kwargs):
        proc = await real(*args, **kwargs)
        procs.append(proc)
        return proc

    monkeypatch.setattr(_child, "start", capturing)

    async def main():
        task = asyncio.create_task(claude_code._exec(str(cli), [], "hi", model=None, timeout=30))
        while not procs:
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return procs[0].returncode

    assert asyncio.run(main()) is not None  # reaped: the child did not outlive the cancelled task


@pytest.mark.parametrize("shape", ["chat", "session"])
def test_a_cancelled_call_lands_its_envelope_and_its_session_starts_over(monkeypatch, shape):
    """A call cancelled while the program is out lands an envelope whose cost is unknown before the
    cancellation goes on, and a session it served starts over from the view at its next call."""
    entered = asyncio.Event()

    async def hangs(
        cli, args, prompt, *, model, timeout, cwd=None, env=None, persist=False, system=""
    ):
        entered.set()
        await asyncio.Event().wait()

    backend = (
        ClaudeCode(cli="/bin/claude") if shape == "chat" else ClaudeCodeSession(cli="/bin/claude")
    )

    async def main():
        monkeypatch.setattr(claude_code, "_exec", _fake_exec([]))
        if shape == "session":
            await backend([SYSTEM, IN0, SYS1])
        monkeypatch.setattr(claude_code, "_exec", hangs)
        task = asyncio.create_task(backend([SYSTEM, IN0, M2, R3, SYS4]))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(main())
    assert backend.calls[-1] == {"total_cost_usd": None, "error": claude_code._CANCELLED}
    if shape == "session":
        assert backend.plan([IN0, M2, R3]).restart and backend._points == []


REFUSAL = (  # the CLI's result envelope on stdout, exit 1
    '{"type":"result","subtype":"success","is_error":false,"stop_reason":"refusal","result":"",'
    '"total_cost_usd":0.0213,"usage":{"input_tokens":4000,"output_tokens":12}}'
)
MAX_TURNS = (  # exit 0, the envelope saying the run failed
    '{"type":"result","subtype":"error_max_turns","is_error":true,"result":"stopped at the turn cap",'
    '"total_cost_usd":0.5,"usage":{"input_tokens":9000,"output_tokens":700}}'
)


def _cli(tmp_path, name: str, stdout: str, rc: int, stderr: str = "") -> str:
    out, err = tmp_path / f"{name}.out", tmp_path / f"{name}.err"
    out.write_text(stdout)
    err.write_text(stderr)
    cli = tmp_path / name
    cli.write_text(f"#!/bin/sh\ncat > /dev/null\ncat {out}\ncat {err} >&2\nexit {rc}\n")
    cli.chmod(0o755)
    return str(cli)


def test_failed_envelope_is_preserved(tmp_path):
    refused = claude_code.ClaudeCode(cli=_cli(tmp_path, "refused", REFUSAL, 1))
    with pytest.raises(ClaudeCodeError, match="refusal"):
        asyncio.run(refused([Message("user", "go")]))
    assert len(refused.calls) == 1
    envelope = refused.calls[0]
    assert envelope["total_cost_usd"] == 0.0213 and envelope["usage"]["output_tokens"] == 12
    assert "refusal" in envelope["error"] and "result" not in envelope
    capped = claude_code.ClaudeCode(cli=_cli(tmp_path, "capped", MAX_TURNS, 0))
    with pytest.raises(ClaudeCodeError, match="error_max_turns"):
        asyncio.run(capped([Message("user", "go")]))
    assert (
        capped.calls[0]["total_cost_usd"] == 0.5 and "error_max_turns" in capped.calls[0]["error"]
    )
    # the detail is whole: the reason sits at the end of a long stderr, and nothing says what it cost
    crashed = claude_code.ClaudeCode(
        cli=_cli(tmp_path, "crashed", "", 2, "x" * 2000 + " TAIL-REASON")
    )
    with pytest.raises(ClaudeCodeError, match="TAIL-REASON"):
        asyncio.run(crashed([Message("user", "go")]))
    assert crashed.calls[0]["total_cost_usd"] is None and "TAIL-REASON" in crashed.calls[0]["error"]


def test_a_failed_calls_error_says_what_the_result_says(tmp_path):
    """A program that fails with its reason in the result and nothing on stderr: the reason is in the
    error raised and on `calls`; a result that is empty or no text is said to be none."""
    printed = {"type": "result", "stop_reason": "stop_sequence", "total_cost_usd": 0}
    for name, result, why in (
        ("limited", "LIMIT-REASON\n", "claude exited 1: stop_reason stop_sequence, LIMIT-REASON"),
        ("blank", " ", "claude exited 1: stop_reason stop_sequence, no text"),
        ("numbered", 5, "claude exited 1: stop_reason stop_sequence, no text"),
    ):
        cli = _cli(tmp_path, name, json.dumps({**printed, "result": result}), 1)
        for backend, view in (
            (ClaudeCode(cli=cli), [IN0]),
            (ClaudeCodeSession(cli=cli), [SYSTEM, IN0, SYS1]),
        ):
            with pytest.raises(ClaudeCodeError) as raised:
                asyncio.run(backend(view))
            assert str(raised.value) == why
            assert backend.calls[0]["error"] == why and "result" not in backend.calls[0]


@pytest.mark.parametrize("rc", [0, 1])
def test_an_answer_the_model_declined_is_an_error_that_says_so(tmp_path, rc):
    printed = {"type": "result", "stop_reason": "refusal", "result": "The first ha"}
    cli = _cli(tmp_path, "declined", json.dumps({**printed, "total_cost_usd": 0.5}), rc)
    for backend, view in (
        (ClaudeCode(cli=cli), [IN0]),
        (ClaudeCodeSession(cli=cli), [SYSTEM, IN0, SYS1]),
    ):
        with pytest.raises(ClaudeCodeError, match="The first ha") as raised:
            asyncio.run(backend(view))
        assert raised.value.declined is True
        assert backend.calls[-1]["total_cost_usd"] == 0.5
    assert ClaudeCodeError("lost", {"stop_reason": "end_turn"}).declined is False
    assert ClaudeCodeError("lost").declined is False


def test_a_failed_calls_error_on_calls_keeps_its_head_and_tail_within_the_cap(tmp_path):
    """A CLI that prints a megabyte and no result: the error raised carries all of it, and in every
    shape the copy on `calls` keeps its head and its tail around a mark counting the characters left
    out; what the call cost is kept as printed, the unknown as unknown."""
    flood = "HEAD-CAUSE " + "é" * 1_000_000 + " TAIL-REASON"
    printed = _cli(
        tmp_path, "printed", flood, 1
    )  # no JSON and nothing on stderr: the detail is stdout
    loud = _cli(tmp_path, "loud", REFUSAL, 1, flood)  # a priced result, the detail on stderr
    for cli, cost in ((printed, None), (loud, 0.0213)):
        for backend, call in (
            (claude_code.ClaudeCode(cli=cli), [Message("user", "go")]),
            (ClaudeCodeSession(cli=cli), [SYSTEM, IN0]),
        ):
            with pytest.raises(ClaudeCodeError) as e:
                asyncio.run(backend(call))
            whole, kept = str(e.value), backend.calls[-1]["error"]
            assert whole.startswith("claude exited 1: HEAD-CAUSE") and len(whole) > 1_000_000
            m = re.search(r"\n\[(\d+) characters omitted\]\n", kept)
            assert m is not None, kept[:200]
            head, tail = kept[: m.start()], kept[m.end() :]
            assert (
                whole.startswith(head) and whole.endswith(tail) and tail.endswith("é TAIL-REASON")
            )
            assert len(head) + int(m[1]) + len(tail) == len(
                whole
            )  # counted in characters, not bytes
            assert len(kept) <= _agent.DIAGNOSTIC_CHARS
            assert (
                backend.calls[-1]["total_cost_usd"] == cost
                and "cost_complete" not in backend.calls[-1]
            )
    prefix = len("claude exited 1: ")
    for size in (
        _agent.DIAGNOSTIC_CHARS,
        _agent.DIAGNOSTIC_CHARS + 1,
    ):  # at the cap, one past
        backend = claude_code.ClaudeCode(cli=_cli(tmp_path, f"at{size}", "y" * (size - prefix), 1))
        with pytest.raises(ClaudeCodeError) as e:
            asyncio.run(backend([Message("user", "go")]))
        kept = backend.calls[-1]["error"]
        assert len(str(e.value)) == size and len(kept) <= _agent.DIAGNOSTIC_CHARS
        assert (kept == str(e.value)) is (size == _agent.DIAGNOSTIC_CHARS)


def test_each_failed_session_call_lands_its_envelope_and_the_next_call_bills_only_its_own_share(
    monkeypatch,
):
    """Every failure lands on `calls` before it goes on, and the call after it starts a session of
    its own from the whole view, so its share is its own total and no failed call is billed twice."""
    printed = {"subtype": "error_max_turns", "usage": {"input_tokens": 9000, "output_tokens": 700}}
    answers = iter(
        [
            ("ok", {"usage": {"input_tokens": 500}, "total_cost_usd": 0.1}),
            ClaudeCodeError(
                "claude reported error_max_turns: cap", {**printed, "total_cost_usd": 0.6}
            ),
            ClaudeCodeError("claude did not answer within 300s"),
            ("ok", {"usage": {"input_tokens": 700}, "total_cost_usd": 0.2}),
            ClaudeCodeError("claude exited 1: cut off", {"usage": {"output_tokens": 5}}),
            ("ok", {"usage": {"input_tokens": 800}, "total_cost_usd": 0.35}),
        ]
    )
    prompts: list[str] = []
    resumed: list[str] = []

    async def fake(
        cli, args, prompt, *, model, timeout, cwd=None, env=None, persist=False, system=""
    ):
        prompts.append(prompt)
        resumed.append(_after(args, "--resume") if "--resume" in args else "")
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(claude_code, "_exec", fake)
    s = ClaudeCodeSession(cli="/bin/claude")
    asyncio.run(s([SYSTEM, IN0, SYS1]))
    for error in ("error_max_turns", "did not answer"):
        with pytest.raises(ClaudeCodeError, match=error):
            asyncio.run(s([SYSTEM, IN0, M2, R3, SYS4]))
    asyncio.run(s([SYSTEM, IN0, M2, R3, SYS4]))
    with pytest.raises(ClaudeCodeError, match="cut off"):
        asyncio.run(s([SYSTEM, IN0, M2, R3, SYS4]))
    asyncio.run(s([SYSTEM, IN0, M2, R3, SYS4]))
    ok, capped, timed_out, after, cut_off, last = s.calls
    assert (
        capped["error"] == "claude reported error_max_turns: cap"
        and capped["usage"]["output_tokens"] == 700
    )
    assert capped["total_cost_usd"] == pytest.approx(0.5)  # what this call added to the session
    assert timed_out == {"total_cost_usd": None, "error": "claude did not answer within 300s"}
    assert after["total_cost_usd"] == pytest.approx(0.2)  # a session of its own: its whole total
    # after each failure the next call sends the whole view on a session of its own
    assert resumed[0] == resumed[2] == resumed[3] == resumed[5] == "" and resumed[1] and resumed[4]
    assert prompts[2] == prompts[3] == prompts[5] != prompts[1] and prompts[2].endswith(
        "<ASSISTANT>"
    )
    # a printed envelope with no running total leaves its own share unknown
    assert cut_off["total_cost_usd"] is None and cut_off["usage"]["output_tokens"] == 5
    assert (
        last["total_cost_usd"] == pytest.approx(0.35)
        and last["cumulative"]["total_cost_usd"] == 0.35
    )


# a CLI that answers a session's first call and fails its second, exiting 1 with the envelope it printed:
# the session's running totals, as a failed turn prints them
FAILS_SECOND = """import json, sys
from pathlib import Path

here = Path(sys.argv[0]).parent
sys.stdin.read()
n = len(list(here.glob('argv-*.json'))) + 1
(here / f'argv-{n}.json').write_text(json.dumps(sys.argv[1:]))
totals = {1: (0.1, 100, 500, 4), 2: (0.25, 250, 700, 9)}[n]
print(json.dumps({
    'type': 'result', 'subtype': 'success' if n == 1 else 'error_during_execution', 'is_error': n != 1,
    'result': 'ok' if n == 1 else '', 'total_cost_usd': totals[0], 'duration_api_ms': totals[1],
    'usage': {'input_tokens': totals[2], 'output_tokens': totals[3]},
}))
sys.exit(0 if n == 1 else 1)
"""


def test_a_session_call_the_cli_fails_lands_its_envelope_with_its_own_share(tmp_path, monkeypatch):
    """No faked exec: the CLI on PATH answers the session's first call and fails its second. The failed
    call lands on `calls` before the error goes on, its running totals read as its share over the point
    it resumed."""
    cli = tmp_path / "claude"
    cli.write_text(f"#!{sys.executable}\n{FAILS_SECOND}")
    cli.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    s = ClaudeCodeSession()
    assert s.cli == str(cli)
    asyncio.run(s([SYSTEM, IN0, SYS1]))
    with pytest.raises(ClaudeCodeError, match="claude exited 1") as raised:
        asyncio.run(s([SYSTEM, IN0, M2, R3, SYS4]))
    _, failed = s.calls
    assert failed["error"] == str(raised.value) and "result" not in failed
    assert failed["usage"] == {"input_tokens": 700, "output_tokens": 9}
    assert (failed["total_cost_usd"], failed["duration_api_ms"]) == (pytest.approx(0.15), 150)
    assert failed["cumulative"] == {"total_cost_usd": 0.25, "duration_api_ms": 250}
    one, two = (json.loads((tmp_path / f"argv-{n}.json").read_text()) for n in (1, 2))
    assert _after(two, "--resume") == _after(
        one, "--session-id"
    )  # the point the share is read over


def test_both_chat_backends_hand_back_this_calls_prompt_count(monkeypatch):
    # fresh input, cache read and cache write together are the prompt this call sent, the CLI's own
    # context included; the actor anchors its context figure on it (lion1 ADR-0009/C2)
    async def fake(
        cli, args, prompt, *, model, timeout, cwd=None, env=None, persist=False, system=""
    ):
        usage = {
            "input_tokens": 100,
            "cache_read_input_tokens": 2000,
            "cache_creation_input_tokens": 50,
            "output_tokens": 4,
        }
        return "ok", {"usage": usage, "total_cost_usd": 0.001}

    monkeypatch.setattr(claude_code, "_exec", fake)
    for backend in (
        claude_code.ClaudeCode(cli="/bin/claude"),
        ClaudeCodeSession(cli="/bin/claude"),
    ):
        text = asyncio.run(backend([SYSTEM, IN0, SYS1]))
        assert text == "ok" and getattr(text, "prompt_tokens", None) == 2150, type(backend).__name__
        assert text.cost == pytest.approx(0.001)


def test_the_prompt_count_is_the_last_turns_when_the_cli_ran_several(monkeypatch):
    # 5 tool turns read 10750 in all; the last turn's own usage is the context the next stands in, and
    # without it the average over the turns
    envelopes = iter(
        [
            {
                "input_tokens": 500,
                "cache_read_input_tokens": 10000,
                "cache_creation_input_tokens": 250,
                "iterations": [
                    {
                        "type": "message",
                        "input_tokens": 8,
                        "cache_read_input_tokens": 3000,
                        "cache_creation_input_tokens": 92,
                    }
                ],
            },
            {
                "input_tokens": 500,
                "cache_read_input_tokens": 10000,
                "cache_creation_input_tokens": 250,
            },
        ]
    )

    async def fake(
        cli, args, prompt, *, model, timeout, cwd=None, env=None, persist=False, system=""
    ):
        return "ok", {"usage": next(envelopes), "num_turns": 5, "total_cost_usd": 0.01}

    monkeypatch.setattr(claude_code, "_exec", fake)
    s = ClaudeCodeSession(cli="/bin/claude")
    assert asyncio.run(s([SYSTEM, IN0, SYS1])).prompt_tokens == 3100
    assert asyncio.run(s([SYSTEM, IN0, M2, R3, SYS4])).prompt_tokens == 2150


def test_the_runtimes_fold_restarts_the_session_from_the_folded_view(monkeypatch):
    calls: list[dict] = []

    async def fake(
        cli, args, prompt, *, model, timeout, cwd=None, env=None, persist=False, system=""
    ):
        calls.append({"args": args, "prompt": prompt})
        return "ok", {"usage": {"input_tokens": 1, "output_tokens": 1}, "total_cost_usd": 0.0}

    monkeypatch.setattr(claude_code, "_exec", fake)
    s = ClaudeCodeSession(cli="/bin/claude")
    asyncio.run(s([SYSTEM, IN0, SYS1]))
    asyncio.run(s([SYSTEM, IN0, M2, R3, SYS4]))
    fold = Message(
        "system",
        "<system turn=3/4>\nfolded: the view was ~90000 of 60000 tokens",
        name="sys6",
        spec="fold",
    )
    asyncio.run(s([SYSTEM, IN0, M2, SYS4, fold]))  # R3 folded out of the view
    assert s.restarts == 1 and "--resume" in calls[1]["args"] and "--session-id" in calls[2]["args"]
    assert "the whole file" not in calls[2]["prompt"] and "folded" in calls[2]["prompt"]


def _quiet(calls: list[list[str]], told: list[str] | None = None):
    async def fake(
        cli, args, prompt, *, model, timeout, cwd=None, env=None, persist=False, system=""
    ):
        calls.append(args)
        if told is not None:
            told.append(system)
        return "ok", {"usage": {"input_tokens": 1, "output_tokens": 1}, "total_cost_usd": 0.0}

    return fake


def test_the_fold_starts_an_acting_session_over_from_the_whole_view_even_with_nothing_older_to_fold(
    monkeypatch, servers
):
    """The budget fold on a session that acts: the CLI's tool turns are what the figure measured over
    the budget, and every point it could go on from holds them, so it starts over."""
    calls: list[list[str]] = []
    told: list[str] = []
    monkeypatch.setattr(claude_code, "_exec", _quiet(calls, told))
    s = _acting()
    asyncio.run(s(_on([SYSTEM, IN0, SYS1])))
    fold = Message(
        "system", "<system turn=2/4>\nfolded: nothing older to fold", name="sys3", spec="fold"
    )
    asyncio.run(s(_on([SYSTEM, IN0, SYS1, Message("assistant", "ok", name="m2"), fold])))
    assert "--resume" not in calls[1] and told == ["the profile", "the profile"]
    assert s.restarts == 1


def test_an_acting_session_starts_over_whole_on_a_hide_too_small_to_pay_by_what_was_sent(
    monkeypatch, servers
):
    """A session that acts: its CLI holds tool turns this backend does not estimate, so a hide that
    frees too little of what was sent to pay on a session that does not act still starts it over
    whole."""
    fake, _ = _forking(READ, HIDE, "noted")
    monkeypatch.setattr(claude_code, "_exec", fake)
    one, two, three = _views(_chat(400))
    plain = ClaudeCodeSession(cli="/bin/claude")
    asyncio.run(plain(one))
    asyncio.run(plain(two))
    held = plain.plan(three[1:-1])
    assert (
        not held.restart and held.frees > 0
    )  # the control: a session that does not act waits, told
    calls: list[list[str]] = []
    monkeypatch.setattr(claude_code, "_exec", _quiet(calls))
    s = _acting()
    asyncio.run(s(_on(one)))
    asyncio.run(s(_on(two)))
    planned = s.plan(_on(three[1:-1]))
    assert "--resume" in calls[1] and planned.restart
    assert (
        planned.frees == 0
    )  # what it drops is more than the view shows, and this backend does not estimate it
    asyncio.run(s(_on(three)))
    assert "--resume" not in calls[2] and s.restarts == 1


def test_an_acting_session_starts_over_on_a_directive_result_that_ends_the_call(
    monkeypatch, servers
):
    """A caller whose messages end with a context directive's result, no notice after it: that entry is
    the call's own tail, and the acting session starts over on it all the same, as its plan said."""
    calls: list[list[str]] = []
    monkeypatch.setattr(claude_code, "_exec", _quiet(calls))
    s = _acting()
    asyncio.run(s(_on([SYSTEM, IN0, SYS1])))
    hidden = Message("user", "[_r3 h context.hide] hidden: _in0", name="_r3", spec="context.hide")
    view = _on([SYSTEM, IN0, SYS1, Message("assistant", "ok", name="m2"), hidden])
    assert s.plan(view[1:]).restart
    asyncio.run(s(view))
    assert "--resume" not in calls[1] and s.restarts == 1


def test_an_acting_session_is_handed_the_turns_server_and_only_its_tools(monkeypatch, servers):
    """A session that acts: each call opens a server for its run and turn, hands the program that
    server's configuration and allows the server's tools and no others, and closes it when the
    program has answered. The session goes on in place; the default stays the chat shape, with no
    server and no tool allowed."""
    calls: list[dict] = []

    async def fake(
        cli, args, prompt, *, model, timeout, cwd=None, env=None, persist=False, system=""
    ):
        calls.append({"args": args, "cwd": cwd, "env": env, "states": [s.state for s in servers]})
        return "ok", {
            "usage": {"input_tokens": 1, "output_tokens": 1},
            "total_cost_usd": 0.0,
            "duration_api_ms": 1,
        }

    monkeypatch.setattr(claude_code, "_exec", fake)
    s = _acting(max_turns=30, cwd="agent", env={"HOME": "agent"})
    asyncio.run(s(_on([SYSTEM, IN0, SYS1])))
    asyncio.run(s(_on([SYSTEM, IN0, M2, R3, SYS4])))
    for n, call in enumerate(calls):
        a = call["args"]
        assert _after(a, "--allowedTools") == "mcp__lionagi" and _after(a, "--max-turns") == "30"
        assert _after(a, "--mcp-config") == servers[n].config and call["cwd"] == "agent"
        assert call["env"] == {"HOME": "agent"}
        assert (
            call["states"][n] == "open" and servers[n].state == "closed"
        )  # open for the call alone
        assert (servers[n].run, servers[n].turn, servers[n].name) == ("r", 1, "lionagi")
        assert "--add-dir" not in a  # nothing for the program's own tools, which are off
    # an acting session goes on in place: its tool turns are what a restart is there to drop, so no
    # earlier point is kept to go back to
    assert _after(calls[1]["args"], "--resume") == _after(calls[0]["args"], "--session-id")
    assert "--fork-session" not in calls[1]["args"] and len(s._points) == 1
    plain = ClaudeCodeSession(cli="/bin/claude")
    asyncio.run(plain([SYSTEM, IN0, SYS1]))
    a = calls[2]["args"]
    assert _after(a, "--max-turns") == "1" and "--allowedTools" not in a and "--mcp-config" not in a
    assert calls[2]["cwd"] is None and calls[2]["env"] is None and len(servers) == 2
    free = _acting(max_turns=0, effort="medium", server="tools")  # 0: no turn cap
    asyncio.run(free(_on([SYSTEM, IN0, SYS1])))
    assert (
        "--max-turns" not in calls[3]["args"]
        and _after(calls[3]["args"], "--allowedTools") == "mcp__tools"
    )
    assert _after(calls[3]["args"], "--effort") == "medium" and "--effort" not in calls[2]["args"]


class Note(BaseModel):
    """Write a note down."""

    text: str


class Taken(BaseModel):
    """A tool whose name the server writes as another's."""

    __spec_name__ = "note_s"


class Dotted(BaseModel):
    """A tool whose spec name holds a dot."""

    __spec_name__ = "note.s"


def _world(specs: frozenset[str] = frozenset({"note"})) -> SimpleNamespace:
    """An actor with a note handler, two handlers whose tool names collide, and a live run at turn 1."""
    actor = Actor(f"acting-{uuid.uuid4().hex[:8]}")

    @actor.handler(Note, effect="pure")
    def note(req, ctx):
        return f"noted {req.text}"

    @actor.handler(Taken)
    def taken(req, ctx):
        return "taken"

    @actor.handler(Dotted)
    def dotted(req, ctx):
        return "dotted"

    run = Run(actor, actor.check(Profile("p", specs=specs)), RunRequest())
    run.turn = 1
    actor.runs[run.id] = run
    return SimpleNamespace(actor=actor, run=run)


def test_an_acting_session_refuses_a_call_it_cannot_offer_tools_for_before_anything_is_sent(
    monkeypatch,
):
    """Before anything goes out: a run the actor does not hold live, a view that names no run, and
    handlers the server cannot offer under distinct names each end the call, with no program started,
    nothing on `calls` and the session as it was."""
    calls: list[list[str]] = []
    monkeypatch.setattr(claude_code, "_exec", _quiet(calls))
    w = _world(frozenset({"note", "note_s", "note.s"}))
    s = ClaudeCodeSession(cli="/bin/claude", actor=w.actor)
    before = s.session_id
    for view, why in (
        (_on([SYSTEM, IN0, SYS1], "gone"), "no live run"),
        ([SYSTEM, IN0, SYS1], "no live run None"),
        (_on([SYSTEM, IN0, SYS1], w.run.id), "the turn's tools cannot be offered"),
    ):
        with pytest.raises(ClaudeCodeError, match=why):
            asyncio.run(s(view))
    assert calls == [] and s.calls == [] and s.session_id == before and s.restarts == 0


# a program that prints its release when asked, and otherwise writes down its arguments and its prompt
# and answers; numbered, so a case reads each call it made
RECORDS = """import json, os, sys
from pathlib import Path

here = Path(sys.argv[0]).parent
if sys.argv[1:] == ['--version']:
    (here / f'version-{len(list(here.glob("version-*")))}').write_text('')
    print((here / 'release').read_text())
    sys.exit(0)
prompt = sys.stdin.read()
n = len(list(here.glob('argv-*.json'))) + 1
system = None
if '--system-prompt-file' in sys.argv:
    path = sys.argv[sys.argv.index('--system-prompt-file') + 1]
    system = {'path': path, 'text': Path(path).read_text(), 'mode': os.stat(path).st_mode & 0o777}
(here / f'argv-{n}.json').write_text(json.dumps({'argv': sys.argv[1:], 'system': system, 'prompt': prompt}))
print(json.dumps({
    'type': 'result', 'subtype': 'success', 'is_error': False, 'result': 'ok', 'session_id': f's{n}',
    'total_cost_usd': 0.01, 'usage': {'input_tokens': 10, 'output_tokens': 1},
}))
"""


def _program(
    directory: Path, release: str = f"{RELEASE} (Claude Code)", script: str = RECORDS
) -> str:
    directory.mkdir(exist_ok=True)
    cli = directory / "claude"
    cli.write_text(f"#!{sys.executable}\n{script}")
    cli.chmod(0o755)
    (directory / "release").write_text(release)
    return str(cli)


# the flags every call ends in
FIXED = [
    *("--tools", ""),
    *("--setting-sources", ""),
    "--strict-mcp-config",
    "--disable-slash-commands",
]


def _argvs(directory: Path) -> list[dict]:
    found = sorted(directory.glob("argv-*.json"), key=lambda p: int(p.stem.split("-")[1]))
    return [json.loads(p.read_text()) for p in found]


def test_every_call_starts_the_program_with_its_tools_off_its_settings_unread_and_no_other_mcp(
    tmp_path, monkeypatch
):
    """What the program is started with, read by the program itself (ADR-0157 D6): its built-in tools
    off, no settings or CLAUDE.md read, and no MCP server but one the call names; the chat shape keeps
    no session, the session shape does."""
    monkeypatch.setattr(claude_code, "_version", _VERSION)
    cli = _program(tmp_path)
    asyncio.run(ClaudeCode(cli=cli)([SYSTEM, IN0]))
    asyncio.run(ClaudeCodeSession(cli=cli)([SYSTEM, IN0, SYS1]))
    chat, session = _argvs(tmp_path)
    for seen in (chat, session):
        a = seen["argv"]
        assert a[:3] == ["-p", "--output-format", "json"]
        assert _last(a, "--tools") == "" and _last(a, "--setting-sources") == ""
        assert a[-6:] == FIXED
        # the system prompt is in a file of this user's alone, gone with the call, and on no command line
        system = seen["system"]
        assert system["text"] == "the profile" and system["mode"] == 0o600
        assert not Path(system["path"]).exists() and "the profile" not in " ".join(a)
        assert "--mcp-config" not in a and "--allowedTools" not in a
        assert not any("permission" in arg or "dangerously" in arg for arg in a)
    assert (
        "--no-session-persistence" in chat["argv"]
        and "--no-session-persistence" not in session["argv"]
    )
    assert chat["prompt"] == "<USER>\n[in0] go\n</USER>\n\n<ASSISTANT>"
    assert _after(chat["argv"], "--max-turns") == "1"
    assert session["prompt"] == "[in0] go\n\n<system turn=1/4>"


@pytest.mark.parametrize("ends", ["fails", "hangs", "cancelled", "cannot-start"])
def test_the_file_of_the_system_prompt_is_gone_however_the_call_ends(tmp_path, monkeypatch, ends):
    files = tmp_path / "files"
    files.mkdir()
    monkeypatch.setattr(claude_code.tempfile, "tempdir", str(files))
    seen = tmp_path / "seen"
    script = f"""import sys, time
from pathlib import Path
path = sys.argv[sys.argv.index('--system-prompt-file') + 1]
Path({str(seen)!r}).write_text(Path(path).read_text())
if {ends!r} == 'fails':
    sys.exit('no')
time.sleep(30)
"""
    cli = _program(tmp_path / "p", script=script)
    if ends == "cannot-start":
        Path(cli).write_text("#!/no/such/interpreter")
    backend = ClaudeCode(cli=cli, timeout=2.0 if ends == "hangs" else 20.0)

    async def main():
        call = asyncio.create_task(backend([SYSTEM, IN0]))
        if ends == "cancelled":
            while not seen.exists() or not seen.read_text():
                await asyncio.sleep(0.01)
            assert len(list(files.iterdir())) == 1
            call.cancel()
        await call

    with pytest.raises(asyncio.CancelledError if ends == "cancelled" else ClaudeCodeError):
        asyncio.run(asyncio.wait_for(main(), 25))
    assert list(files.iterdir()) == [] and len(backend.calls) == 1
    assert ends == "cannot-start" or seen.read_text() == "the profile"


def test_a_system_prompt_longer_than_a_command_line_may_be_is_sent_whole(tmp_path):
    long = "a rule. " * 300_000
    asyncio.run(ClaudeCode(cli=_program(tmp_path))([Message("system", long), IN0]))
    assert _argvs(tmp_path)[0]["system"]["text"] == long


def test_a_system_prompt_that_cannot_be_written_ends_the_call_before_the_program_starts(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(claude_code.tempfile, "tempdir", str(tmp_path / "gone"))
    backend = ClaudeCode(cli=_program(tmp_path / "p"))
    with pytest.raises(ClaudeCodeError, match="the system prompt could not be written"):
        asyncio.run(backend([SYSTEM, IN0]))
    assert _argvs(tmp_path / "p") == [] and backend.calls[0]["total_cost_usd"] is None


@pytest.mark.parametrize(
    "release, script",
    [("no release here", RECORDS), ("", "import sys; sys.exit(3)")],
    ids=["prints-none", "fails"],
)
def test_a_program_that_prints_no_release_is_refused_before_any_prompt_goes_out(
    tmp_path, monkeypatch, release, script
):
    monkeypatch.setattr(claude_code, "_version", _VERSION)
    cli = _program(tmp_path, release, script)
    for backend, view in (
        (ClaudeCode(cli=cli), [IN0]),
        (ClaudeCodeSession(cli=cli), [SYSTEM, IN0, SYS1]),
    ):
        with pytest.raises(ClaudeCodeError, match="a CLI that printed no release"):
            asyncio.run(backend(view))
        assert backend.calls == []
    assert _argvs(tmp_path) == []


def test_a_release_measured_by_hand_is_read_once_and_asked_nothing_of_its_own(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(claude_code, "_version", _VERSION)
    s = ClaudeCodeSession(cli=_program(tmp_path))
    asyncio.run(s([SYSTEM, IN0, SYS1]))
    asyncio.run(s([SYSTEM, IN0, M2, R3, SYS4]))
    assert len(_argvs(tmp_path)) == len(s.calls) == 2
    assert len(list(tmp_path.glob("version-*"))) == 1


def test_a_release_read_that_hangs_is_stopped_and_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(claude_code, "_version", _VERSION)
    monkeypatch.setattr(claude_code, "_RELEASE_S", 0.5)
    cli = _program(tmp_path, script="import time; time.sleep(30)")
    t0 = time.monotonic()
    with pytest.raises(ClaudeCodeError, match=r"nothing within 0\.5s"):
        asyncio.run(ClaudeCode(cli=cli)([IN0]))
    assert time.monotonic() - t0 < 10


# a program that acts as Claude Code does with an MCP configuration: it starts the server the
# configuration names, lists its tools, calls one, and writes down what it saw
ACTS = """import json, os, subprocess, sys
from pathlib import Path

here = Path(sys.argv[0]).parent
if sys.argv[1:] == ['--version']:
    print((here / 'release').read_text())
    sys.exit(0)
argv = sys.argv[1:]
sys.stdin.read()
path = argv[argv.index('--mcp-config') + 1]
config = json.loads(Path(path).read_text())
((name, entry),) = config['mcpServers'].items()
bridge = subprocess.Popen(
    [entry['command'], *entry['args']], env={**os.environ, **entry['env']},
    stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
)


def ask(ident, method, params):
    bridge.stdin.write(json.dumps({'jsonrpc': '2.0', 'id': ident, 'method': method, 'params': params}) + chr(10))
    bridge.stdin.flush()
    return json.loads(bridge.stdout.readline())


ask(1, 'initialize', {'protocolVersion': '2025-06-18', 'capabilities': {}, 'clientInfo': {'name': 'p', 'version': '0'}})
tools = ask(2, 'tools/list', {})['result']['tools']
called = ask(3, 'tools/call', {'name': 'note', 'arguments': {'text': 'hello'}})['result']
bridge.stdin.close()
bridge.wait(10)
(here / 'acted.json').write_text(json.dumps({
    'argv': argv, 'mode': os.stat(path).st_mode & 0o777, 'server': name, 'entry': entry,
    'tools': [t['name'] for t in tools], 'called': called,
}))
print(json.dumps({
    'type': 'result', 'subtype': 'success', 'is_error': False, 'result': 'done', 'session_id': 's1',
    'total_cost_usd': 0.01, 'usage': {'input_tokens': 10, 'output_tokens': 1},
}))
"""


def test_an_acting_session_runs_the_runs_handlers_through_the_turns_server_and_they_land_on_the_record(
    tmp_path, monkeypatch
):
    """Through the actor's own loop: the program reaches the turn's server by the configuration it was
    handed, is offered the run's handlers and nothing else, and its call runs the handler once and
    lands on the run's record. The configuration is the user's alone while the call runs, the secret
    is never an argument, and the turn's directory is gone once the call has answered."""
    monkeypatch.setattr(claude_code, "_version", _VERSION)
    actor = Actor(f"acting-{uuid.uuid4().hex[:8]}")
    ran: list[str] = []

    @actor.handler(Note, effect="pure")
    def note(req, ctx):
        ran.append(req.text)
        return f"noted {req.text}"

    s = ClaudeCodeSession(cli=_program(tmp_path, script=ACTS), actor=actor, max_turns=0)
    run = asyncio.run(
        actor.run(
            Profile("p", specs=frozenset({"note"})), RunRequest(inputs=("go",), max_turns=1), s
        )
    )
    acted = json.loads((tmp_path / "acted.json").read_text())
    assert acted["tools"] == ["note"] and acted["server"] == "lionagi" and ran == ["hello"]
    assert acted["called"]["isError"] is False and "noted hello" in json.dumps(acted["called"])
    results = [e for e in run.record.entries if e.kind is Kind.RESULT]
    assert len(results) == 1 and results[0].content.ok and results[0].content.value == "noted hello"
    argv = acted["argv"]
    # the fixed flags come last, after every argument the session adds, so none is named again
    assert argv[-6:] == FIXED
    assert _last(argv, "--tools") == "" and _last(argv, "--setting-sources") == ""
    assert argv.count("--mcp-config") == 1
    assert _after(argv, "--allowedTools") == "mcp__lionagi" and acted["mode"] == 0o600
    assert acted["entry"]["env"]["LIONAGI_TOOLS_SECRET"] not in " ".join(argv)
    assert not Path(_after(argv, "--mcp-config")).parent.exists()
    assert s.calls[0]["total_cost_usd"] == pytest.approx(0.01) and "error" not in s.calls[0]


# a process that reaches the turn's server before the program does, with a wrong secret, and a program
# that then answers as if nothing happened
INTRUDES = """import json, socket, sys
from pathlib import Path

here = Path(sys.argv[0]).parent
if sys.argv[1:] == ['--version']:
    print((here / 'release').read_text())
    sys.exit(0)
argv = sys.argv[1:]
sys.stdin.read()
config = json.loads(Path(argv[argv.index('--mcp-config') + 1]).read_text())
(entry,) = config['mcpServers'].values()
env = entry['env']
s = socket.socket(socket.AF_UNIX)
s.connect(env['LIONAGI_TOOLS_SOCKET'])
hello = {'secret': 'not the secret', 'run': env['LIONAGI_TOOLS_RUN'], 'turn': int(env['LIONAGI_TOOLS_TURN'])}
s.sendall(json.dumps(hello).encode() + bytes([10]))
s.recv(4096)
s.close()
print(json.dumps({
    'type': 'result', 'subtype': 'success', 'is_error': False, 'result': 'answered without its tools',
    'session_id': 's1', 'total_cost_usd': 0.02, 'usage': {'input_tokens': 10, 'output_tokens': 1},
}))
"""


def test_a_connection_the_turns_server_refused_fails_the_turn_with_its_envelope(
    tmp_path, monkeypatch
):
    """A connection that reached the turn's server and was refused may have been there before the
    program: the turn fails as the backend's error, its envelope landed with what it cost, and the
    session starts over at its next call."""
    monkeypatch.setattr(claude_code, "_version", _VERSION)
    w = _world()
    s = ClaudeCodeSession(cli=_program(tmp_path, script=INTRUDES), actor=w.actor)
    with pytest.raises(
        ClaudeCodeError,
        match=r"refused 1 connection\(s\) \(the secret presented is not this turn's\)",
    ):
        asyncio.run(s(_on([SYSTEM, IN0, SYS1], w.run.id)))
    assert (
        s.calls[0]["total_cost_usd"] == pytest.approx(0.02) and "refused 1" in s.calls[0]["error"]
    )
    assert s._points == [] and s.plan(_on([IN0], w.run.id)).restart


def test_two_runs_whose_calls_overlap_keep_their_own_session_and_bill(monkeypatch):
    # the call switched the backend to its run, awaited the CLI, then wrote whatever run was current
    # by then: with run B's call begun in between, A's answer landed in B's session state, B's cost
    # delta subtracted A's, and A's next call opened a new session instead of resuming its own
    entered = {"A": asyncio.Event(), "B": asyncio.Event()}
    release = {"A": asyncio.Event(), "B": asyncio.Event()}
    seen: list[tuple[str, str, str]] = []
    runs: dict[str, str] = {}
    cost = {("A", 1): 0.4, ("B", 1): 0.1, ("A", 2): 0.6}  # the CLI's cost accumulates per session

    async def fake(
        cli, args, prompt, *, model, timeout, cwd=None, env=None, persist=False, system=""
    ):
        resumed = _after(args, "--resume") if "--resume" in args else None
        run = next((r for r in ("A", "B") if f"{r}-first" in prompt), None) or runs[resumed]
        runs[_after(args, "--session-id")] = run
        n = sum(1 for r, _, _ in seen if r == run) + 1
        seen.append(
            (
                run,
                "--resume" if resumed else "--session-id",
                resumed or _after(args, "--session-id"),
            )
        )
        if n == 1:
            entered[run].set()
            await release[run].wait()
        return "ok", {"usage": {"input_tokens": 10}, "total_cost_usd": cost[(run, n)]}

    monkeypatch.setattr(claude_code, "_exec", fake)
    s = ClaudeCodeSession(cli="/bin/claude")

    def view(run: str, *later: Message) -> list[Message]:
        return [
            Message("system", "profile", run=run),
            Message("user", f"{run}-first", name="in0", run=run),
            Message("system", "<system turn=1/4>", name="sys1", run=run),
            *later,
        ]

    async def main():
        a = asyncio.create_task(s(view("A")))
        await entered["A"].wait()
        b = asyncio.create_task(s(view("B")))
        await entered["B"].wait()
        release["A"].set()
        await a  # A comes back while B's call is out
        release["B"].set()
        await b
        await s(view("A", Message("system", "<system turn=2/4>", name="sys2", run="A")))

    asyncio.run(asyncio.wait_for(main(), 5))
    (a1, _, sid_a), (b1, _, sid_b), (a2, flag, sid) = seen
    assert (a1, b1, a2) == ("A", "B", "A") and sid_a != sid_b
    assert (flag, sid) == ("--resume", sid_a)  # A's second call resumes A's session
    assert [round(c["total_cost_usd"], 6) for c in s.calls] == [
        0.4,
        0.1,
        0.2,
    ]  # each call's own bill


def test_a_failure_of_one_run_while_another_is_current_starts_only_its_own_session_over(
    monkeypatch,
):
    """Run A's call fails while run B's call is out: A's parked session starts over, and B's session,
    current when A's failure came back, goes on."""
    entered, release = asyncio.Event(), asyncio.Event()
    argvs: dict[str, list[list[str]]] = {"A": [], "B": []}

    async def fake(
        cli, args, prompt, *, model, timeout, cwd=None, env=None, persist=False, system=""
    ):
        resumed = _after(args, "--resume") if "--resume" in args else None
        run = "A" if "A-" in prompt or resumed in _ids(argvs["A"]) else "B"
        argvs[run].append(args)
        if run == "A" and len(argvs["A"]) == 2:
            entered.set()
            await release.wait()
            raise ClaudeCodeError("claude exited 1: lost")
        return "ok", {"usage": {"input_tokens": 10}, "total_cost_usd": 0.1}

    def _ids(seen: list[list[str]]) -> set[str]:
        return {_after(a, "--session-id") for a in seen if "--session-id" in a}

    monkeypatch.setattr(claude_code, "_exec", fake)
    s = ClaudeCodeSession(cli="/bin/claude")

    def view(run: str, *later: Message) -> list[Message]:
        return _on([SYSTEM, Message("user", f"{run}-first", name="in0"), SYS1, *later], run)

    async def main():
        await s(view("A"))
        a = asyncio.create_task(s(view("A", M2, R3, SYS4)))
        await entered.wait()
        await s(view("B"))  # B is current when A's failure comes back
        release.set()
        with pytest.raises(ClaudeCodeError, match="lost"):
            await a
        await s(view("B", M2, R3, SYS4))
        assert s.plan(view("A", M2, R3)[1:]).restart
        await s(view("A", M2, R3, SYS4))

    asyncio.run(asyncio.wait_for(main(), 5))
    assert _after(argvs["B"][1], "--resume") == _after(argvs["B"][0], "--session-id")  # B went on
    assert "--resume" not in argvs["A"][2] and _after(argvs["A"][2], "--session-id") not in _ids(
        argvs["A"][:2]
    )


def test_what_the_cli_left_holding_its_pipes_is_stopped_as_the_cli_exits(tmp_path):
    # the child it left holds stdout: the call must neither wait for that child nor leave it running
    cli = tmp_path / "claude"
    cli.write_text(
        f"#!/bin/sh\ncat > /dev/null\nsleep 30 &\necho $! > {tmp_path / 'child'}\nexit 0\n"
    )
    cli.chmod(0o755)
    t0 = time.monotonic()
    with pytest.raises(ClaudeCodeError, match="unparseable"):
        asyncio.run(
            asyncio.wait_for(claude_code._exec(str(cli), [], "hi", model=None, timeout=20), 25)
        )
    assert time.monotonic() - t0 < 10
    child = int((tmp_path / "child").read_text())
    for _ in range(200):
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            break
        time.sleep(0.01)
    else:
        raise AssertionError(f"the CLI's child {child} outlived the call")


def _forking(*texts: str):
    """A CLI whose sessions fork: a call resumed from a point holds that point's prompts and replies,
    reports its own context (4000) plus a token per four characters held, and prints a running total
    that is its point's plus its own cent."""
    calls: list[dict] = []
    held: dict[str | None, int] = {None: 0}
    total: dict[str | None, float] = {None: 0.0}
    replies = iter(texts)

    async def fake(
        cli, args, prompt, *, model, timeout, cwd=None, env=None, persist=False, system=""
    ):
        base = _after(args, "--resume") if "--resume" in args else None
        sid = _after(args, "--session-id")
        text = next(replies)
        chars = held[base] + len(prompt)
        held[sid], total[sid] = chars + len(text), total[base] + 0.01
        calls.append({"args": args, "prompt": prompt, "count": 4000 + chars // 4, "system": system})
        usage = {"input_tokens": 4000 + chars // 4, "output_tokens": 1}
        return text, {"usage": usage, "total_cost_usd": total[sid], "session_id": sid}

    return fake, calls


READ = '<lact f>read(path="notes")</lact>'
HIDE = '<lact h>context.hide(refs=["_r3"])</lact>'
SHOW = Message("user", "[_r9 v context.show] shown: _r3", name="_r9", spec="context.show")
S10 = Message("system", "<system turn=4/9 seq=10>\n</system>", name="_s10")


def _chat(size: int) -> dict[str, Message]:
    """One conversation as the actor renders it: an input, a read of `size` characters, its hide."""
    m = {
        "in0": Message("user", "[_in0] read the notes, then put them away", name="_in0"),
        "s1": Message(
            "system", "<system turn=1/9 seq=1>\ncontext: ~20 / 100000 tokens\n</system>", name="_s1"
        ),
        "t2": Message("assistant", READ, name="_t2"),
        "r3": Message("user", "[_r3 f read] " + "n" * size, name="_r3", spec="read"),
        "s4": Message(
            "system", "<system turn=2/9 seq=4>\nsettled:\n  f (_r3, read)\n</system>", name="_s4"
        ),
        "t5": Message("assistant", HIDE, name="_t5"),
        "r6": Message("user", "[_r6 h context.hide] hidden: _r3", name="_r6", spec="context.hide"),
        "s7": Message("system", "<system turn=3/9 seq=7>\n</system>", name="_s7"),
    }
    m["ph"] = Message(
        "user",
        f"[hidden; *name or context.show reopens: _r3 f read ~{size // 4} tokens]",
        name="_r3",
        folded=True,
    )
    return m


def _views(m: dict[str, Message]) -> tuple[list[Message], list[Message], list[Message]]:
    one = [SYSTEM, m["in0"], m["s1"]]
    two = [SYSTEM, m["in0"], m["s1"], m["t2"], m["r3"], m["s4"]]
    three = [SYSTEM, m["in0"], m["s1"], m["t2"], m["ph"], m["s4"], m["t5"], m["r6"], m["s7"]]
    return one, two, three


def test_a_hide_that_frees_less_than_a_restart_rewrites_waits_and_the_session_goes_on(monkeypatch):
    """A hide of a few hundred characters: starting over would write more than the next ten turns
    save, so the session goes on with only what is new, and says what it still holds."""
    fake, calls = _forking(READ, HIDE, "noted")
    monkeypatch.setattr(claude_code, "_exec", fake)
    s = ClaudeCodeSession(cli="/bin/claude")
    m = _chat(400)
    one, two, three = _views(m)
    asyncio.run(s(one))
    asyncio.run(s(two))
    plan = s.plan(three[1:-1], forced=False)  # asked before the notification is written
    assert not plan.restart and 50 < plan.frees < 110  # ~400 characters the view no longer shows
    asyncio.run(s(three))
    third = calls[2]
    assert _after(third["args"], "--resume") == _after(calls[1]["args"], "--session-id")
    assert third["prompt"] == m["r6"].content + "\n\n" + m["s7"].content and s.restarts == 0
    # the figure told is what the call stood in, the hidden read still counted, never the view's size
    assert abs(plan.tokens - third["count"]) <= len(m["s7"].content) // 4 + 1
    later = [*three[1:], Message("assistant", "noted", name="_t8")]
    assert (
        s.plan(later).frees == plan.frees and not s.plan(later).restart
    )  # held until a restart pays


def test_a_hide_that_frees_more_than_it_rewrites_forks_from_the_point_before_it(monkeypatch):
    """A hide of 20k characters: the session goes on from the last point it passed before the hidden
    read, sending only what came after it as a transcript, and the figure is that point's count
    plus what it sends, never the view's bare estimate."""
    fake, calls = _forking(READ, HIDE, "noted", "back")
    monkeypatch.setattr(claude_code, "_exec", fake)
    s = ClaudeCodeSession(cli="/bin/claude")
    m = _chat(20000)
    one, two, three = _views(m)
    asyncio.run(s(one))
    asyncio.run(s(two))
    plan = s.plan(three[1:-1])
    assert plan.restart and 4900 < plan.frees < 5100
    asyncio.run(s(three))
    third = calls[2]
    assert _after(third["args"], "--resume") == _after(calls[0]["args"], "--session-id")
    assert "--fork-session" in third["args"] and third["system"] == ""
    assert (
        third["prompt"].startswith("<USER>\n[hidden;")
        and f"<ASSISTANT>\n{HIDE}\n</ASSISTANT>" in third["prompt"]
    )
    assert (
        "n" * 100 not in third["prompt"] and "[_in0]" not in third["prompt"]
    )  # the point holds it
    assert third["prompt"].endswith("<ASSISTANT>") and s.restarts == 1
    assert abs(plan.tokens - third["count"]) <= (len(m["s7"].content) + 40) // 4
    assert s.calls[2]["total_cost_usd"] == pytest.approx(
        0.01
    )  # its own share over the forked point
    # a show of what the restart dropped goes back to the point that still holds it, read from the
    # cache, rather than writing the 20k again
    four = [*three[:4], m["r3"], *three[5:], Message("assistant", "noted", name="_t8"), SHOW, S10]
    asyncio.run(s(four))
    fourth = calls[3]
    assert (
        _after(fourth["args"], "--resume") == _after(calls[1]["args"], "--session-id")
        and s.restarts == 2
    )
    assert (
        fourth["prompt"].startswith("<USER>\n[_r6 h context.hide]")
        and "n" * 100 not in fourth["prompt"]
    )


def test_a_show_of_what_no_live_point_holds_is_sent_as_new(monkeypatch):
    """The same show when the point holding the read has passed the cache's life: going back to it
    would write the 20k again, so the entry is sent as new on the current session."""
    now = [0.0]
    monkeypatch.setattr(claude_code, "_clock", lambda: now[0])
    fake, calls = _forking(READ, HIDE, "noted", "back")
    monkeypatch.setattr(claude_code, "_exec", fake)
    s = ClaudeCodeSession(cli="/bin/claude")
    m = _chat(20000)
    one, two, three = _views(m)
    asyncio.run(s(one))
    asyncio.run(s(two))
    now[0] = 3000.0
    asyncio.run(s(three))  # forks from the first point, which is read again now
    now[0] = (
        claude_code._CACHE_TTL_S + 100
    )  # the second point, the one holding the read, is past it
    four = [*three[:4], m["r3"], *three[5:], Message("assistant", "noted", name="_t8"), SHOW, S10]
    asyncio.run(s(four))
    fourth = calls[3]
    assert (
        _after(fourth["args"], "--resume") == _after(calls[2]["args"], "--session-id")
        and s.restarts == 1
    )
    assert fourth["prompt"] == "\n\n".join((m["r3"].content, SHOW.content, S10.content))


def test_a_show_of_what_the_session_still_holds_sends_nothing_again(monkeypatch):
    fake, calls = _forking(READ, HIDE, "noted", "back")
    monkeypatch.setattr(claude_code, "_exec", fake)
    s = ClaudeCodeSession(cli="/bin/claude")
    m = _chat(400)
    one, two, three = _views(m)
    for view in (one, two, three):
        asyncio.run(s(view))
    four = [*three[:4], m["r3"], *three[5:], Message("assistant", "noted", name="_t8"), SHOW, S10]
    planned = s.plan(four[1:-1])
    assert (planned.restart, planned.frees) == (False, 0)
    asyncio.run(s(four))
    assert calls[3]["prompt"] == SHOW.content + "\n\n" + S10.content and s.restarts == 0
    # the count the call reported is the one planned, and the notice the plan did not yet see
    assert 0 <= calls[3]["count"] - planned.tokens <= len(S10.content) // 4 + 2


def test_with_no_point_left_intact_the_session_starts_over_from_the_whole_view(monkeypatch):
    """A summary over the first turn's notice: every point the session passed holds it, so the
    restart writes the whole view as a new session, the system prompt with it."""
    fake, calls = _forking(READ, HIDE, "noted")
    monkeypatch.setattr(claude_code, "_exec", fake)
    s = ClaudeCodeSession(cli="/bin/claude")
    m = _chat(20000)
    one, two, _ = _views(m)
    asyncio.run(s(one))
    asyncio.run(s(two))
    summary = Message(
        "user", "[summary before _s1] the notes say three things", name="_s1", folded=True
    )
    three = [SYSTEM, m["in0"], summary, m["s4"], m["t5"], m["r6"], m["s7"]]
    asyncio.run(s(three))
    third = calls[2]
    assert "--resume" not in third["args"] and third["system"] == "the profile"
    assert third["prompt"].startswith("<USER>\n[_in0]") and "n" * 100 not in third["prompt"]
    assert s.restarts == 1


def test_a_point_past_the_cache_life_is_priced_as_written_again(monkeypatch):
    """The same small hide, after an hour idle: the session's prefix would be written again whether it
    went on or started over, so starting over costs nothing extra and happens."""
    now = [0.0]
    monkeypatch.setattr(claude_code, "_clock", lambda: now[0])
    fake, calls = _forking(READ, HIDE, "noted")
    monkeypatch.setattr(claude_code, "_exec", fake)
    s = ClaudeCodeSession(cli="/bin/claude")
    one, two, three = _views(_chat(400))
    asyncio.run(s(one))
    asyncio.run(s(two))
    assert not s.plan(three[1:-1]).restart  # within the hour: it waits (the control)
    now[0] = claude_code._CACHE_TTL_S + 1
    assert s.plan(three[1:-1]).restart
    asyncio.run(s(three))
    assert s.restarts == 1


@pytest.mark.parametrize(
    ("timing", "read_after"),
    [
        ({"duration_ms": 50000, "time_to_request_ms": 20000, "duration_api_ms": 1}, 30.0),
        ({"duration_ms": 90000, "time_to_request_ms": 0, "duration_api_ms": 1}, 60.0),
        ({"duration_ms": 90000, "time_to_request_ms": 40000, "duration_api_ms": 1}, 60.0),
        ({}, 60.0),
        ({"duration_ms": 50000, "duration_api_ms": 1}, 60.0),
        ({"duration_ms": 50000, "time_to_request_ms": True, "duration_api_ms": 1}, 60.0),
        ({"duration_ms": 20000, "time_to_request_ms": 50000, "duration_api_ms": 1}, 60.0),
    ],
    ids=[
        "one request",
        "a turn longer than the call",
        "a turn longer than the call, its first request inside the call",
        "no time printed",
        "no first-request time printed",
        "a time printed as true",
        "a first request after the turn ended",
    ],
)
def test_a_points_hour_runs_from_the_providers_read_not_the_clis_startup(
    monkeypatch, timing, read_after
):
    """Every call takes 60 s: 10 s starting the CLI, which can wait on MCP servers, then a 50 s turn
    whose request goes out 20 s in and is answered 30 s later. The provider read the point's prefix as
    the request arrived, so its hour runs from 30 s after the call went out, the reply's time less the
    rest of the turn: a second short of that hour the point is still warm though more than an hour has
    passed since the call went out, and a second past it a small hide starts over. The CLI's running api
    total, printed unchanged here, plays no part. With either time missing or not a number, a first
    request after the turn's end, or a turn longer than the call, wherever its first request would
    fall, the hour runs from the reply, so the point is never taken as expired while the provider may
    still hold it."""
    now = [0.0]
    monkeypatch.setattr(claude_code, "_clock", lambda: now[0])
    fake, calls = _forking(READ, HIDE, "noted")
    sent: list[float] = []

    async def slow(cli, args, prompt, **kw):
        sent.append(now[0])
        now[0] += 60.0
        text, envelope = await fake(cli, args, prompt, **kw)
        return text, {**envelope, **timing}

    monkeypatch.setattr(claude_code, "_exec", slow)
    s = ClaudeCodeSession(cli="/bin/claude")
    one, two, three = _views(_chat(400))
    asyncio.run(s(one))
    now[0] = 1000.0
    asyncio.run(s(two))
    read = sent[-1] + read_after
    now[0] = read + claude_code._CACHE_TTL_S - 1
    assert not s.plan(three[1:-1]).restart
    now[0] = read + claude_code._CACHE_TTL_S + 1
    assert s.plan(three[1:-1]).restart


@pytest.mark.parametrize(
    ("served", "asked", "size", "restart"),
    [
        ("claude-haiku-4-5-20251001", None, 1000, True),
        ("claude-opus-5-5", None, 1000, False),
        ("claude-opus-5-5", None, 1600, True),
        ("claude-fable-5-1", None, 1600, False),
        (None, "opus", 1000, False),
    ],
)
def test_a_restart_is_priced_at_the_cache_prices_of_the_model_the_cli_reports_serving(
    monkeypatch, served, asked, size, restart
):
    """A write costs twice an input token on every model, and a read a tenth of one on most, a
    twentieth on Opus 5.5 and a fortieth on Fable 5.1: the same hide pays for a restart on one model
    and not on the next. With no served model printed, an alias prices as the model the CLI runs."""
    monkeypatch.delenv("ANTHROPIC_DEFAULT_OPUS_MODEL", raising=False)
    fake, _ = _forking(READ, HIDE, "noted")

    async def serving(cli, args, prompt, **kw):
        text, envelope = await fake(cli, args, prompt, **kw)
        return text, (
            {**envelope, "modelUsage": {served: {"inputTokens": 4000}}} if served else envelope
        )

    monkeypatch.setattr(claude_code, "_exec", serving)
    s = ClaudeCodeSession(cli="/bin/claude", model=asked)
    one, two, three = _views(_chat(size))
    asyncio.run(s(one))
    asyncio.run(s(two))
    assert s.plan(three[1:-1]).restart is restart
    asyncio.run(s(three))
    assert s.restarts == int(restart)


@pytest.mark.parametrize(
    ("envelope", "asked", "ratio"),
    [
        ({"modelUsage": {"claude-opus-5-5-20261001": {}}}, None, 40),
        ({"modelUsage": {"claude-opus-5-50-20261001": {}}}, None, 20),
        ({"modelUsage": {"m": {"canonicalModel": "claude-fable-5-1"}}}, None, 80),
        (
            {
                "modelUsage": {
                    "claude-haiku-4-5": {"inputTokens": 10},
                    "claude-mythos-5-1": {"cacheReadInputTokens": 9000},
                }
            },
            None,
            80,
        ),
        (
            {
                "modelUsage": {
                    "claude-haiku-4-5": {"cacheReadInputTokens": 9000},
                    "claude-mythos-5-1": {"inputTokens": 10},
                }
            },
            None,
            20,
        ),
        ({"modelUsage": {"claude-haiku-4-5": {}}}, "claude-opus-5-5", 20),
        ({"modelUsage": {"claude-haiku-4-5": {}}}, "opus", 20),
        ({"modelUsage": {"opus": {}}}, None, 40),
        ({"modelUsage": {"m": {}}}, "claude-opus-5-5", 40),
        ({}, "claude-opus-5-5", 40),
        ({}, "claude-fable-5", 20),
        ({}, "opus", 40),
        ({}, "fable[1m]", 80),
        ({}, "sonnet", 20),
        ({}, "gpt-4o", 20),
        ({}, None, 20),
    ],
    ids=[
        "a dated id",
        "an id that only begins like one the table names",
        "the canonical name",
        "several, the one that took the most input",
        "several, the other way turn",
        "the served model over the one asked for",
        "the served model over an alias asked for",
        "an alias served",
        "a served name that is no model id, the one asked for",
        "none served, the one asked for",
        "Fable 5 reads at a tenth",
        "an alias, as the CLI resolves it",
        "an alias with the long context",
        "an alias of a model at a tenth",
        "another provider's model",
        "nothing named",
    ],
)
def test_a_cache_writes_price_in_reads_is_the_served_models(monkeypatch, envelope, asked, ratio):
    for family in ("OPUS", "FABLE", "SONNET", "HAIKU"):
        monkeypatch.delenv(f"ANTHROPIC_DEFAULT_{family}_MODEL", raising=False)
    assert claude_code._write_over_read(envelope, asked) == ratio


def test_an_alias_prices_as_the_model_the_childs_environment_points_it_at(monkeypatch):
    """`ANTHROPIC_DEFAULT_OPUS_MODEL` moves what the CLI runs for `opus` when the child is given it;
    this process's own does not reach a child given no environment, so it moves nothing."""
    env = {"ANTHROPIC_DEFAULT_OPUS_MODEL": "claude-haiku-4-5"}
    assert claude_code._write_over_read({}, "opus", env) == 20
    env = {"ANTHROPIC_DEFAULT_OPUS_MODEL": "claude-fable-5-1"}
    assert claude_code._write_over_read({}, "opus", env) == 80
    monkeypatch.setenv("ANTHROPIC_DEFAULT_OPUS_MODEL", "claude-fable-5-1")
    assert claude_code._write_over_read({}, "opus") == 40


def test_a_continued_chats_first_figure_stands_on_the_last_session_calls_count(monkeypatch):
    """No point yet: the first call starts from the whole view, and the figure is the count the last
    call of the chat's previous session reported, moved by the characters since, never the bare
    estimate (which read ~15k where the call stood in ~31.7k)."""
    fake, calls = _forking("next")
    monkeypatch.setattr(claude_code, "_exec", fake)
    _, _, three = _views(_chat(400))
    body = three[1:-1]
    prompt = _agent.transcript(body)
    s = ClaudeCodeSession(cli="/bin/claude", base=(31000, len(prompt) - 400))
    assert s.plan(body) == claude_code.SessionPlan(False, 0, 31100)
    assert (
        ClaudeCodeSession(cli="/bin/claude").plan(body).tokens is None
    )  # no count: the actor's own
    asyncio.run(s(three))
    assert s.calls[0]["prompt_chars"] == len(calls[0]["prompt"])
    assert s.base == (calls[0]["count"], len(calls[0]["prompt"]))  # a start sets its own


def _through_the_actor(tmp_path, monkeypatch, size: int):
    """A console run on the session backend: a read of `size` characters, its hide, two more turns."""
    from tests.runtime.test_chat import reader

    (tmp_path / "notes.txt").write_text("n" * size)
    turns = [
        '<lact f1>read(path="notes.txt")</lact>',
        '<lact h1>context.hide(refs=["f1"])</lact>',
        "noted",
        "ok",
    ]
    fake, calls = _forking(*turns)
    monkeypatch.setattr(claude_code, "_exec", fake)
    actor, profile = reader(tmp_path)
    s = ClaudeCodeSession(cli="/bin/claude")
    run = asyncio.run(actor.run(profile, RunRequest(inputs=("read the notes",), max_turns=4), s))
    hidden = next(e for e in run.record if e.kind is Kind.RESULT and e.alias == "h1")
    assert hidden.content.ok and len(calls) == 4
    notices = [str(e.content) for e in run.record if str(e.content).startswith("<system turn=")]
    figures = [int(n.split("context: ~")[1].split(" ")[0]) for n in notices]
    return s, calls, notices, figures


def test_through_the_actor_a_small_hide_is_told_as_still_held_and_the_figure_keeps_it(
    tmp_path, monkeypatch
):
    s, calls, notices, figures = _through_the_actor(tmp_path, monkeypatch, 400)
    assert s.restarts == 0
    for before, call in zip(
        calls, calls[1:], strict=False
    ):  # each call goes on from the one before
        assert _after(call["args"], "--resume") == _after(before["args"], "--session-id")
        assert "read the notes" not in call["prompt"]  # only what the view gained is sent
    assert "session: still holds ~" in notices[2] and "session:" not in notices[1]
    assert "session: still holds" not in notices[3]  # told once, while the amount stands
    # the figure is what each call stood in, the held read included: it did not drop at the hide
    assert figures[2] >= figures[1]
    for figure, call, notice in zip(figures[1:], calls[1:], notices[1:], strict=False):
        assert 0 <= call["count"] - figure <= len(notice) // 4 + 2


def test_through_the_actor_a_large_hide_is_told_as_a_restart_and_the_figure_drops(
    tmp_path, monkeypatch
):
    s, calls, notices, figures = _through_the_actor(tmp_path, monkeypatch, 20000)
    assert s.restarts == 1 and "--fork-session" in calls[2]["args"]
    assert _after(calls[2]["args"], "--resume") == _after(calls[0]["args"], "--session-id")
    assert (
        "session: starts over from this view; ~" in notices[2]
        and "tokens it held beyond the view are gone" in notices[2]
    )
    assert figures[2] < figures[1] - 4000
    for figure, call, notice in zip(figures[1:], calls[1:], notices[1:], strict=False):
        assert abs(call["count"] - figure) <= (len(notice) + 60) // 4


def test_through_the_actor_the_runtimes_fold_forks_from_the_point_before_what_it_folded(
    tmp_path, monkeypatch
):
    """The view past its budget: the runtime folds the read, and the session starts over from the
    point made before the read was sent, so the read is gone from what the session holds."""
    from tests.runtime.test_chat import reader

    (tmp_path / "notes.txt").write_text("n" * 20000)
    fake, calls = _forking('<lact f1>read(path="notes.txt")</lact>', "noted", "ok")
    monkeypatch.setattr(claude_code, "_exec", fake)
    actor, profile = reader(tmp_path)
    s = ClaudeCodeSession(cli="/bin/claude")
    run = asyncio.run(
        actor.run(profile, RunRequest(inputs=("read the notes",), max_turns=3, view_budget=3000), s)
    )
    notices = [str(e.content) for e in run.record if str(e.content).startswith("<system turn=")]
    assert (
        "1 older entries" in notices[2] and "session: starts over from this view; ~" in notices[2]
    )
    assert "--fork-session" in calls[2]["args"]
    assert _after(calls[2]["args"], "--resume") == _after(calls[0]["args"], "--session-id")
    # the folded read goes as its placeholder; only the settled line's short preview carries its text
    assert "[hidden; *name or context.show reopens: _r3 f1 read ~" in calls[2]["prompt"]
    assert "n" * 1000 not in calls[2]["prompt"]
    figures = [int(n.split("context: ~")[1].split(" ")[0]) for n in notices]
    assert figures[2] < figures[1] - 4000
    for figure, call, notice in zip(figures[1:], calls[1:], notices[1:], strict=False):
        assert (
            abs(call["count"] - figure) <= (len(notice) + 60) // 4
        )  # told what each call stood in


def test_a_whole_view_restart_prices_the_system_prompt_it_writes_again(monkeypatch):
    """The summary that starts a session over from the whole view, under a long system prompt: a new
    session writes the prompt again where going on does not, so here going on is cheaper."""
    fake, calls = _forking(READ, HIDE, "noted")
    monkeypatch.setattr(claude_code, "_exec", fake)
    s = ClaudeCodeSession(cli="/bin/claude")
    m = _chat(20000)
    one, two, _ = _views(m)
    system = Message("system", "p" * 100_000)
    asyncio.run(s([system, *one[1:]]))
    asyncio.run(s([system, *two[1:]]))
    summary = Message(
        "user", "[summary before _s1] the notes say three things", name="_s1", folded=True
    )
    three = [system, m["in0"], summary, m["s4"], m["t5"], m["r6"], m["s7"]]
    assert not s.plan(three[:-1]).restart
    asyncio.run(s(three))
    assert "--resume" in calls[2]["args"] and s.restarts == 0


def test_what_the_session_holds_beyond_the_view_counts_each_of_two_identical_replies():
    view = [Message("assistant", "ok" * 200)]
    held = (
        (_agent.REPLY, hash("ok" * 200), 400),
        (_agent.REPLY, hash("ok" * 200), 400),
    )
    assert _agent.beyond(view, held) == 400  # one shown, the other held beyond it
    assert _agent.beyond(view + view, held) == 0


def test_each_call_reads_the_release_of_the_file_its_path_names_now_and_starts_that_file(
    tmp_path, monkeypatch
):
    """The program's path is a link: each call follows it, reads the release again only when the
    file it names is another one or was replaced, and starts the file whose release it read. A link
    turned to a release that its check refuses is sent no prompt; a path naming nothing is refused."""

    async def once(program, depends, check, *, wait):
        return float("inf"), "refused" if depends["release"] == "1.0.0" else None

    monkeypatch.setattr(claude_code._kept, "once", once)
    monkeypatch.setattr(claude_code, "_version", _VERSION)
    monkeypatch.setattr(_agent, "identity", _IDENTITY)
    old = tmp_path / "old"
    new = tmp_path / "new"
    first = _program(old)
    _program(new, "1.0.0 (Claude Code)")
    link = tmp_path / "claude"
    link.symlink_to(first)
    chat = ClaudeCode(cli=str(link))
    asyncio.run(chat([IN0]))
    asyncio.run(chat([IN0]))
    # the file the link names was started (it writes beside itself), and its release read once
    assert len(_argvs(old)) == 2 and len(list(old.glob("version-*"))) == 1
    assert _argvs(tmp_path) == []
    link.unlink()
    link.symlink_to(new / "claude")
    with pytest.raises(ClaudeCodeError, match="^refused$"):
        asyncio.run(chat([IN0]))
    assert _argvs(new) == []
    link.unlink()
    link.symlink_to(first)
    Path(first).write_text(Path(first).read_text() + "\n")  # the same path, a file replaced
    asyncio.run(chat([IN0]))
    assert len(_argvs(old)) == 3 and len(list(old.glob("version-*"))) == 2
    link.unlink()
    link.symlink_to(tmp_path / "missing")
    with pytest.raises(ClaudeCodeError, match="is gone"):
        asyncio.run(chat([IN0]))
    assert len(chat.calls) == 3


def test_a_program_given_no_environment_gets_the_hosts_home_and_no_credential(
    tmp_path, monkeypatch
):
    """With no `env` the child is handed `ENV_KEPT` of this process's environment and nothing else:
    no provider key, and nothing that says another Claude Code started it. An `env` given is the
    child's whole environment. Over either go the switches that turn off the advisor, tool search, the
    reading of files a prompt names and its effort word, which no `env` can turn on again."""
    monkeypatch.setattr(claude_code, "_version", _VERSION)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "from-the-host")
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    script = RECORDS.replace(
        "'prompt': prompt}", "'prompt': prompt, 'env': dict(__import__('os').environ)}"
    )
    assert script != RECORDS
    cli = _program(tmp_path / "p", script=script)
    asyncio.run(ClaudeCode(cli=cli)([IN0]))
    env = {
        "HOME": "/h",
        "ANTHROPIC_API_KEY": "given",
        "ENABLE_TOOL_SEARCH": "true",
        "CLAUDE_CODE_DISABLE_ADVISOR_TOOL": "0",
        "CLAUDE_CODE_DISABLE_ATTACHMENTS": "0",
    }
    asyncio.run(ClaudeCode(cli=cli, env=env)([IN0]))
    asyncio.run(ClaudeCodeSession(cli=cli, env=env)([SYSTEM, IN0, SYS1]))
    kept, given, session = (seen["env"] for seen in _argvs(tmp_path / "p"))
    off = {
        "CLAUDE_CODE_DISABLE_ADVISOR_TOOL": "1",
        "ENABLE_TOOL_SEARCH": "false",
        "CLAUDE_CODE_DISABLE_ATTACHMENTS": "1",
        "CLAUDE_CODE_DISABLE_ULTRATHINK": "1",
    }
    assert all(off.items() <= child.items() for child in (kept, given, session))
    assert env["ENABLE_TOOL_SEARCH"] == "true"  # the caller's own is not written to
    assert "ANTHROPIC_API_KEY" not in kept and "CLAUDECODE" not in kept
    assert kept["HOME"] == str(tmp_path / "home")
    # what the platform's own start-up adds is named with leading underscores
    assert {k for k in kept if not k.startswith("__")} <= {*_child.ENV_KEPT, *off}
    assert given["ANTHROPIC_API_KEY"] == "given" and given["HOME"] == "/h"
    assert "CLAUDECODE" not in given


@pytest.mark.parametrize("how", ["fails", "times out", "is cancelled"])
def test_an_acting_call_that_does_not_answer_closes_its_turns_server_and_lands_on_calls(
    tmp_path, monkeypatch, how
):
    """The turn's server is open while the program runs and closed however the call ends: its
    directory, configuration included, is gone, and the call stands on `calls` with why it ended."""
    real = claude_code._exec
    seen: list[Path] = []

    async def through(cli, args, prompt, **kw):
        config = Path(_last(args, "--mcp-config"))
        assert config.is_file()
        seen.append(config)
        return await real(cli, args, prompt, **kw)

    monkeypatch.setattr(claude_code, "_exec", through)
    if how == "fails":
        cli = _cli(tmp_path, "down", "", 1, "DOWN-REASON")
    else:
        cli = _program(tmp_path / "slow", script="import time; time.sleep(30)")
    w = _world()
    s = ClaudeCodeSession(cli=cli, actor=w.actor, timeout=0.5 if how == "times out" else 30)
    view = _on([SYSTEM, IN0, SYS1], w.run.id)

    async def go():
        if how == "is cancelled":
            await asyncio.wait_for(s(view), 0.5)
        else:
            await s(view)

    t0 = time.monotonic()
    with pytest.raises(TimeoutError if how == "is cancelled" else ClaudeCodeError):
        asyncio.run(go())
    assert time.monotonic() - t0 < 10
    assert len(seen) == 1 and not seen[0].parent.exists()
    why = {
        "fails": "DOWN-REASON",
        "times out": "did not answer within 0.5s",
        "is cancelled": claude_code._CANCELLED,
    }[how]
    assert len(s.calls) == 1 and why in s.calls[0]["error"]


def test_a_program_that_cannot_start_or_prints_no_result_lands_the_failure_on_calls(tmp_path):
    """Once a call asks its program to start, its failure stands on `calls`, in both shapes: a file
    that cannot be started, output that is not UTF-8, JSON that is no object, and a result that is
    missing or no text, however falsey."""
    plain = tmp_path / "plain"
    plain.write_text("not a program")  # not executable
    latin = _cli(tmp_path, "latin", "", 0)
    (tmp_path / "latin.out").write_bytes(b'{"result": "caf\xe9"}')
    cases = (
        (str(plain), "claude could not start"),
        (latin, "unparseable claude output"),
        (_cli(tmp_path, "listed", "[1, 2]", 0), "claude printed no result object"),
        (_cli(tmp_path, "numbered", '{"result": 5}', 0), "claude's result is no text"),
        (_cli(tmp_path, "resultless", '{"subtype": "success"}', 0), "claude's result is no text"),
        (_cli(tmp_path, "nulled", '{"result": null}', 0), "claude's result is no text"),
        (_cli(tmp_path, "zeroed", '{"result": 0}', 0), "claude's result is no text"),
        (_cli(tmp_path, "falsed", '{"result": false}', 0), "claude's result is no text"),
        (
            _cli(tmp_path, "unlisted", '{"result": "ok", "earlier_results": "one"}', 0),
            "claude's earlier results are no texts",
        ),
        (
            _cli(tmp_path, "mixed", '{"result": "ok", "earlier_results": ["one", 2]}', 0),
            "claude's earlier results are no texts",
        ),
    )
    for cli, why in cases:
        for backend, view in (
            (ClaudeCode(cli=cli), [IN0]),
            (ClaudeCodeSession(cli=cli), [SYSTEM, IN0, SYS1]),
        ):
            with pytest.raises(ClaudeCodeError, match=why):
                asyncio.run(backend(view))
            assert len(backend.calls) == 1 and why in backend.calls[0]["error"], backend.calls


def test_what_earlier_turns_of_a_call_answered_comes_before_its_last_text(tmp_path):
    """A call whose program took another turn by itself prints the last turn's text as its result and
    the texts before it apart: the reply is all of them in order, and `calls` keeps none."""
    printed = {"type": "result", "total_cost_usd": 0.5, "result": "three"}
    for name, earlier, said in (
        ("two", {"earlier_results": ["one", "two"]}, "one\n\ntwo\n\nthree"),
        ("blank", {"earlier_results": ["one"], "result": ""}, "one"),
        ("none", {"earlier_results": []}, "three"),
        ("absent", {}, "three"),
    ):
        cli = _cli(tmp_path, name, json.dumps({**printed, **earlier}), 0)
        for backend, view in (
            (ClaudeCode(cli=cli), [IN0]),
            (ClaudeCodeSession(cli=cli), [SYSTEM, IN0, SYS1]),
        ):
            assert asyncio.run(backend(view)) == said
            assert backend.calls[0]["total_cost_usd"] == 0.5
            assert not {"result", "earlier_results"} & set(backend.calls[0])


def test_figures_that_are_no_numbers_are_read_as_unknown_and_the_call_stands(tmp_path):
    """A program that prints its usage and cost as something other than numbers answers all the
    same: what it cost is kept as printed, and a share that cannot be taken is unknown."""
    odd = json.dumps(
        {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "result": "ok",
            "total_cost_usd": "x",
            "duration_api_ms": float("nan"),
            "num_turns": "2",
            "usage": {
                "input_tokens": "5",
                "output_tokens": 1,
                "iterations": [{"input_tokens": "3", "cache_read_input_tokens": True}],
            },
            "modelUsage": {"claude-x": {"inputTokens": "9"}, "other": 4},
        }
    )
    cli = _cli(tmp_path, "odd", odd, 0)
    chat = ClaudeCode(cli=cli)
    assert asyncio.run(chat([IN0])) == "ok" and chat.calls[0]["total_cost_usd"] == "x"
    s = ClaudeCodeSession(cli=cli)
    asyncio.run(s([SYSTEM, IN0, SYS1]))
    asyncio.run(s([SYSTEM, IN0, M2, R3, SYS4]))
    assert len(s.calls) == 2
    assert s.calls[1]["total_cost_usd"] is None and s.calls[1]["duration_api_ms"] is None


def test_an_answer_that_names_no_cost_is_returned_with_the_cost_unknown(tmp_path):
    """A program that prints no cost at all has still answered: the reply stands on a session's first
    call and on the ones after it, and its cost is unknown, never zero."""
    bare = json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "ok"})
    cli = _cli(tmp_path, "bare", bare, 0)
    chat, session = ClaudeCode(cli=cli), ClaudeCodeSession(cli=cli)
    for backend, views in (
        (chat, [[IN0]]),
        (session, [[SYSTEM, IN0, SYS1], [SYSTEM, IN0, M2, R3, SYS4]]),
    ):
        for view in views:
            reply = asyncio.run(backend(view))
            assert reply == "ok" and reply.cost is None
        assert len(backend.calls) == len(views)


def test_an_acting_session_runs_its_turns_uncapped_unless_told_and_refuses_a_cap_of_one(
    monkeypatch, servers
):
    """A tool's result comes back in the model's next turn, so an acting session held to one turn
    could act and never answer: it is refused. Unless told otherwise an acting session sets no cap,
    and the chat shape keeps its one turn."""
    with pytest.raises(ClaudeCodeError, match="needs more than one model turn"):
        _acting(max_turns=1)
    calls: list[dict] = []
    monkeypatch.setattr(claude_code, "_exec", _fake_exec(calls))
    s = _acting()
    asyncio.run(s(_on([SYSTEM, IN0, SYS1])))
    assert s.max_turns == 0 and "--max-turns" not in calls[0]["args"]
    asyncio.run(_acting(max_turns=8)(_on([SYSTEM, IN0, SYS1])))
    assert _after(calls[1]["args"], "--max-turns") == "8"
    assert ClaudeCodeSession(cli="/bin/claude").max_turns == 1
