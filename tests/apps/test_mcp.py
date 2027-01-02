"""The MCP server over a project (ADR-0167 D4)."""

import asyncio
import json
import os
import signal
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from lionagi.project import Project
from lionagi_mcp.server import Server
from tests.apps.projects import project_at

ROOT = Path(__file__).parents[2]


class Client:
    def __init__(self, project):
        self.reader, self.came, self.last = asyncio.StreamReader(), {}, 0
        self.server = Server(project, self._take)
        self.task = asyncio.create_task(self.server.serve(self.reader))

    def _take(self, message):
        self.came.setdefault(message["id"], asyncio.Future()).set_result(message)

    def send(self, method, params=None, **more):
        message = {"jsonrpc": "2.0", "method": method, "params": params or {}} | more
        self.reader.feed_data(json.dumps(message).encode() + b"\n")

    def ask(self, method, **params):
        self.last += 1
        self.send(method, params, id=self.last)
        return self.came.setdefault(self.last, asyncio.Future())

    async def call(self, tool, **arguments):
        answer = await self.ask("tools/call", name=tool, arguments=arguments)
        (content,) = answer["result"]["content"]
        if answer["result"]["isError"]:
            return content["text"]
        return json.loads(content["text"])


@asynccontextmanager
async def connected(folder):
    with Project(project_at(folder)) as project:
        client = Client(project)
        try:
            yield client
        finally:
            client.reader.feed_eof()
            await client.task


async def test_a_client_learns_what_there_is_and_runs_it(tmp_path):
    async with connected(tmp_path) as client:
        hello = await client.ask("initialize", protocolVersion="2025-03-26")
        assert hello["result"]["protocolVersion"] == "2025-03-26"
        client.send("notifications/initialized")
        assert (await client.ask("ping"))["result"] == {}
        tools = (await client.ask("tools/list"))["result"]["tools"]
        assert [t["name"] for t in tools] == "profiles run flow result runs cancel".split()
        there = await client.call("profiles")
        assert there["profiles"]["plain"]["description"] == "says hi" and "f" in there["flows"]
        ran = await client.call("run", text="hi", profile="reader")
        assert (ran["outcome"], ran["output"]) == ("success", "It says hello.")
        flowed = await client.call("flow", name="f", variables={"topic": "t"})
        assert flowed["output"] == [{"r": 1}, {"r": 2}] and len(flowed["steps"]) == 3
        assert ran["id"] in {row["id"] for row in await client.call("runs")}
        assert (await client.call("result", id=ran["id"])) == ran


async def test_a_long_run_goes_on_past_its_wait_and_can_be_stopped(tmp_path):
    async with connected(tmp_path) as client:
        ran = await client.call("run", text="go", profile="slow", wait=0)
        assert ran["outcome"] is None
        assert (await client.ask("ping"))["result"] == {}
        assert (await client.call("result", id=ran["id"], wait=0.01))["outcome"] is None
        stopped = await client.call("cancel", id=ran["id"])
        assert stopped["outcome"] not in (None, "success")
        assert "under way" in await client.call("cancel", id=ran["id"])


async def test_a_call_the_client_gives_up_is_not_answered_and_its_run_goes_on(tmp_path):
    async with connected(tmp_path) as client:
        given_up = client.ask("tools/call", name="run", arguments={"text": "go", "profile": "slow"})
        while not client.server._running:
            await asyncio.sleep(0)
        assert client.last == 1
        client.send("notifications/cancelled", {"requestId": True})  # no id, though True == 1
        await client.ask("ping")
        assert 1 in client.server._requests
        client.send("notifications/cancelled", {"requestId": 1})
        (row,) = await client.call("runs")
        assert row["outcome"] is None and not given_up.done()


async def test_what_cannot_be_done_is_said(tmp_path):
    async with connected(tmp_path) as client:
        for tool, arguments, why in (
            ("run", {"text": "hi"}, "needs profile"),
            ("run", {"text": "hi", "profile": "gone"}, "gone"),
            ("run", {"text": 1, "profile": "plain"}, "text is 1"),
            ("run", {"text": "hi", "profile": "plain", "wait": True}, "wait is True"),
            ("run", {"text": "hi", "profile": "plain", "model": "x"}, "not model"),
            ("flow", {"name": "f", "variables": {"topic": 1}}, "variables"),
            ("flow", {"name": "g"}, "g"),
            ("result", {"id": "gone"}, "gone"),
        ):
            assert why in await client.call(tool, **arguments), (tool, arguments)
        failed = await client.call("run", text="hi", profile="none")
        assert failed["outcome"] not in (None, "success") and failed["error"]
        assert (await client.ask("resources/list"))["error"]["code"] == -32601
        assert (await client.ask("tools/call", name="gone"))["error"]["code"] == -32602
        unnamed = client.ask("tools/call", name=["run"])
        assert (await asyncio.wait_for(unnamed, 5))["error"]["code"] == -32602
        client.reader.feed_data(b'{"jsonrpc": "2.0", "id": "b", "result": {}}\n')  # not answered
        for line, ident, code in (
            (b"{\n", None, -32700),
            (b"[]\n", None, -32600),
            (b'{"jsonrpc": "2.0", "id": "a"}\n', "a", -32600),
            (b'{"jsonrpc": "2.0", "id": true, "method": "ping"}\n', None, -32600),
            (b'{"jsonrpc": "2.0", "id": null, "method": "ping"}\n', None, -32600),
        ):
            client.came.pop(ident, None)
            answer = client.came.setdefault(ident, asyncio.Future())
            client.reader.feed_data(line)
            assert (await answer)["error"]["code"] == code
        assert "b" not in client.came


async def test_what_runs_is_closed_when_the_client_leaves(tmp_path):
    with Project(project_at(tmp_path)) as project:
        client = Client(project)
        ran = await client.call("run", text="go", profile="slow", wait=0)
        client.reader.feed_eof()
        await client.task
        assert (await project.result(ran["id"]))["outcome"] is not None


@pytest.mark.parametrize("ending", ["eof", "sigterm"])
def test_the_process_writes_the_protocol_alone_and_closes_its_runs(tmp_path, ending):
    project_at(tmp_path)
    paths = [str(ROOT), str(ROOT / "apps/mcp")]
    server = subprocess.Popen(
        [sys.executable, "-m", "lionagi_mcp", "-C", str(tmp_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        env=os.environ | {"PYTHONPATH": os.pathsep.join(paths)},
    )
    arguments = {"text": "go", "profile": "slow", "wait": 0}
    call = {"name": "run", "arguments": arguments}
    message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call}
    server.stdin.write(json.dumps(message).encode() + b"\n")
    server.stdin.flush()
    answer = json.loads(server.stdout.readline())
    if ending == "sigterm":
        server.send_signal(signal.SIGTERM)
        server.wait(30)
    rest, _ = server.communicate(timeout=30)
    assert (server.returncode, rest) == (0, b"")
    ran = json.loads(answer["result"]["content"][0]["text"])
    with Project(tmp_path) as project:
        assert asyncio.run(project.result(ran["id"]))["outcome"] is not None
