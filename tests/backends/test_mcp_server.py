"""The MCP server through which a command-line agent reaches the run's handlers (lionagi ADR-0157 D6).

Each case opens one turn's server on a live run of a small actor, speaks MCP to it over its socket
as the bridge does, or through the bridge itself, and reads what landed on the run's record.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import stat
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import BaseModel

from lionagi.backends import mcp_server
from lionagi.backends.mcp_server import BRIDGE, PROTOCOL_VERSIONS, ToolServer, ToolServerError
from lionagi.runtime import Actor, Kind, Profile, Run, RunRequest


class Note(BaseModel):
    """Write a note down."""

    text: str


class Boom(BaseModel):
    """A tool that fails."""


class Guarded(BaseModel):
    """A tool the run may not use."""


class Slow(BaseModel):
    """A tool that waits until the test lets it finish."""

    key: str


class Dotted(BaseModel):
    """A tool whose spec name holds a dot."""

    __spec_name__ = "notes.add"
    text: str


ALL = ("note", "boom", "guarded", "slow", "notes.add")


def _world(specs: tuple[str, ...] = ALL) -> SimpleNamespace:
    """An actor with five handlers and a live run at turn 1 whose profile names *specs*."""
    actor = Actor(f"tools-{uuid.uuid4().hex[:8]}", privileges={"admin"})
    w = SimpleNamespace(actor=actor, entered=[], gates={})

    @actor.handler(Note, effect="pure")
    def note(req, ctx):
        return f"noted {req.text}"

    @actor.handler(Boom)
    def boom(req, ctx):
        raise RuntimeError("boom")

    @actor.handler(Guarded, requires={"admin"})
    def guarded(req, ctx):
        w.entered.append("guarded")
        return "ran"

    @actor.handler(Slow)
    async def slow(req, ctx):
        w.entered.append(req.key)
        await _gate(w, req.key).wait()
        return f"done {req.key}"

    @actor.handler(Dotted)
    def dotted(req, ctx):
        return {"added": req.text}

    w.run = Run(actor, actor.check(Profile("p", specs=frozenset(specs))), RunRequest())
    w.run.turn = 1
    actor.runs[w.run.id] = w.run
    return w


def _gate(w: SimpleNamespace, key: str) -> asyncio.Event:
    return w.gates.setdefault(key, asyncio.Event())


def _results(run: Run) -> list:
    return [e for e in run.record.entries if e.kind is Kind.RESULT]


async def _until(check, seconds: float = 5.0) -> None:
    for _ in range(int(seconds / 0.01)):
        if check():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("the condition never held")


def _go(main) -> Any:
    return asyncio.run(asyncio.wait_for(main(), 30))


class _Client:
    """A client of the server speaking as the bridge does: the hello line, then MCP."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.reader, self.writer = reader, writer

    @classmethod
    async def connect(cls, server: ToolServer, hello: Any = None, **change: Any):
        reader, writer = await asyncio.open_unix_connection(str(server.socket))
        if hello is None:
            secret = server.bridge()["env"]["LIONAGI_TOOLS_SECRET"]
            hello = {"secret": secret, "run": server.run, "turn": server.turn, **change}
        line = hello if isinstance(hello, bytes) else json.dumps(hello).encode() + b"\n"
        writer.write(line)
        await writer.drain()
        answer = await asyncio.wait_for(reader.readline(), 10)
        return cls(reader, writer), json.loads(answer)

    async def send(self, ident: Any, method: str, params: Any = None) -> None:
        message = {"jsonrpc": "2.0", "id": ident, "method": method}
        if params is not None:
            message["params"] = params
        await self.raw(json.dumps(message).encode() + b"\n")

    async def raw(self, data: bytes) -> None:
        self.writer.write(data)
        await self.writer.drain()

    async def read(self) -> dict:
        return json.loads(await asyncio.wait_for(self.reader.readline(), 10))

    async def ask(self, ident: Any, method: str, params: Any = None) -> dict:
        await self.send(ident, method, params)
        return await self.read()

    async def call(self, ident: Any, name: str, arguments: Any) -> dict:
        answer = await self.ask(ident, "tools/call", {"name": name, "arguments": arguments})
        return answer["result"]

    async def close(self) -> None:
        self.writer.close()
        with contextlib.suppress(ConnectionError):
            await self.writer.wait_closed()


