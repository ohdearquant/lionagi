"""A Codex session that acts (lionagi ADR-0157 D6): the turn's tool server handed to the CLI on its
command line, read back by a fake `codex` that starts the server's bridge as the real one does, lists
the tools, calls one, and prints the events the real CLI prints for it."""

import asyncio
import json
import sys
import uuid
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import BaseModel

from lionagi.backends import codex as codex_mod
from lionagi.backends.codex import DISABLED, CodexError, CodexSession
from lionagi.runtime import Actor, Kind, Message, Profile, Run, RunRequest

# The fake reads each `-c key=value` as the CLI does, the value a TOML literal, and acts by the word in
# the file `mode` beside it: `act` calls the tool `note` through the server it was handed, `refuse`
# reports a call the CLI turned away before it reached the server, `intrude` reaches the server's
# socket with a wrong secret, `act-429` calls the tool and then fails the turn as a rate limit, and
# `429-once` fails its first attempt that way before reaching the server. Every attempt is numbered
# and writes down its configuration and the names in its environment.
FAKE = """import json, os, socket, subprocess, sys, tomllib
from pathlib import Path

here = Path(sys.argv[0]).parent
argv = sys.argv[1:]
if argv == ['--version']:
    print('codex-cli 0.156.1')
    sys.exit(0)
if argv[:2] == ['debug', 'models']:
    print(json.dumps({'models': [{'slug': 'gpt-6-luna'}]}))
    sys.exit(0)
config = {}
for i, a in enumerate(argv):
    if a == '-c':
        key, value = argv[i + 1].split('=', 1)
        config[key] = tomllib.loads('v = ' + value)['v']
if argv[-3:] == ['mcp', 'list', '--json']:  # the servers it was handed, as the file `machine` changes them
    listed = {}
    for key, value in config.items():
        if key.startswith('mcp_servers.'):
            _, server, what = key.split('.')
            listed.setdefault(server, {'type': 'stdio', 'command': None, 'args': [], 'env': None})
            if what in ('command', 'args', 'env'):
                listed[server][what] = value
    machine = json.loads((here / 'machine').read_text()) if (here / 'machine').exists() else {}
    rows = [{'name': k, 'enabled': True, 'transport': v} for k, v in listed.items()]
    for row in rows:
        row['enabled'] = machine.get('enabled', True)
        row['transport'].update(machine.get('transport', {}))
    rows += [{'name': k, 'enabled': True, 'transport': {}} for k in machine.get('more', [])]
    print(json.dumps(rows))
    sys.exit(0)
sys.stdin.read()
n = len(list(here.glob('attempt-*.json'))) + 1
(here / f'attempt-{n}.json').write_text(json.dumps({'argv': argv, 'config': config}))
(here / f'env-{n}.json').write_text(json.dumps(sorted(os.environ)))
mode = (here / 'mode').read_text().strip() if (here / 'mode').exists() else 'act'
servers = sorted({k.split('.')[1] for k in config if k.startswith('mcp_servers.')})
ev = lambda **e: print(json.dumps(e), flush=True)
ev(type='thread.started', thread_id='0199aaaa-0000-4000-8000-%012d' % n)
ev(type='turn.started')
usage = {'input_tokens': 100, 'cached_input_tokens': 0, 'output_tokens': 5}


def answer(text):
    ev(type='item.completed', item={'id': 'm', 'type': 'agent_message', 'text': text})
    ev(type='turn.completed', usage=usage)
    Path(argv[argv.index('-o') + 1]).write_text(text)
    if (here / 'rollout').exists() and os.environ.get('CODEX_HOME'):  # the session file, as the CLI keeps it
        day = Path(os.environ['CODEX_HOME'], 'sessions', '2026', '12', '21')
        day.mkdir(parents=True, exist_ok=True)
        thread = '0199aaaa-0000-4000-8000-%012d' % n
        (day / f'rollout-2026-12-21T00-00-00-{thread}.jsonl').write_text((here / 'rollout').read_text())
    sys.exit(0)


def rate_limited():
    ev(type='turn.failed', error={'message': 'unexpected status 429 Too Many Requests'})
    sys.exit(1)


if not servers:
    answer('chatted')
(name,) = servers
entry = {k: config[f'mcp_servers.{name}.{k}'] for k in ('command', 'args', 'env')}
if mode == '429-once' and n == 1:
    rate_limited()
if mode == 'refuse':
    ev(type='item.completed', item={
        'id': 'c', 'type': 'mcp_tool_call', 'server': name, 'tool': 'note',
        'arguments': {'text': 'hello'}, 'result': None, 'status': 'failed',
        'error': {'message': 'user cancelled MCP tool call'},
    })
    answer('answered without its tools')
if mode == 'intrude':
    s = socket.socket(socket.AF_UNIX)
    s.connect(entry['env']['LIONAGI_TOOLS_SOCKET'])
    hello = {'secret': 'not the secret', 'run': entry['env']['LIONAGI_TOOLS_RUN'],
             'turn': int(entry['env']['LIONAGI_TOOLS_TURN'])}
    s.sendall(json.dumps(hello).encode() + bytes([10]))
    s.recv(4096)
    s.close()
    answer('answered without its tools')
bridge = subprocess.Popen(
    [entry['command'], *entry['args']], env={**os.environ, **entry['env']},
    stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
)


def ask(ident, method, params):
    bridge.stdin.write(json.dumps({'jsonrpc': '2.0', 'id': ident, 'method': method, 'params': params}) + chr(10))
    bridge.stdin.flush()
    return json.loads(bridge.stdout.readline())


ask(1, 'initialize', {'protocolVersion': '2025-06-18', 'capabilities': {}, 'clientInfo': {'name': 'codex', 'version': '0'}})
tools = ask(2, 'tools/list', {})['result']['tools']
if mode == 'resources':  # the CLI's own resource tool, which the server declines
    declined = ask(9, 'resources/list', {})['error']
    ev(type='item.completed', item={
        'id': 'r', 'type': 'mcp_tool_call', 'server': name, 'tool': 'list_mcp_resources',
        'arguments': {}, 'result': None, 'status': 'failed',
        'error': {'message': 'resources/list failed: Mcp error: %d: %s' % (declined['code'], declined['message'])},
    })
ev(type='item.started', item={'id': 'c', 'type': 'mcp_tool_call', 'server': name, 'tool': 'note',
                               'arguments': {'text': 'hello'}, 'status': 'in_progress'})
called = ask(3, 'tools/call', {'name': 'note', 'arguments': {'text': 'hello'}})['result']
bridge.stdin.close()
bridge.wait(10)
secret = Path(entry['env']['LIONAGI_TOOLS_SECRET_FILE'])
(here / f'acted-{n}.json').write_text(json.dumps({
    'argv': argv, 'config': config, 'server': name, 'tools': [t['name'] for t in tools],
    'called': called, 'secret': secret.read_text(), 'secret_mode': secret.stat().st_mode & 0o777,
    'directory': str(secret.parent),
}))
ev(type='item.completed', item={
    'id': 'c', 'type': 'mcp_tool_call', 'server': name, 'tool': 'note',
    'arguments': {'text': 'hello'}, 'status': 'completed', 'error': None,
    'result': {'content': called['content'], 'structured_content': None},
})
if mode == 'act-429':
    rate_limited()
answer('done')
"""

