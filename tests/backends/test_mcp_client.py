"""An MCP server's tools as the runtime's handlers (lionagi ADR-0157 D12, ADR-0112).

Each case starts the fake server beside this file as a child process and speaks MCP to it over its
standard streams, as the client does with any server; the server writes each message it receives to
a log the case reads.
"""

from __future__ import annotations

import asyncio
import gc
import json
import logging
import os
import signal
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel, ValidationError

from lionagi.backends import mcp_client
from lionagi.backends.mcp_client import (
    PROTOCOL_VERSION,
    MCPClient,
    MCPError,
    MCPToolError,
    handlers,
    qualified_name,
    register,
    registered_name,
)
from lionagi.runtime import Actor, Kind, Profile, RunRequest
from lionagi.runtime.spec import render_guidance

SERVER = Path(__file__).with_name("mcp_fake_server.py")
NAMES = [
    "mcp__fake__echo",
    "mcp__fake__read_file",
    "mcp__fake__fail",
    "mcp__fake__shape",
    "mcp__fake__parts",
    "mcp__fake__slow",
    "mcp__fake__env",
    "mcp__fake__die",
]


def _client(log: Path, mode: str = "normal", **kw: Any) -> MCPClient:
    return MCPClient("fake", sys.executable, [str(SERVER), mode], env={"FAKE_LOG": str(log)}, **kw)


def _log(log: Path) -> list[dict]:
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text().splitlines()]


async def _until(check, seconds: float = 10.0) -> None:
    for _ in range(int(seconds / 0.02)):
        if check():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("the condition never held")


def _go(main) -> Any:
    return asyncio.run(asyncio.wait_for(main(), 60))


def _by_name(built) -> dict:
    return {h.name: h for h in built}


def test_a_servers_tools_register_whole_and_a_call_sends_the_servers_own_name(tmp_path):
    log = tmp_path / "log"
    actor = Actor(f"mcp-{uuid.uuid4().hex[:8]}")

    async def main():
        async with _client(log) as client:
            names = await register(actor, client)
            turn = '<lact r>mcp__fake__read_file(path="notes.txt")</lact>'

            async def backend(messages):
                return turn

            run = await actor.run(Profile("p"), RunRequest(inputs=("go",), max_turns=1), backend)
            return names, run, client.server

    names, run, server = _go(main)
    # every page of the listing, in the server's order, a `-` said as `_`
    assert names == NAMES
    assert server["serverInfo"] == {"name": "fake", "version": "1"}
    (row,) = [e for e in run.record.entries if e.kind is Kind.RESULT]
    assert (row.content.spec, row.content.ok, row.content.value) == (
        "mcp__fake__read_file",
        True,
        "read notes.txt",
    )
    sent = [m for m in _log(log) if m.get("method") == "tools/call"]
    # the server hears its own name for the tool and only the arguments given
    assert [m["params"] for m in sent] == [
        {"name": "read-file", "arguments": {"path": "notes.txt"}}
    ]
    listed = [m for m in _log(log) if m.get("method") == "tools/list"]
    assert [m.get("params") for m in listed] == [{}, {"cursor": "3"}, {"cursor": "6"}]
    (hello,) = [m for m in _log(log) if m.get("method") == "initialize"]
    assert hello["params"]["protocolVersion"] == PROTOCOL_VERSION
    assert [m["method"] for m in _log(log)][:2] == ["initialize", "notifications/initialized"]