def test_the_tools_offered_are_the_profiles_handlers_each_with_its_specs_schema():
    w = _world(specs=("note", "notes.add"))

    async def main():
        async with ToolServer(w.actor, w.run.id, 1) as server:
            client, hello = await _Client.connect(server)
            asked = {"capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}
            init = await client.ask(1, "initialize", {**asked, "protocolVersion": "2025-03-26"})
            other = await client.ask(2, "initialize", {**asked, "protocolVersion": "1999-01-01"})
            listed = await client.ask(3, "tools/list")
            await client.close()
            return hello, init, other, listed

    hello, init, other, listed = _go(main)
    assert hello == {"ok": True}
    assert init["result"]["protocolVersion"] == "2025-03-26"
    assert init["result"]["capabilities"] == {"tools": {"listChanged": False}}
    assert init["result"]["serverInfo"]["name"] == "lionagi"
    assert other["result"]["protocolVersion"] == PROTOCOL_VERSIONS[0]
    tools = {t["name"]: t for t in listed["result"]["tools"]}
    # the profile's handlers and no other; a dot, which a model's tool name may not hold, is `_`
    assert set(tools) == {"note", "notes_add"}
    assert tools["note"]["inputSchema"] == Note.model_json_schema()
    assert tools["notes_add"]["inputSchema"] == Dotted.model_json_schema()
    assert tools["note"]["description"] == "Write a note down."


def test_two_handlers_offered_under_one_tool_name_and_a_run_not_live_are_refused():
    class Clash(BaseModel):
        __spec_name__ = "notes_add"

    actor = Actor(f"clash-{uuid.uuid4().hex[:8]}")
    actor.handler(Dotted)(lambda req, ctx: None)
    actor.handler(Clash)(lambda req, ctx: None)
    run = Run(actor, actor.check(Profile("p")), RunRequest())
    actor.runs[run.id] = run
    with pytest.raises(ToolServerError, match="'notes_add' and 'notes.add'"):
        ToolServer(actor, run.id, 0)
    with pytest.raises(ToolServerError, match="no live run"):
        ToolServer(actor, "not-a-run", 0)


def test_each_call_lands_on_the_record_once_with_how_it_ended():
    w = _world()

    async def main():
        async with ToolServer(w.actor, w.run.id, 1) as server:
            client, _ = await _Client.connect(server)
            got = {
                "ok": await client.call(1, "note", {"text": "hi"}),
                "dotted": await client.call(2, "notes_add", {"text": "x"}),
                "unknown": await client.call(3, "nope", {}),
                "invalid": await client.call(4, "note", {"text": 3}),
                "privilege": await client.call(5, "guarded", {}),
                "raised": await client.call(6, "boom", None),
            }
            await client.close()
            return got

    got = _go(main)
    assert got["ok"] == {"content": [{"type": "text", "text": "noted hi"}], "isError": False}
    assert got["dotted"] == {
        "content": [{"type": "text", "text": '{"added": "x"}'}],
        "isError": False,
    }
    texts = {k: v["content"][0]["text"] for k, v in got.items() if v["isError"]}
    assert set(texts) == {"unknown", "invalid", "privilege", "raised"}
    assert texts["unknown"] == "unknown command 'nope'"
    assert texts["invalid"].startswith("invalid arguments: text:")
    assert texts["privilege"] == "guarded requires ['admin']"
    assert texts["raised"] == "RuntimeError: boom"
    rows = _results(w.run)
    assert [
        (e.content.spec, e.content.ok, e.content.reason, e.meta["execution"]) for e in rows
    ] == [
        ("note", True, None, "started"),
        ("notes.add", True, None, "started"),
        ("nope", False, "unknown", "not executed"),
        ("note", False, "invalid", "not executed"),
        ("guarded", False, "privilege", "not executed"),
        ("boom", False, "failed", "started"),
    ]
    assert w.entered == []  # the refused handler never ran
    assert rows[0].meta["request"] == {"text": "hi"} and rows[0].alias == "mcp_note"
    assert len({e.alias for e in rows}) == len(rows) and all(e.turn == 1 for e in rows)
    assert w.run.pending == {}


def test_a_result_is_json_that_any_client_can_read():
    w = _world()

    async def main():
        async with ToolServer(w.actor, w.run.id, 1) as server:
            client, _ = await _Client.connect(server)
            got = [
                await client.call(1, "note", {"text": "cut \ud83d"}),
                await client.call(2, "notes_add", {"text": "caf\u00e9"}),
            ]
            await client.close()
            return got

    assert [g["content"][0]["text"] for g in _go(main)] == [
        "noted cut \ufffd",
        '{"added": "caf\u00e9"}',
    ]


def test_calls_that_arrive_together_run_together_and_each_lands_once():
    w = _world()

    async def main():
        async with ToolServer(w.actor, w.run.id, 1) as server:
            client, _ = await _Client.connect(server)
            await client.send(1, "tools/call", {"name": "slow", "arguments": {"key": "a"}})
            await client.send(2, "tools/call", {"name": "slow", "arguments": {"key": "b"}})
            await _until(lambda: len(w.entered) == 2)  # both running before either is let go
            for key in ("a", "b"):
                _gate(w, key).set()
            answers = [await client.read(), await client.read()]
            await client.close()
            return {a["id"]: a["result"]["content"][0]["text"] for a in answers}

    assert _go(main) == {1: "done a", 2: "done b"}
    rows = _results(w.run)
    assert sorted(e.content.value for e in rows) == ["done a", "done b"]
    assert len({e.alias for e in rows}) == 2


def test_a_request_past_the_ones_in_flight_is_answered_with_an_error_and_never_runs(monkeypatch):
    """The client may have at most `_IN_FLIGHT` requests running: one past them is answered at once
    with an error and never runs, and once one of them has answered the next is taken."""
    monkeypatch.setattr(mcp_server, "_IN_FLIGHT", 2)
    w = _world()

    async def main():
        async with ToolServer(w.actor, w.run.id, 1) as server:
            client, _ = await _Client.connect(server)
            for ident, key in ((1, "a"), (2, "b"), (3, "c")):
                await client.send(ident, "tools/call", {"name": "slow", "arguments": {"key": key}})
            turned = await client.read()  # while the two running calls are still held
            await _until(lambda: len(w.entered) == 2)
            _gate(w, "a").set()
            done = await client.read()
            await client.send(4, "tools/call", {"name": "slow", "arguments": {"key": "d"}})
            await _until(lambda: len(w.entered) == 3)
            for key in ("b", "d"):
                _gate(w, key).set()
            rest = [await client.read(), await client.read()]
            await client.close()
            return turned, done, rest

    turned, done, rest = _go(main)
    assert turned["id"] == 3 and turned["error"]["code"] == -32000
    assert "2 requests are already running; this one was not run" in turned["error"]["message"]
    assert done["id"] == 1 and sorted(a["id"] for a in rest) == [2, 4]
    assert w.entered == ["a", "b", "d"]
    assert sorted(e.content.value for e in _results(w.run)) == ["done a", "done b", "done d"]


def test_a_call_whose_client_went_away_still_settles_and_lands_once():
    w = _world()

    async def main():
        async with ToolServer(w.actor, w.run.id, 1) as server:
            client, _ = await _Client.connect(server)
            await client.send(1, "tools/call", {"name": "slow", "arguments": {"key": "a"}})
            await _until(lambda: w.entered == ["a"])
            await client.close()
            _gate(w, "a").set()
            await _until(lambda: len(_results(w.run)) == 1)
            await asyncio.sleep(0.05)  # room for a second landing, which must not come

    _go(main)
    (row,) = _results(w.run)
    assert (row.content.ok, row.content.value, row.meta["execution"]) == (True, "done a", "started")


def test_the_turns_end_cancels_a_running_call_removes_the_directory_and_forgets_the_secret():
    w = _world()

    async def main():
        server = await ToolServer(w.actor, w.run.id, 1).start()
        client, _ = await _Client.connect(server)
        await client.send(1, "tools/call", {"name": "slow", "arguments": {"key": "a"}})
        await _until(lambda: w.entered == ["a"])
        await server.close()
        await server.close()  # a second close does nothing
        with pytest.raises(OSError):
            await asyncio.open_unix_connection(str(server.socket))
        with pytest.raises(ToolServerError):
            server.bridge()
        return server

    server = _go(main)
    (row,) = _results(w.run)
    assert (row.content.ok, row.content.reason, row.meta["execution"]) == (
        False,
        "cancelled",
        "completion unknown",
    )
    assert not server.directory.exists()
    assert w.run.pending == {}


def test_a_call_after_its_turn_ended_runs_nothing_and_lands_nothing():
    w = _world()

    async def main():
        async with ToolServer(w.actor, w.run.id, 1) as server:
            client, _ = await _Client.connect(server)
            w.run.turn = 2  # the run went on to its next turn
            got = await client.call(1, "note", {"text": "late"})
            await client.close()
            return got

    got = _go(main)
    assert got["isError"] is True and "has ended" in got["content"][0]["text"]
    assert _results(w.run) == []


def test_a_connection_without_this_turns_secret_run_and_turn_is_refused():
    w = _world()

    async def main():
        async with ToolServer(w.actor, w.run.id, 1) as server:
            right = server.bridge()["env"]["LIONAGI_TOOLS_SECRET"]
            run = server.run
            hellos = [
                b"hello\n",
                {"run": run, "turn": 1},
                {"secret": "0" * 64, "run": run, "turn": 1},
                {"secret": right[:-1], "run": run, "turn": 1},
                {"secret": right, "run": "another-run", "turn": 1},
                {"secret": right, "run": run, "turn": 2},
                {"secret": right, "run": run, "turn": True},
            ]
            answers, ends = [], []
            for hello in hellos:
                client, answer = await _Client.connect(server, hello)
                answers.append(answer)
                ends.append(await client.reader.read())  # the server closed it: nothing more
                await client.close()
            client, ok = await _Client.connect(server)  # the turn's own still connects after them
            noted = await client.call(1, "note", {"text": "in"})
            await client.close()
            return answers, ends, ok, noted, list(server.refused)

    answers, ends, ok, noted, refused = _go(main)
    assert len(refused) == 7
    assert refused[:5] == [
        "no secret was presented",
        "no secret was presented",
        "the secret presented is not this turn's",
        "the secret presented is not this turn's",
        "the connection is for run 'another-run' turn 1, not for this turn",
    ]
    assert refused[5].endswith("turn 2, not for this turn")
    assert refused[6].endswith("turn True, not for this turn")
    assert answers == [{"refused": why} for why in refused]
    assert ends == [b""] * len(answers)
    assert ok == {"ok": True} and noted["isError"] is False
    assert len(_results(w.run)) == 1


def test_a_hello_nested_past_the_parsers_depth_is_refused_and_the_turn_still_connects():
    w = _world()

    async def main():
        async with ToolServer(w.actor, w.run.id, 1) as server:
            client, answer = await _Client.connect(server, b"[" * 100_000 + b"\n")
            await client.close()
            client, ok = await _Client.connect(server)
            await client.close()
            return answer, ok

    assert _go(main) == ({"refused": "no secret was presented"}, {"ok": True})


def test_a_call_cancelled_from_the_actors_side_is_answered_and_lands_as_cancelled():
    w = _world()

    async def main():
        async with ToolServer(w.actor, w.run.id, 1) as server:
            client, _ = await _Client.connect(server)
            await client.send(1, "tools/call", {"name": "slow", "arguments": {"key": "a"}})
            await _until(lambda: w.entered == ["a"])
            w.run.pending["mcp_slow"].cancel()  # as a cancel of its alias does
            answer = await client.read()
            still = await client.call(2, "note", {"text": "after"})
            await client.close()
            return answer, still

    answer, still = _go(main)
    assert answer["id"] == 1 and answer["result"]["isError"] is True
    assert "cancelled" in answer["result"]["content"][0]["text"]
    assert still["content"][0]["text"] == "noted after"
    rows = _results(w.run)
    assert [(e.content.spec, e.content.reason) for e in rows] == [
        ("slow", "cancelled"),
        ("note", None),
    ]
    assert w.run.pending == {}


def _cancel_line(params: Any) -> bytes:
    return (
        json.dumps(
            {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": params}
        ).encode()
        + b"\n"
    )


@pytest.mark.parametrize("ident", [1, "one"])
def test_a_call_the_client_cancels_lands_as_cancelled_and_is_never_answered(ident):
    """`notifications/cancelled` naming a running request cancels its call, which lands as
    cancelled while the turn goes on; the client is sent no answer to it, so the next line it reads
    answers what it asked next. Both command-line agents name the request by its id and give a
    reason."""
    w = _world()

    async def main():
        async with ToolServer(w.actor, w.run.id, 1) as server:
            client, _ = await _Client.connect(server)
            await client.send(ident, "tools/call", {"name": "slow", "arguments": {"key": "a"}})
            await _until(lambda: w.entered == ["a"])
            await client.raw(_cancel_line({"requestId": ident, "reason": "user-cancel"}))
            await _until(lambda: len(_results(w.run)) == 1)  # landed before the turn's end
            after = await client.ask(2, "ping")
            await client.close()
            return after

    after = _go(main)
    assert after == {"jsonrpc": "2.0", "id": 2, "result": {}}
    (row,) = _results(w.run)
    assert (row.content.spec, row.content.ok, row.content.reason) == ("slow", False, "cancelled")
    assert w.run.pending == {}


def test_a_request_cancelled_before_it_starts_never_runs_and_is_never_answered():
    """A cancel the server reads in the same pass as its request, before the request's task has
    run: the handler never runs, nothing lands on the record, no answer is sent, and the id is free
    again."""
    w = _world()
    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "slow", "arguments": {"key": "a"}},
    }

    async def main():
        async with ToolServer(w.actor, w.run.id, 1) as server:
            client, _ = await _Client.connect(server)
            await client.raw(json.dumps(request).encode() + b"\n" + _cancel_line({"requestId": 1}))
            after = await client.ask(2, "ping")
            _gate(w, "b").set()
            again = await client.call(1, "slow", {"key": "b"})
            await client.close()
            return after, again

    after, again = _go(main)
    assert after == {"jsonrpc": "2.0", "id": 2, "result": {}}  # the next line answers the ping
    assert again["content"][0]["text"] == "done b" and w.entered == ["b"]
    (row,) = _results(w.run)
    assert row.content.ok and row.content.value == "done b"
    assert w.run.pending == {}