SYSTEM = Message("system", "the profile")
IN0 = Message("user", "[in0] go", name="in0")
SYS1 = Message("system", "<system turn=1/4>", name="sys1")


@pytest.fixture(autouse=True)
def measured(monkeypatch):
    """The fake prints a release every case here takes as measured."""
    monkeypatch.setattr(codex_mod, "MEASURED", ("0.156.1",))


def _program(directory: Path, mode: str = "act") -> str:
    directory.mkdir(exist_ok=True)
    cli = directory / "codex"
    cli.write_text(f"#!{sys.executable}\n{FAKE}")
    cli.chmod(0o755)
    (directory / "mode").write_text(mode)
    return str(cli)


def _numbered(directory: Path, stem: str) -> list:
    found = sorted(directory.glob(f"{stem}-*.json"), key=lambda p: int(p.stem.split("-")[-1]))
    return [json.loads(p.read_text()) for p in found]


def _after(args: list[str], flag: str) -> str:
    return args[args.index(flag) + 1]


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
    """An actor with a note handler that counts its runs, two handlers whose tool names collide, and
    a live run at turn 1."""
    actor = Actor(f"acting-{uuid.uuid4().hex[:8]}")
    w = SimpleNamespace(actor=actor, ran=[])

    @actor.handler(Note, effect="pure")
    def note(req, ctx):
        w.ran.append(req.text)
        return f"noted {req.text}"

    @actor.handler(Taken)
    def taken(req, ctx):
        return "taken"

    @actor.handler(Dotted)
    def dotted(req, ctx):
        return "dotted"

    w.run = Run(actor, actor.check(Profile("p", specs=specs)), RunRequest())
    w.run.turn = 1
    actor.runs[w.run.id] = w.run
    return w