def test_a_tools_spec_is_its_schema_and_checks_its_top_level(tmp_path):
    async def main():
        async with _client(tmp_path / "log") as client:
            return _by_name(await handlers(client, requires={"net"}))

    built = _go(main)
    echo, read = built["mcp__fake__echo"].spec, built["mcp__fake__read_file"].spec
    assert all(h.requires == frozenset({"net"}) and h.effect == "write" for h in built.values())
    # what a provider's tool calling is sent, and what the model is shown
    assert echo.model_json_schema() == {
        "type": "object",
        "properties": {
            "text": {"type": "string", "description": "what to say"},
            "times": {"type": "integer"},
        },
        "required": ["text"],
        "additionalProperties": False,
    }
    guidance = render_guidance(echo)
    assert guidance.splitlines()[0] == "mcp__fake__echo: Say the text back."
    assert "  text: str  # what to say" in guidance and "  times: int = None" in guidance
    with pytest.raises(ValidationError):
        echo.model_validate({})  # `text` is required
    with pytest.raises(ValidationError):
        echo.model_validate({"text": "a", "loud": True})  # the schema takes no other key
    with pytest.raises(ValidationError):
        read.model_validate({"path": "p", "mode": "other"})
    with pytest.raises(ValidationError):
        read.model_validate({"path": "p", "tags": [1]})
    # names Python or pydantic cannot hold are held under made ones and sent as the server's own
    given = {"path": "p", "class": "c", "model_x": 1.5, "limit": None, "extra": [1]}
    request = read.model_validate(given)
    assert request.model_dump(mode="json", by_alias=True, exclude_unset=True) == given


def test_an_argument_is_sent_as_the_type_its_property_declares_or_refused(tmp_path):
    """Text that says a number is how a model's own text reaches a call."""
    log = tmp_path / "log"
    actor = Actor(f"mcp-{uuid.uuid4().hex[:8]}")
    turn = '<lvar n>2</lvar><lact r>mcp__fake__echo(text="ab", times=*n)</lact>'

    async def main():
        async with _client(log) as client:
            await register(actor, client)
            echo = _by_name(await handlers(client))["mcp__fake__echo"].spec

            async def backend(messages):
                return turn

            await actor.run(Profile("p"), RunRequest(inputs=("go",), max_turns=1), backend)
            return echo

    echo = _go(main)
    (sent,) = [m for m in _log(log) if m.get("method") == "tools/call"]
    assert sent["params"]["arguments"] == {"text": "ab", "times": 2}
    for wrong in ({"text": "a", "times": "two"}, {"text": "a", "times": 2.5}, {"text": 2}):
        with pytest.raises(ValidationError):
            echo.model_validate(wrong)


def test_a_key_the_schema_requires_without_describing_it_is_required_all_the_same():
    tool = {
        "name": "t",
        "inputSchema": {
            "type": "object",
            "properties": {"a": {"type": "string"}},
            "required": ["a", "b"],
        },
    }
    spec = mcp_client._spec("s", "T", tool)
    with pytest.raises(ValidationError):
        spec.model_validate({"a": "x"})  # `b` is required, though no property names it
    given = {"a": "x", "b": [1]}
    sent = spec.model_validate(given).model_dump(mode="json", by_alias=True, exclude_unset=True)
    assert sent == given


def test_arguments_are_read_again_from_what_was_read_of_them():
    """A dump has each under its attribute, which has a name of its own where Python cannot write the key."""
    schema = {"type": "object", "properties": {"class": {"type": "string"}}, "required": ["class"]}
    for closed in ({}, {"additionalProperties": False}):
        spec = mcp_client._spec("s", "T", {"name": "t", "inputSchema": schema | closed})
        read = spec.model_validate({"class": "x"})
        assert spec.model_validate(read.model_dump(exclude_unset=True)) == read


def test_privileges_given_as_an_iterator_are_required_by_every_tool_and_a_bare_string_is_refused(
    tmp_path,
):
    async def main():
        async with _client(tmp_path / "log") as client:
            built = await handlers(client, requires=iter(["net", "fs"]))
            with pytest.raises(TypeError, match=r"pass \('net',\) for one"):
                await handlers(client, requires="net")
            return built

    built = _go(main)
    assert len(built) == len(NAMES)
    assert {h.requires for h in built} == {frozenset({"net", "fs"})}


def test_a_listing_that_never_ends_is_stopped_at_its_timeout_and_its_last_page_cancelled(tmp_path):
    log = tmp_path / "log"

    async def main():
        async with _client(log, "endless", timeout=0.5) as client:
            started = time.monotonic()
            with pytest.raises(MCPError, match=r"did not list its tools within 0\.5 s"):
                await client.tools()
            took = time.monotonic() - started
            await _until(
                lambda: any(m.get("method") == "notifications/cancelled" for m in _log(log))
            )
            return took

    took = _go(main)
    assert took < 5
    listed = [m for m in _log(log) if m.get("method") == "tools/list"]
    # many pages, each answered at once, and the one still waiting at the deadline cancelled
    assert len(listed) > 2
    (cancelled,) = [m for m in _log(log) if m.get("method") == "notifications/cancelled"]
    assert cancelled["params"]["requestId"] in {m["id"] for m in listed}