def test_a_cancel_that_names_no_running_request_changes_nothing():
    """An id of another type, one not running, one that is no id, and a cancel naming nothing all
    leave the running call alone, and none is answered."""
    w = _world()

    async def main():
        async with ToolServer(w.actor, w.run.id, 1) as server:
            client, _ = await _Client.connect(server)
            await client.send(1, "tools/call", {"name": "slow", "arguments": {"key": "a"}})
            await _until(lambda: w.entered == ["a"])
            for params in (
                {"requestId": "1"},
                {"requestId": 7},
                {"requestId": True},
                {"requestId": [1]},
                {},
                [1],
                None,
            ):
                await client.raw(_cancel_line(params))
            pinged = await client.ask(2, "ping")
            _gate(w, "a").set()
            done = await client.read()
            await client.close()
            return pinged, done

    pinged, done = _go(main)
    assert pinged["id"] == 2 and pinged["result"] == {}
    assert done["id"] == 1 and done["result"]["content"][0]["text"] == "done a"
    (row,) = _results(w.run)
    assert row.content.ok and row.content.value == "done a"


def test_a_request_whose_id_is_still_running_is_refused_and_never_runs():
    """Two requests running under one id could not be told apart by a cancel: the second is
    refused unrun, and the id is free again once the first has answered."""
    w = _world()

    async def main():
        async with ToolServer(w.actor, w.run.id, 1) as server:
            client, _ = await _Client.connect(server)
            await client.send(1, "tools/call", {"name": "slow", "arguments": {"key": "a"}})
            await _until(lambda: w.entered == ["a"])
            refused = await client.ask(1, "tools/call", {"name": "slow", "arguments": {"key": "b"}})
            _gate(w, "a").set()
            first = await client.read()
            _gate(w, "c").set()
            again = await client.call(1, "slow", {"key": "c"})
            await client.close()
            return refused, first, again

    refused, first, again = _go(main)
    assert refused["id"] == 1 and refused["error"]["code"] == -32600
    assert "still running" in refused["error"]["message"]
    assert first["result"]["content"][0]["text"] == "done a"
    assert again["content"][0]["text"] == "done c" and w.entered == ["a", "c"]


