"""A command-line agent whose only tools are another MCP server's (lionagi ADR-0147 D8, ADR-0157 D6).

The whole path, with a stand-in at each end: the server's tools are registered as an actor's handlers,
the agent's program is started for one turn and offered those handlers through the turn's own server,
and each call it makes goes through the actor to the first server and lands on the run's record.
"""

from __future__ import annotations

import asyncio
import json
import sys
import uuid
from pathlib import Path

import pytest

from lionagi.backends import claude_code
from lionagi.backends.claude_code import ClaudeCodeSession
from lionagi.backends.mcp_client import MCPClient, register
from lionagi.runtime import Actor, Kind, Profile, RunRequest
from lionagi.runtime.runstore import SqliteStore

SERVER = Path(__file__).with_name("mcp_fake_server.py")
RELEASE = "9.9.9"

# the agent's program: it starts the one server its configuration names, lists the tools, makes the
# calls the file `asks` beside it holds, in order, and writes down what it saw
AGENT = """import json, os, subprocess, sys
from pathlib import Path

here = Path(sys.argv[0]).parent
argv = sys.argv[1:]
if argv == ['--version']:
    print('9.9.9 (Claude Code)')
    sys.exit(0)
sys.stdin.read()
config = Path(argv[argv.index('--mcp-config') + 1]).read_text()
(entry,) = json.loads(config)['mcpServers'].values()
bridge = subprocess.Popen(
    [entry['command'], *entry['args']], env={**os.environ, **entry['env']},
    stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
)
n = 0


def ask(method, params):
    global n
    n += 1
    bridge.stdin.write(json.dumps({'jsonrpc': '2.0', 'id': n, 'method': method, 'params': params}) + chr(10))
    bridge.stdin.flush()
    return json.loads(bridge.stdout.readline())['result']


ask('initialize', {'protocolVersion': '2025-06-18', 'capabilities': {}, 'clientInfo': {'name': 'p', 'version': '0'}})
tools = [t['name'] for t in ask('tools/list', {})['tools']]
answers = [ask('tools/call', c) for c in json.loads((here / 'asks').read_text())]
bridge.stdin.close()
bridge.wait(10)
(here / 'saw.json').write_text(json.dumps({
    'tools': tools, 'answers': answers, 'config': config, 'argv': argv, 'env': dict(os.environ),
}))
print(json.dumps({
    'type': 'result', 'subtype': 'success', 'is_error': False, 'result': 'done', 'session_id': 's1',
    'total_cost_usd': 0.01, 'usage': {'input_tokens': 10, 'output_tokens': 1},
}))
"""


@pytest.fixture(autouse=True)
def measured(monkeypatch):
    monkeypatch.setattr(claude_code, "MEASURED", (RELEASE,))


def _turn(directory: Path, asks: list[dict], specs: frozenset[str] | None = None):
    """One run of one turn, its record in a file: what the program saw, the results read back from
    the file by a second store, the calls the server received, and the session."""
    cli = directory / "claude"
    cli.write_text(f"#!{sys.executable}\n{AGENT}")
    cli.chmod(0o755)
    (directory / "asks").write_text(json.dumps(asks))
    log = directory / "log"

    async def main():
        with SqliteStore(directory / "runs.db") as store:
            actor = Actor(f"agent-{uuid.uuid4().hex[:8]}", store=store)
            env = {"FAKE_LOG": str(log), "SERVER_LOGIN": "the-servers-own"}
            async with MCPClient("far", sys.executable, [str(SERVER)], env=env) as client:
                await register(actor, client)
                session = ClaudeCodeSession(cli=str(cli), actor=actor)
                profile = Profile("p") if specs is None else Profile("p", specs=specs)
                run = await actor.run(profile, RunRequest(inputs=("go",), max_turns=1), session)
        with SqliteStore(directory / "runs.db") as store:
            return session, await store.history(run.id)

    session, history = asyncio.run(asyncio.wait_for(main(), 60))
    saw = json.loads((directory / "saw.json").read_text())
    results = [e.content for e in history if e.kind is Kind.RESULT]
    received = [json.loads(line) for line in log.read_text().splitlines()]
    calls = [m["params"] for m in received if m.get("method") == "tools/call"]
    return saw, results, calls, session


def test_the_agents_calls_reach_the_server_and_are_read_back_from_the_stored_record(tmp_path):
    saw, results, calls, session = _turn(
        tmp_path,
        [
            {"name": "mcp__far__read_file", "arguments": {"path": "notes.txt"}},
            {"name": "mcp__far__echo", "arguments": {"text": "ab", "times": 2}},
        ],
    )
    assert "mcp__far__read_file" in saw["tools"] and "mcp__far__echo" in saw["tools"]
    assert [a["content"][0]["text"] for a in saw["answers"]] == ["read notes.txt", "abab"]
    assert [a["isError"] for a in saw["answers"]] == [False, False]
    # the server hears its own names and only the arguments given, each call once
    assert calls == [
        {"name": "read-file", "arguments": {"path": "notes.txt"}},
        {"name": "echo", "arguments": {"text": "ab", "times": 2}},
    ]
    assert [(r.spec, r.ok, r.value) for r in results] == [
        ("mcp__far__read_file", True, "read notes.txt"),
        ("mcp__far__echo", True, "abab"),
    ]
    assert len(session.calls) == 1 and "error" not in session.calls[0]


def test_the_agent_is_never_handed_what_the_server_was_started_with(tmp_path):
    """The server's login is in the server's environment alone: not in the program's, its
    configuration or its arguments."""
    saw, results, _, _ = _turn(tmp_path, [{"name": "mcp__far__env", "arguments": {}}])
    assert "SERVER_LOGIN" in results[0].value  # the server has it: the control
    assert "the-servers-own" not in results[0].value
    for handed in (json.dumps(saw["env"]), saw["config"], json.dumps(saw["argv"])):
        assert "SERVER_LOGIN" not in handed and "the-servers-own" not in handed


def test_a_tool_the_profile_leaves_out_is_not_offered_and_never_reaches_the_server(tmp_path):
    saw, results, calls, _ = _turn(
        tmp_path,
        [
            {"name": "mcp__far__env", "arguments": {}},
            {"name": "mcp__far__echo", "arguments": {"text": "a"}},
        ],
        frozenset({"mcp__far__echo"}),
    )
    assert saw["tools"] == ["mcp__far__echo"]
    assert [a["isError"] for a in saw["answers"]] == [True, False]
    assert calls == [{"name": "echo", "arguments": {"text": "a"}}]
    assert [r.ok for r in results] == [False, True]


@pytest.mark.parametrize(("tool", "said"), [("fail", "nope"), ("die", "far")])
def test_a_call_the_server_fails_or_dies_in_is_an_error_to_the_agent_and_on_the_record(
    tmp_path, tool, said
):
    """The turn goes on and answers: the failure is the call's, not the run's."""
    saw, results, calls, session = _turn(tmp_path, [{"name": f"mcp__far__{tool}", "arguments": {}}])
    (answer,), (result,) = saw["answers"], results
    assert answer["isError"] is True and said in answer["content"][0]["text"]
    assert result.ok is False and said in result.error
    assert calls == [{"name": tool, "arguments": {}}] and "error" not in session.calls[0]