def test_a_tools_answer_is_its_structured_content_else_its_text_and_a_failure_raises(tmp_path):
    async def main():
        async with _client(tmp_path / "log") as client:
            built = _by_name(await handlers(client))

            async def call(name, **args):
                handler = built[name]
                return await handler.fn(handler.spec.model_validate(args), None)

            got = {
                "shape": await call("mcp__fake__shape", n=2),
                "parts": await call("mcp__fake__parts"),
            }
            with pytest.raises(MCPToolError, match="^nope$"):
                await call("mcp__fake__fail")
            with pytest.raises(MCPError, match="no tool nothing"):
                await client.call("nothing", {})
            got["after"] = await call("mcp__fake__echo", text="ab", times=2)
            return got

    got = _go(main)
    assert got["shape"] == {"n": 4}
    assert got["parts"] == (
        "first\n[image image/png]\ninside\n[resource_link file:///b]\n[resource]"
    )
    assert got["after"] == "abab"  # a failed call leaves the server spoken to


def test_names_that_would_collide_or_run_long_refuse_the_whole_server(tmp_path):
    actor = Actor(f"mcp-{uuid.uuid4().hex[:8]}")

    class Held(BaseModel):
        __spec_name__ = "mcp__fake__env"

    async def main():
        errors = {}
        for mode in ("collide", "long", "badschema"):
            async with _client(tmp_path / mode, mode) as client:
                with pytest.raises(MCPError) as caught:
                    await register(actor, client)
                errors[mode] = str(caught.value)
        before = set(actor.operable)
        actor.handler(Held)(lambda req, ctx: None)
        async with _client(tmp_path / "held") as client:
            with pytest.raises(MCPError) as caught:
                await register(actor, client)
            errors["held"] = str(caught.value)
        return errors, before

    errors, before = _go(main)
    assert "'a-b' and 'a_b' would both be called 'mcp__fake__a_b'" in errors["collide"]
    assert "71 characters, over 64" in errors["long"]
    assert "its input schema is not an object" in errors["badschema"]
    assert "['mcp__fake__env'] are already registered" in errors["held"]
    # nothing of any of the four was registered
    assert not any(name.startswith("mcp__") for name in before)
    assert {n for n in actor.operable if n.startswith("mcp__")} == {"mcp__fake__env"}


def test_server_and_tool_names_are_checked_where_they_are_given():
    for tool, on_a_branch, on_an_actor in (
        ("read-file", "mcp__fs__read-file", "mcp__fs__read_file"),
        ("admin.tools.list", "mcp__fs__admin_tools_list", "mcp__fs__admin_tools_list"),
    ):
        assert registered_name("fs", tool) == on_a_branch
        assert qualified_name("fs", tool) == on_an_actor
    for server in ("my__fs", "1fs", "fs-x", "", "fs.x"):
        with pytest.raises(MCPError, match="load the server under another name"):
            MCPClient(server, sys.executable)
    assert registered_name("my__fs-x", "a") == "mcp__my__fs-x__a"  # a Branch takes more of them
    for server in ("", "fs.x", "my fs"):
        with pytest.raises(MCPError, match="load the server under another name"):
            registered_name(server, "a")
    for tool in ("read file", "", "a/b", "é"):
        for name in (registered_name, qualified_name):
            with pytest.raises(MCPError, match="a tool name is letters"):
                name("fs", tool)
    assert len(qualified_name("fs", "t" * 55)) == 64  # the longest taken
    with pytest.raises(MCPError, match="65 characters, over 64"):
        qualified_name("fs", "t" * 56)