def test_one_client_per_turn_and_a_second_is_refused_while_the_first_is_served():
    w = _world()

    async def main():
        async with ToolServer(w.actor, w.run.id, 1) as server:
            first, ok = await _Client.connect(server)
            second, refused = await _Client.connect(server)
            await second.close()
            served = await first.call(1, "note", {"text": "still"})
            await first.close()
            third, after = await _Client.connect(server)  # one connection a turn, even once it left
            await third.close()
            return ok, refused, served, after

    ok, refused, served, after = _go(main)
    assert ok == {"ok": True}
    assert refused == after == {"refused": "another client is already connected"}
    assert served["content"][0]["text"] == "noted still"


def test_the_bridge_relays_mcp_between_the_program_and_the_server():
    w = _world()

    async def main():
        async with ToolServer(w.actor, w.run.id, 1) as server:
            config = json.loads(server.config.read_text())
            entry = config["mcpServers"]["lionagi"]
            proc = await asyncio.create_subprocess_exec(
                entry["command"],
                *entry["args"],
                env={**os.environ, **entry["env"]},
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            init = {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "t"},
            }
            for message in (
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": init},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "note", "arguments": {"text": "via"}},
                },
            ):
                proc.stdin.write(json.dumps(message).encode() + b"\n")
            await proc.stdin.drain()
            answers = [
                json.loads(await asyncio.wait_for(proc.stdout.readline(), 10)) for _ in range(2)
            ]
            proc.stdin.close()
            code = await asyncio.wait_for(proc.wait(), 10)
            err = await proc.stderr.read()
            return config, server.bridge(), {a["id"]: a["result"] for a in answers}, code, err

    config, entry, answers, code, err = _go(main)
    assert config == {"mcpServers": {"lionagi": entry}}
    assert answers[1]["serverInfo"]["name"] == "lionagi"
    assert answers[2]["content"][0]["text"] == "noted via"
    assert (code, err) == (0, b"")