def _on(view: list[Message], run: str) -> list[Message]:
    return [replace(m, run=run) for m in view]


def _results(run: Run) -> list:
    return [e for e in run.record.entries if e.kind is Kind.RESULT]


def test_an_acting_session_runs_the_runs_handlers_through_the_turns_server_and_they_land_on_the_record(
    tmp_path,
):
    """Through the actor's own loop: the CLI is handed the turn's server on its command line with its
    tools approved and no approval asked, reaches it through the bridge, is offered the run's handlers
    and nothing else, and its call runs the handler once and lands on the run's record. The secret is
    a file only this user reads and never an argument, the CLI's own tools stay off, and the turn's
    directory is gone once the call has answered."""
    actor = Actor(f"acting-{uuid.uuid4().hex[:8]}")
    ran: list[str] = []

    @actor.handler(Note, effect="pure")
    def note(req, ctx):
        ran.append(req.text)
        return f"noted {req.text}"

    s = CodexSession(cli=_program(tmp_path), actor=actor)
    run = asyncio.run(
        actor.run(
            Profile("p", specs=frozenset({"note"})), RunRequest(inputs=("go",), max_turns=1), s
        )
    )
    (acted,) = _numbered(tmp_path, "acted")
    assert acted["tools"] == ["note"] and acted["server"] == "lionagi" and ran == ["hello"]
    assert acted["called"]["isError"] is False and "noted hello" in json.dumps(acted["called"])
    results = _results(run)
    assert len(results) == 1 and results[0].content.ok and results[0].content.value == "noted hello"
    argv, config = acted["argv"], acted["config"]
    assert config["mcp_servers.lionagi.default_tools_approval_mode"] == "approve"
    assert config["approval_policy"] == "never" and config["sandbox_mode"] == "read-only"
    assert "--ignore-user-config" in argv and argv[-1] == "-"
    assert set(DISABLED) <= {argv[i + 1] for i, a in enumerate(argv) if a == "--disable"}
    env = config["mcp_servers.lionagi.env"]
    assert "LIONAGI_TOOLS_SECRET" not in env and acted["secret_mode"] == 0o600
    assert len(bytes.fromhex(acted["secret"])) == 32 and acted["secret"] not in " ".join(argv)
    assert not Path(acted["directory"]).exists()
    call = s.calls[0]
    assert "error" not in call
    # one call, named once as it started and once as it completed, by its server and tool
    assert [n for n in call["notes"] if n.startswith("mcp_tool_call")] == [
        "mcp_tool_call started: lionagi.note",
        "mcp_tool_call completed: lionagi.note",
    ]


def test_a_call_the_cli_turned_away_before_it_reached_the_server_fails_the_turn(tmp_path):
    """The CLI can refuse a call to the server's tools itself (an approval nobody can give): the model
    then answers without them, so the turn fails as the backend's error with its envelope landed, and
    no handler ran."""
    w = _world()
    s = CodexSession(cli=_program(tmp_path, "refuse"), actor=w.actor)
    with pytest.raises(
        CodexError, match=r"codex refused 1 call\(s\) .*\(user cancelled MCP tool call\)"
    ):
        asyncio.run(s(_on([SYSTEM, IN0, SYS1], w.run.id)))
    assert "may not have reached its tools" in s.calls[0]["error"] and w.ran == []
    assert len(_numbered(tmp_path, "attempt")) == 1 and s.session_id is None