def test_a_server_that_exits_mid_call_fails_the_call_with_its_code_and_what_it_said(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(mcp_client, "_LAST", 30.0)  # a loaded machine may be slow to see the exit

    async def main():
        async with _client(tmp_path / "log") as client:
            with pytest.raises(MCPError) as died:
                await client.call("die", {})
            with pytest.raises(MCPError) as after:
                await client.call("echo", {"text": "x"})
            return str(died.value), str(after.value), client.proc.returncode

    died, after, code = _go(main)
    assert "exited with code 3" in died and "dying now" in died
    assert after == died  # nothing more is sent to a server that is gone
    assert code == 3


def test_a_server_that_never_answers_its_start_times_out_and_is_stopped(tmp_path):
    client = _client(tmp_path / "log", "mute", timeout=0.5)

    async def main():
        with pytest.raises(MCPError, match="did not answer initialize within 0.5 s"):
            await client.start()

    _go(main)
    assert client.proc.returncode is not None
    # a start is never cancelled at the server: it is stopped instead
    assert not any(m.get("method") == "notifications/cancelled" for m in _log(tmp_path / "log"))


def test_stopping_kills_a_server_that_outlives_its_input_and_terminate(tmp_path):
    client = _client(tmp_path / "log", "stubborn")

    async def main():
        await client.start()
        started = time.monotonic()
        await client.close()
        await client.close()  # a second close does nothing
        return time.monotonic() - started

    took = _go(main)
    assert client.proc.returncode == -9  # neither its input closing nor SIGTERM ended it
    assert took < 10


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes and process groups")
@pytest.mark.parametrize("exits", ["as it is stopped", "before it is stopped"])
def test_what_a_server_left_behind_ends_when_the_server_exits(tmp_path, exits):
    """It holds the server's output open too, so neither the end of that output nor the call
    waiting on it is seen until it ends."""
    left = tmp_path / "left"
    os.mkfifo(left)
    env = {"LEFT": str(left)}
    client = MCPClient("fake", sys.executable, [str(SERVER), "leaves"], env=env)
    held = os.open(left, os.O_RDONLY | os.O_NONBLOCK)

    def ended() -> bool:
        try:
            return os.read(held, 1) == b""  # nobody has the pipe open any more
        except BlockingIOError:
            return False

    async def main():
        async with client:
            assert not ended()
            if exits == "before it is stopped":
                with pytest.raises(MCPError, match="exited with code 3"):
                    await client.call("die", {})
                await _until(ended)
        await _until(ended)

    try:
        _go(main)
    finally:
        os.close(held)


@pytest.mark.skipif(not hasattr(os, "killpg"), reason="needs process groups")
def test_a_servers_group_is_signalled_as_it_exits_and_never_after(tmp_path, monkeypatch):
    """Its number may belong to another process's group by then."""
    signalled = []
    killpg = os.killpg

    def signals(group, number):
        signalled.append((group, number))
        killpg(group, number)

    monkeypatch.setattr(os, "killpg", signals)

    async def main():
        async with _client(tmp_path / "log") as client:
            with pytest.raises(MCPError):
                await client.call("die", {})
            await _until(lambda: client.proc.returncode is not None)
            await asyncio.sleep(0)
            seen = list(signalled)
        await client.close()
        return client.proc.pid, seen

    pid, seen = _go(main)
    assert signalled == seen == [(pid, signal.SIGKILL)]


@pytest.mark.skipif(not hasattr(os, "killpg"), reason="needs process groups")
def test_a_stop_leaves_no_pipe_open_to_a_process_that_left_the_servers_group(tmp_path):
    holds = (
        "import os, time; os.setsid(); open('ready', 'w').write(str(os.getpid())); time.sleep(30)"
    )
    line = '"$0" -c "$1" & while [ ! -s ready ]; do sleep 0.05; done; exec "$0" "$2" normal'

    async def main():
        gc.collect()  # else what an earlier test left may be closed during the count
        before = len(os.listdir("/dev/fd"))
        async with MCPClient(
            "fake",
            "sh",
            ["-c", line, sys.executable, holds, str(SERVER)],
            env={"FAKE_LOG": str(tmp_path / "log")},
            cwd=tmp_path,
        ):
            during = len(os.listdir("/dev/fd"))
        await asyncio.sleep(0.05)
        return before, during, len(os.listdir("/dev/fd"))

    try:
        before, during, after = _go(main)
        assert during > before == after
    finally:
        os.kill(int((tmp_path / "ready").read_text()), signal.SIGKILL)


def test_a_stop_that_is_cancelled_still_ends_the_server(tmp_path, monkeypatch):
    monkeypatch.setattr(mcp_client, "_GRACE", 30.0)
    client = _client(tmp_path / "log", "stubborn")

    async def main():
        await client.start()
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(client.close(), 0.2)
        return await asyncio.wait_for(client.proc.wait(), 10)

    assert _go(main) == -9


def test_a_server_that_closes_its_output_and_runs_on_fails_a_waiting_call_at_once(
    tmp_path, monkeypatch
):
    """Within the moment given to its exit and its last words, not the time given to a stop."""
    monkeypatch.setattr(mcp_client, "_GRACE", 20.0)
    client = _client(tmp_path / "log", "hushed")

    async def main():
        try:
            await client.start()
            started = time.monotonic()
            with pytest.raises(MCPError, match="closed its output"):
                await client.call("slow", {})
            took = time.monotonic() - started
            assert client.proc.returncode is None
            return took
        finally:
            client.proc.stop(kill=True)
            await client.close()

    assert _go(main) < 3  # half a second, and room for a busy machine


def test_the_server_sees_only_the_environment_it_is_given_and_what_a_program_needs(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("LIONAGI_TEST_TOKEN", "not for the server")
    monkeypatch.setenv("PATH", "/usr/bin:/bin")

    async def main():
        async with _client(tmp_path / "log") as client:
            return json.loads(await client.call("env", {}))

    seen = _go(main)
    assert "LIONAGI_TEST_TOKEN" not in seen
    assert "FAKE_LOG" in seen and "PATH" in seen


def test_a_call_cancelled_while_it_waits_is_cancelled_at_the_server(tmp_path):
    log = tmp_path / "log"

    async def main():
        async with _client(log) as client:
            call = asyncio.create_task(client.call("slow", {}))
            await _until(lambda: any(m.get("method") == "tools/call" for m in _log(log)))
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await call
            await _until(
                lambda: any(m.get("method") == "notifications/cancelled" for m in _log(log))
            )
            return await client.call("echo", {"text": "on"})

    assert _go(main) == "on"
    (asked,) = [
        m for m in _log(log) if m.get("method") == "tools/call" and m["params"]["name"] == "slow"
    ]
    (note,) = [m for m in _log(log) if m.get("method") == "notifications/cancelled"]
    assert note["params"]["requestId"] == asked["id"]


def test_a_call_not_answered_in_time_is_cancelled_at_the_server(tmp_path):
    log = tmp_path / "log"

    async def main():
        async with _client(log, call_timeout=0.5) as client:
            with pytest.raises(MCPError, match="did not answer tools/call within 0.5 s"):
                await client.call("slow", {})
            await _until(
                lambda: any(m.get("method") == "notifications/cancelled" for m in _log(log))
            )
            return await client.call("echo", {"text": "on"})

    assert _go(main) == "on"
    (asked,) = [
        m for m in _log(log) if m.get("method") == "tools/call" and m["params"]["name"] == "slow"
    ]
    (note,) = [m for m in _log(log) if m.get("method") == "notifications/cancelled"]
    assert note["params"] == {
        "requestId": asked["id"],
        "reason": "the client stopped waiting after 0.5 s",
    }


BIG = "x" * 4_000_000  # past the pipe to a server and the writer's buffer together


def test_a_call_to_a_server_that_stopped_reading_fails_in_time_and_the_server_is_stopped(
    tmp_path,
):
    """The server takes nothing after its start, so a large call fills the pipe to it and the
    sending waits. The sending counts against the call's timeout; the note cancelling the call
    cannot be sent either, so after a grace the server is stopped and every later call fails at
    once."""

    async def main():
        async with _client(tmp_path / "log", "deaf", call_timeout=0.5) as client:
            started = time.monotonic()
            with pytest.raises(MCPError, match="did not answer tools/call within 0.5 s"):
                await client.call("echo", {"text": BIG})
            took = time.monotonic() - started
            code = client.proc.returncode
            started = time.monotonic()
            with pytest.raises(MCPError, match="stopped reading its input, so it was stopped"):
                await client.call("echo", {"text": "small"})
            return took, code, time.monotonic() - started

    took, code, then = _go(main)
    # the timeout, then at most the grace for the note: never the minute the case is given
    assert took < 0.5 + 2.0 + 1.5, took
    assert code is not None and then < 0.5


def test_a_call_cancelled_while_its_sending_waits_returns_and_the_server_is_stopped(tmp_path):
    async def main():
        async with _client(tmp_path / "log", "deaf") as client:  # no call timeout at all
            call = asyncio.create_task(client.call("echo", {"text": BIG}))
            await asyncio.sleep(0.3)
            started = time.monotonic()
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await call
            return time.monotonic() - started, client.proc.returncode

    took, code = _go(main)
    assert took < 2.0 + 1.5, took
    assert code is not None


def test_a_request_given_up_while_its_sending_waits_leaves_no_failure_unread(tmp_path, caplog):
    """A call given up while its sending waits, timed out or cancelled, is let go before the server
    is stopped, so the stop sets no failure on it that nothing reads: asyncio logs each such failure
    when the request is collected."""

    async def main():
        async with _client(tmp_path / "a", "deaf", call_timeout=0.5) as client:
            with pytest.raises(MCPError, match="did not answer tools/call"):
                await client.call("echo", {"text": BIG})
        async with _client(tmp_path / "b", "deaf") as client:
            call = asyncio.create_task(client.call("echo", {"text": BIG}))
            await asyncio.sleep(0.3)
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await call

    with caplog.at_level(logging.ERROR, logger="asyncio"):
        _go(main)
        gc.collect()
    assert "never retrieved" not in caplog.text


@pytest.mark.parametrize("end", ["timed out", "cancelled", "server killed"])
def test_a_request_failed_while_its_sending_waits_leaves_no_failure_unread(
    tmp_path, caplog, monkeypatch, end
):
    """The server's output ends while a call's sending waits, so the reader fails the call before the
    call waits on its answer. However the sending then ends, that failure is read: asyncio logs one
    that is not when the request is collected."""
    monkeypatch.setattr(mcp_client, "_GRACE", 0.2)

    async def main():
        timeout = 5.0 if end == "timed out" else None
        async with _client(tmp_path / "log", "hushed", call_timeout=timeout) as client:
            call = asyncio.create_task(client.call("echo", {"text": BIG}))
            await _until(lambda: any(w.done() for w in client._waiting.values()), 4.0)
            assert not call.done()  # failed by the reader, and still sending
            if end == "cancelled":
                call.cancel()
            elif end == "server killed":
                client.proc.stop(kill=True)
            with pytest.raises(asyncio.CancelledError if end == "cancelled" else MCPError):
                await call

    with caplog.at_level(logging.ERROR, logger="asyncio"):
        _go(main)
        gc.collect()
    assert "never retrieved" not in caplog.text


def test_a_server_that_stops_reading_while_it_asks_is_stopped_and_a_call_fails_at_once(tmp_path):
    """The server asks again and again and never reads the answers, so the pipe to it fills and
    an answer's sending waits, holding the reading. After a grace the server is stopped, and a call
    with no timeout of its own fails at once."""

    async def main():
        async with _client(tmp_path / "log", "deafpings") as client:
            await _until(lambda: client.proc.returncode is not None, 2.0 + 3.0)
            started = time.monotonic()
            with pytest.raises(MCPError, match="stopped reading its input, so it was stopped"):
                await asyncio.wait_for(client.call("echo", {"text": "x"}), 5)
            return time.monotonic() - started

    assert _go(main) < 0.5


def test_a_server_that_advertises_too_many_tools_is_refused(tmp_path):
    async def main():
        async with _client(tmp_path / "log", "many") as client:
            with pytest.raises(MCPError, match="advertised over 1024 tools"):
                await client.tools()

    _go(main)


def test_a_listing_whose_pages_hold_too_much_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(mcp_client, "_LISTED", 1_000_000)
    log = tmp_path / "log"

    async def main():
        async with _client(log, "wide") as client:
            with pytest.raises(MCPError, match="listed tools over 1000000 bytes"):
                await client.tools()

    _go(main)
    # refused at the size, long before the count: the tenth page of one tool each passes it
    assert sum(m.get("method") == "tools/list" for m in _log(log)) == 10


def test_a_listing_whose_cursors_hold_too_much_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(mcp_client, "_LISTED", 1_000_000)
    log = tmp_path / "log"

    async def main():
        async with _client(log, "widecursor") as client:
            with pytest.raises(MCPError, match="listed tools over 1000000 bytes"):
                await client.tools()

    _go(main)
    # empty pages, so only the cursors count: the tenth passes the bound
    assert sum(m.get("method") == "tools/list" for m in _log(log)) == 10


def test_a_server_is_spoken_to_only_in_a_revision_the_client_speaks(tmp_path):
    async def main():
        async with _client(tmp_path / "older", "older") as client:
            older = (client.server["protocolVersion"], await client.call("echo", {"text": "x"}))
        with pytest.raises(MCPError, match="'2099-01-01', which this client does not speak"):
            await _client(tmp_path / "future", "future").start()
        return older

    assert _go(main) == ("2024-11-05", "x")
    # the refused server heard initialize and nothing after it
    assert [m.get("method") for m in _log(tmp_path / "future")] == ["initialize"]


def test_a_burst_of_lines_already_read_lets_other_tasks_run_between_them():
    async def main():
        client = MCPClient("burst", sys.executable)
        stream = asyncio.StreamReader()
        stream.feed_data(b"not a message\n" * 5000)
        stream.feed_eof()
        ticks = 0

        async def tick():
            nonlocal ticks
            while True:
                ticks += 1
                await asyncio.sleep(0)

        ticker = asyncio.create_task(tick())
        await asyncio.sleep(0)
        before = ticks
        why = await client._receive(stream)
        during = ticks - before
        ticker.cancel()
        return why, during

    why, during = _go(main)
    assert why == "closed its output"
    # every line was in the buffer, so reading never suspended; the ticker ran between the lines
    assert during >= 4000


def test_answers_under_ids_the_client_never_gave_are_let_go(tmp_path):
    async def main():
        async with _client(tmp_path / "log", "oddids", call_timeout=10) as client:
            return [await client.call("echo", {"text": t}) for t in ("a", "b")]

    # a list or an object id, a float equal to the id and its string are none of them the answer
    assert _go(main) == ["a", "b"]


def test_a_fault_in_the_reader_fails_what_waits_and_what_follows(tmp_path):
    async def main():
        async with _client(tmp_path / "log", "asks") as client:

            async def broken(message):
                raise RuntimeError("cannot answer")

            client._answer = broken  # the server's request during the call meets a fault
            with pytest.raises(MCPError, match="could not be read: RuntimeError: cannot answer"):
                await asyncio.wait_for(client.call("slow", {}), 10)
            with pytest.raises(MCPError, match="could not be read"):
                await client.call("echo", {"text": "x"})

    _go(main)


def test_the_servers_own_requests_are_answered_and_stray_output_is_let_go(tmp_path):
    log = tmp_path / "log"

    async def main():
        async with _client(log, "ping") as client:
            await _until(lambda: sum("method" not in m for m in _log(log)) == 2)
            first = await client.call("echo", {"text": "x"})
        async with _client(tmp_path / "noisy", "noisy") as client:
            second = await client.call("echo", {"text": "y"})
        return first, second

    assert _go(main) == ("x", "y")
    answers = {m["id"]: m for m in _log(log) if "method" not in m}
    assert answers["s1"]["result"] == {}
    assert answers["s2"]["error"]["code"] == -32601


def test_a_server_that_cannot_be_started_says_so():
    async def main():
        with pytest.raises(MCPError, match="could not be started"):
            await MCPClient("gone", "/nonexistent/server").start()

    _go(main)