async def _bridged(env: dict[str, str], *messages: dict) -> tuple[list[dict], int, bytes]:
    """The bridge started with `env` over this process's environment, sent `messages`: its answers
    to the requests among them, its exit code and what it wrote to standard error."""
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        str(BRIDGE),
        env={**os.environ, **env},
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    for message in messages:
        proc.stdin.write(json.dumps(message).encode() + b"\n")
    with contextlib.suppress(ConnectionError):  # one that refuses its settings may have ended
        await proc.stdin.drain()
    asked = sum(1 for m in messages if "id" in m)
    answers = []
    for _ in range(asked):
        line = await asyncio.wait_for(proc.stdout.readline(), 10)
        if not line:
            break
        answers.append(json.loads(line))
    proc.stdin.close()
    code = await asyncio.wait_for(proc.wait(), 10)
    return answers, code, await proc.stderr.read()


def test_a_bridge_handed_the_secrets_file_reads_the_secret_from_it_and_the_file_is_this_users():
    """For a program that takes its servers on its command line the entry names the file holding the
    secret, never the secret: the file is the user's alone, the bridge reaches the server by it, the
    call is counted, and the file goes with the turn's directory."""
    w = _world()

    async def main():
        async with ToolServer(w.actor, w.run.id, 1) as server:
            entry = server.bridge(secret_file=True)
            path = Path(entry["env"]["LIONAGI_TOOLS_SECRET_FILE"])
            seen = (stat.S_IMODE(os.stat(path).st_mode), path.read_text())
            init = {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "t"},
            }
            answers, code, err = await _bridged(
                entry["env"],
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": init},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "note", "arguments": {"text": "by file"}},
                },
            )
            plain = server.bridge()["env"]["LIONAGI_TOOLS_SECRET"]
            return entry, path, seen, plain, answers, code, err, server.called

    entry, path, (mode, secret), plain, answers, code, err, called = _go(main)
    assert "LIONAGI_TOOLS_SECRET" not in entry["env"] and plain not in json.dumps(entry)
    assert (
        mode == 0o600
        and secret == plain
        and path.parent == Path(entry["env"]["LIONAGI_TOOLS_SOCKET"]).parent
    )
    assert answers[1]["result"]["content"][0]["text"] == "noted by file"
    assert (code, err, called) == (0, b"", 1)
    assert not path.exists()