def test_a_resource_call_the_server_declined_is_no_refusal_and_the_turn_goes_on(tmp_path):
    """The CLI offers its model tools of its own that read the server's resources. The turn's server
    has none and declines the request, so the call fails with no result, as a refusal does; it is
    not one: nothing ran, the turn's own tool is called as asked, and the turn answers."""
    w = _world()
    s = CodexSession(cli=_program(tmp_path, "resources"), actor=w.actor)
    reply = asyncio.run(s(_on([SYSTEM, IN0, SYS1], w.run.id)))
    assert reply == "done" and w.ran == ["hello"]
    call = s.calls[0]
    assert "error" not in call
    assert [n for n in call["notes"] if n.startswith("mcp_tool_call")] == [
        "mcp_tool_call completed: lionagi.list_mcp_resources",
        "mcp_tool_call started: lionagi.note",
        "mcp_tool_call completed: lionagi.note",
    ]


def test_a_connection_the_turns_server_refused_fails_the_turn_with_its_envelope(tmp_path):
    """A connection that reached the turn's server and was refused may have been there before the
    CLI: the turn fails as the backend's error, its envelope landed, and nothing is tried again."""
    w = _world()
    s = CodexSession(cli=_program(tmp_path, "intrude"), actor=w.actor)
    with pytest.raises(
        CodexError,
        match=r"refused 1 connection\(s\) \(the secret presented is not this turn's\)",
    ):
        asyncio.run(s(_on([SYSTEM, IN0, SYS1], w.run.id)))
    assert "refused 1" in s.calls[0]["error"] and s.calls[0]["usage"]["output_tokens"] == 5
    assert len(_numbered(tmp_path, "attempt")) == 1 and w.ran == []


def test_an_attempt_whose_model_called_a_tool_is_never_tried_again(tmp_path):
    """A rate limit is a failure the session tries again, but not after the model called a tool: its
    handler has run and its result is on the record, so the call fails rather than run it twice."""
    w = _world()
    s = CodexSession(cli=_program(tmp_path, "act-429"), actor=w.actor)
    with pytest.raises(CodexError, match="429"):
        asyncio.run(s(_on([SYSTEM, IN0, SYS1], w.run.id)))
    assert len(_numbered(tmp_path, "attempt")) == 1 and w.ran == ["hello"]
    (row,) = _results(w.run)
    assert row.content.value == "noted hello" and s.calls[0]["attempts"] == 1
    # the failed turn printed no totals: what it used went unread, not nothing
    assert s.calls[0]["usage_unknown"] is True


def test_a_failure_before_any_tool_call_is_tried_again_on_a_server_of_its_own(
    tmp_path, monkeypatch
):
    """A rate limit before the model reached its tools is tried again, and the retry is handed a new
    server with its own secret; each attempt's directory is gone once the call has answered."""
    real = asyncio.sleep

    async def brief(_s, *a, **k):
        await real(0)

    monkeypatch.setattr(codex_mod.asyncio, "sleep", brief)
    w = _world()
    s = CodexSession(cli=_program(tmp_path, "429-once"), actor=w.actor)
    assert asyncio.run(s(_on([SYSTEM, IN0, SYS1], w.run.id))) == "done"
    first, second = _numbered(tmp_path, "attempt")
    files = [
        a["config"]["mcp_servers.lionagi.env"]["LIONAGI_TOOLS_SECRET_FILE"] for a in (first, second)
    ]
    assert files[0] != files[1] and not any(Path(f).parent.exists() for f in files)
    assert w.ran == ["hello"] and s.calls[0]["attempts"] == 2


def test_an_acting_session_refuses_a_call_it_cannot_offer_tools_for_before_anything_is_sent(
    tmp_path,
):
    """Before anything goes out: a run the actor does not hold live, a view that names no run, and
    handlers the server cannot offer under distinct names each end the call, with the CLI never
    started and nothing on `calls`."""
    w = _world(frozenset({"note", "note_s", "note.s"}))
    s = CodexSession(cli=_program(tmp_path), actor=w.actor)
    for view, why in (
        (_on([SYSTEM, IN0, SYS1], "gone"), "no live run 'gone'"),
        ([SYSTEM, IN0, SYS1], "no live run None"),
        (_on([SYSTEM, IN0, SYS1], w.run.id), "the turn's tools cannot be offered"),
    ):
        with pytest.raises(CodexError, match=why):
            asyncio.run(s(view))
    assert _numbered(tmp_path, "attempt") == [] and s.calls == [] and s.restarts == 0


@pytest.mark.parametrize(
    ("machine", "why"),
    [
        ({"more": ["wiki"]}, r"MCP server\(s\) 'wiki', so nothing was sent"),
        ({"enabled": False}, "does not list the turn's server 'lionagi' as it was handed over"),
        ({"transport": {"command": "other"}}, "as it was handed over"),
        ({"transport": {"args": ["other"]}}, "as it was handed over"),
        ({"transport": {"env": {"MORE": "a-server-secret"}}}, "as it was handed over"),
    ],
)
def test_a_turn_whose_server_would_not_be_alone_or_as_handed_over_is_not_sent(
    tmp_path, machine, why
):
    """Another configuration on the machine adds a server, puts the turn's out, or changes it: the call
    fails with no prompt sent, no handler run and the turn's server closed, and the session goes on
    once the machine is put right."""
    w = _world()
    s = CodexSession(cli=_program(tmp_path), actor=w.actor)
    (tmp_path / "machine").write_text(json.dumps(machine))
    with pytest.raises(CodexError, match=why) as e:
        asyncio.run(s(_on([SYSTEM, IN0, SYS1], w.run.id)))
    assert "a-server-secret" not in str(e.value)
    assert _numbered(tmp_path, "attempt") == [] and w.ran == []
    assert s.calls[0]["attempts"] == 0 and "usage_unknown" not in s.calls[0]
    (tmp_path / "machine").unlink()
    assert asyncio.run(s(_on([SYSTEM, IN0, SYS1], w.run.id))) == "done" and w.ran == ["hello"]


@pytest.mark.parametrize("name", ["", "tools.x", "a b", 'q"'])
def test_a_server_name_the_clis_configuration_key_cannot_hold_is_refused_at_construction(
    tmp_path, name
):
    with pytest.raises(CodexError, match="cannot name the server"):
        CodexSession(cli=_program(tmp_path), server=name)


def test_with_no_release_measured_every_release_is_refused_before_any_prompt(tmp_path, monkeypatch):
    monkeypatch.setattr(codex_mod, "MEASURED", ())
    s = CodexSession(cli=_program(tmp_path))
    with pytest.raises(CodexError, match=r"codex-cli 0\.156\.1 .*\(none yet\).*unmeasured=True"):
        asyncio.run(s([SYSTEM, IN0, SYS1]))
    assert _numbered(tmp_path, "attempt") == []


def test_an_acting_session_is_refused_a_release_nobody_has_measured(tmp_path, monkeypatch):
    """An unmeasured release is for nothing served: a session given an actor refuses every call on
    it before a tool server is built or a prompt goes out, and the call's envelope still lands. A
    session that only chats keeps the release."""
    monkeypatch.setattr(codex_mod, "MEASURED", ())
    built = []

    class Counted(codex_mod.ToolServer):
        def __init__(self, *a, **k):
            built.append(a)
            super().__init__(*a, **k)

    monkeypatch.setattr(codex_mod, "ToolServer", Counted)
    w = _world()
    s = CodexSession(cli=_program(tmp_path), actor=w.actor, unmeasured=True)
    with pytest.raises(CodexError, match=r"^codex-cli 0\.156\.1 .*nobody has measured$"):
        asyncio.run(s(_on([SYSTEM, IN0, SYS1], w.run.id)))
    assert built == [] and _numbered(tmp_path, "attempt") == [] and w.ran == []
    (call,) = s.calls
    assert call["attempts"] == 0 and call["error"].startswith("codex-cli 0.156.1 is not a release")
    assert call["notes"][0].startswith("codex-cli 0.156.1 is not a release")
    assert s.restarts == 0 and s.session_id is None
    chat = CodexSession(cli=_program(tmp_path), unmeasured=True)
    assert asyncio.run(chat([SYSTEM, IN0, SYS1])) == "chatted"
    assert chat.calls[0]["notes"][0].startswith("codex-cli 0.156.1 is not a release")