def test_a_bridge_whose_secrets_file_cannot_be_read_says_so_and_never_connects():
    w = _world()

    async def main():
        async with ToolServer(w.actor, w.run.id, 1) as server:
            env = {**server.bridge(secret_file=True)["env"]}
            env["LIONAGI_TOOLS_SECRET_FILE"] = str(server.directory / "no such file")
            _, code, err = await _bridged(env)
            return code, err, list(server.refused), server.called

    code, err, refused, called = _go(main)
    assert code == 2 and b"the secret cannot be read" in err
    assert refused == [] and called == 0


def test_a_server_not_yet_open_has_no_entry_to_hand_a_program():
    w = _world()
    server = ToolServer(w.actor, w.run.id, 1)
    for secret_file in (False, True):
        with pytest.raises(ToolServerError, match="not open"):
            server.bridge(secret_file=secret_file)


def test_the_program_started_after_another_caller_took_the_turn_is_refused_and_its_calls_stay():
    w = _world()

    async def main():
        async with ToolServer(w.actor, w.run.id, 1) as server:
            first, _ = await _Client.connect(server)  # a same-user process that connected first
            await first.call(1, "note", {"text": "first"})
            entry = server.bridge()
            proc = await asyncio.create_subprocess_exec(
                entry["command"],
                *entry["args"],
                env={**os.environ, **entry["env"]},
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            out, err = await asyncio.wait_for(proc.communicate(b""), 10)
            await first.close()
            return proc.returncode, out, err, list(server.refused)

    code, out, err, refused = _go(main)
    assert (code, out) == (1, b"")
    assert b"refused: another client is already connected" in err
    assert refused == ["another client is already connected"]
    (row,) = _results(w.run)  # the first caller's call is on the record
    assert row.content.value == "noted first"


def test_the_directory_and_configuration_are_this_users_alone_and_the_secret_is_never_an_argument():
    w = _world()

    async def main():
        async with (
            ToolServer(w.actor, w.run.id, 1) as server,
            ToolServer(w.actor, w.run.id, 1) as twin,
        ):
            modes = [
                stat.S_IMODE(os.stat(p).st_mode)
                for p in (server.directory, server.config, server.socket)
            ]
            return server, modes, server.bridge(), twin.bridge()

    server, modes, entry, twin = _go(main)
    assert modes == [0o700, 0o600, 0o600]
    secret = entry["env"]["LIONAGI_TOOLS_SECRET"]
    assert len(bytes.fromhex(secret)) == 32
    assert secret not in " ".join([entry["command"], *entry["args"]])
    assert twin["env"]["LIONAGI_TOOLS_SECRET"] != secret  # each turn mints its own
    assert not server.directory.exists()


def test_the_resource_requests_a_program_offers_its_model_are_refused_and_run_nothing():
    """A program can offer its model tools of its own that read a server's resources whenever it is
    given a server (Codex does). This server has none: each such request is answered as a method it
    does not serve, and nothing lands on the record."""
    w = _world()

    async def main():
        async with ToolServer(w.actor, w.run.id, 1) as server:
            client, _ = await _Client.connect(server)
            asked = {"capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}
            init = await client.ask(0, "initialize", {**asked, "protocolVersion": "2025-06-18"})
            got = [
                await client.ask(1, "resources/list", {}),
                await client.ask(2, "resources/templates/list", {}),
                await client.ask(3, "resources/read", {"uri": "lionagi://note"}),
            ]
            await client.close()
            return init, got

    init, got = _go(main)
    assert init["result"]["capabilities"] == {"tools": {"listChanged": False}}
    assert [(g["id"], g["error"]["code"], "result" in g) for g in got] == [
        (1, -32601, False),
        (2, -32601, False),
        (3, -32601, False),
    ]
    assert _results(w.run) == []


def test_messages_that_are_not_requests_it_serves_are_answered_with_their_error():
    w = _world()

    async def main():
        async with ToolServer(w.actor, w.run.id, 1) as server:
            client, _ = await _Client.connect(server)
            got = []
            await client.raw(b"{not json\n")
            got.append(await client.read())
            await client.raw(b"[" * 100_000 + b"\n")  # nested past the parser's depth
            got.append(await client.read())
            await client.raw(
                json.dumps({"jsonrpc": "1.0", "id": 5, "method": "ping"}).encode() + b"\n"
            )
            got.append(await client.read())
            got.append(await client.ask(6, "resources/list"))
            got.append(await client.ask(7, "tools/call", {"arguments": {}}))
            got.append(await client.ask(8, "tools/call", {"name": "note", "arguments": [1]}))
            # a notification is not answered: the next line read is the ping's
            await client.raw(
                json.dumps({"jsonrpc": "2.0", "method": "notifications/cancelled"}).encode() + b"\n"
            )
            got.append(await client.ask(9, "ping"))
            await client.close()
            return got

    got = _go(main)
    assert [(g["id"], g.get("error", {}).get("code")) for g in got] == [
        (None, -32700),
        (None, -32700),
        (5, -32600),
        (6, -32601),
        (7, -32602),
        (8, -32602),
        (9, None),
    ]
    assert got[-1]["result"] == {}
    assert _results(w.run) == []