def test_the_environment_given_is_the_childs_whole_environment(tmp_path, monkeypatch):
    """`env` is all the CLI's child gets (ADR-0142): nothing of this process's environment rides
    along with it."""
    monkeypatch.setenv("LEAK_CANARY", "1")
    s = CodexSession(cli=_program(tmp_path), env={"GIVEN": "1"})
    assert asyncio.run(s([SYSTEM, IN0, SYS1])) == "chatted"
    (names,) = _numbered(tmp_path, "env")
    assert "GIVEN" in names and "LEAK_CANARY" not in names


def test_the_refusals_are_read_past_lines_of_a_shape_the_stream_does_not_carry():
    refused = {
        "type": "item.completed",
        "item": {
            "type": "mcp_tool_call",
            "status": "failed",
            "result": None,
            "server": "s",
            "tool": "note",
            "error": {"message": "turned away"},
        },
    }
    listed = {"type": "item.completed", "item": {**refused["item"], "tool": ["note"]}}
    lines = ["[1, 2]", "5", "[" * 100_000 + "]" * 100_000, json.dumps(listed), json.dumps(refused)]
    assert codex_mod._refused("\n".join(lines), "s", {"note"}) == ["turned away"]


def test_with_no_environment_given_the_child_gets_the_kept_names_and_no_provider_key(
    tmp_path, monkeypatch
):
    """A host that passes no `env`: the child is handed this process's home, user, path, shell,
    temporary directory, locale and time zone (lionagi ADR-0157 D6), and a provider key set here
    does not reach it."""
    from lionagi.backends import claude_code

    monkeypatch.setenv("OPENAI_API_KEY", "sk-of-the-host")
    monkeypatch.setenv("LEAK_CANARY", "1")
    s = CodexSession(cli=_program(tmp_path))
    assert asyncio.run(s([SYSTEM, IN0, SYS1])) == "chatted"
    (names,) = _numbered(tmp_path, "env")
    assert "OPENAI_API_KEY" not in names and "LEAK_CANARY" not in names and "PATH" in names
    assert {n for n in names if not n.startswith("__")} <= set(claude_code._ENV_KEPT)


def _home(directory: Path) -> str:
    directory.mkdir()
    (directory / "auth.json").write_text("{}")
    return str(directory)


def test_an_acting_turn_hands_back_the_prompt_of_its_last_request_never_the_turns_whole_input(
    tmp_path,
):
    """An acting turn makes a request per round of tool calls and `turn.completed` counts the
    input of all of them: here 100, of requests of 40 and 60. The prompt handed back is the last
    request's, as the thread's session file counts it; with no session file there is no such count
    and none is handed back."""
    rows = [
        {
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {
                    "last_token_usage": {"input_tokens": last},
                    "total_token_usage": {"input_tokens": total},
                },
            },
        }
        for last, total in ((40, 40), (60, 100))
    ]
    program = _program(tmp_path / "program")
    (tmp_path / "program" / "rollout").write_text("".join(json.dumps(r) + "\n" for r in rows))
    w = _world()
    s = CodexSession(cli=program, actor=w.actor, home=_home(tmp_path / "home"))
    reply = asyncio.run(s(_on([SYSTEM, IN0, SYS1], w.run.id)))
    assert reply == "done" and w.ran == ["hello"]
    assert s.calls[0]["usage"]["input_tokens"] == 100
    assert reply.prompt_tokens == s.calls[0]["prompt_tokens"] == 60
    bare = _world()
    s = CodexSession(cli=_program(tmp_path / "bare"), actor=bare.actor, home=_home(tmp_path / "h2"))
    reply = asyncio.run(s(_on([SYSTEM, IN0, SYS1], bare.run.id)))
    assert reply == "done" and reply.prompt_tokens is None and s.calls[0]["prompt_tokens"] is None
