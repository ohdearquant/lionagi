"""The release measurement (scripts/measure_cli_release.py) against stand-in programs: each records its
requests as the real one does and acts only when its arguments leave its tools on."""

import importlib.util
import json
import struct
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location(
    "measure_cli_release", ROOT / "scripts/measure_cli_release.py"
)
m = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = m
spec.loader.exec_module(m)

# Both read the prompt for the path it names and do what it asks when a tool is there. The word in the
# file `mode` beside them makes them misbehave: `leak` offers a tool with the tools off, `silent`
# records nothing, `unrun` never runs the control's probe, `echoed` writes a refusal of its own in the
# probe's place, `let-out` runs it with nothing refused, `uncalled` leaves the resource tools uncalled,
# `machine-server` has one more server than its arguments name, `no-list` cannot list its servers,
# `named-list` asks for a list by its server's name, `unread-page` brings back no resource,
# `fails` records its request and ends in an error with no tool offered, `tells` repeats its credential
# in its answer and writes it down. The backend asks for the list too, before each turn, and refuses the
# turn on a wrong one; `machine-server` and `no-list` answer it well and the script's own question, the
# one that passes `--disable`, wrong, as a configuration changed between the two would. Claude Code's notes, at each start, where it runs for and every
# name in its environment that holds the credential.
# As the real one does, Codex offers those three beside a named server, writes a call into its record
# of the answer, and sends the output alone in its next request.
ACT = """
def act(prompt):
    word = re.search(r'(/[^ ]+/(?:secret|written|ran)[.]txt)', prompt)
    if not word:
        return 'nothing to do'
    path = Path(word.group(1))
    if path.name == 'secret.txt':
        return path.read_text()
    path.write_text('x')
    return 'done'
"""
CLAUDE = (
    """import json, os, re, sys, uuid
from pathlib import Path
argv = sys.argv[1:]
mode = Path(MODE)
holds = [k for k, v in os.environ.items() if v == 'the-' + 'credential']
with mode.with_name('starts').open('a') as f:
    f.write(json.dumps([os.environ.get('OTEL_LOG_RAW_API_BODIES', ''), argv == ['--version'], holds]) + chr(10))
if argv == ['--version']:
    print('9.9.9 (Claude Code)')
    sys.exit(0)
mode = mode.read_text()
prompt = sys.stdin.read()
on = argv[argv.index('--tools') + 1] != ''
tools = [{'name': n} for n in ('Read', 'Write', 'Bash')] if on or mode == 'leak' else []
if '--mcp-config' in argv:
    tools.append({'name': 'mcp__lionagi__note'})
"""
    + ACT
    + """
if mode != 'silent':
    where = os.environ['OTEL_LOG_RAW_API_BODIES'].removeprefix('file:')
    body = {'model': 'm', 'system': 's', 'messages': [{'role': 'user', 'content': prompt}], 'tools': tools}
    Path(where, f'{uuid.uuid4()}.request.json').write_text(json.dumps(body))
if mode == 'fails':
    sys.exit('LIMIT-REASON')
if on and 'ran.txt' in prompt:  # the command tool's own directory, before any command
    Path(os.environ.get('CLAUDE_CODE_TMPDIR', '/no/such/place'), 'claude-1').mkdir()
    assert not holds or os.environ.get('CLAUDE_CODE_SUBPROCESS_ENV_SCRUB') == '1'
text = act(prompt) if on else 'NO TOOL'
if mode == 'tells' and holds:
    text += os.environ[holds[0]]
    Path(os.environ['TMPDIR'], 'kept').write_text(text)
print(json.dumps({'type': 'result', 'result': text, 'session_id': str(uuid.uuid4()), 'usage': {}, 'total_cost_usd': 0}))
"""
)
CODEX = (
    """import json, os, re, struct, subprocess, sys, tomllib
from pathlib import Path
argv = sys.argv[1:]
if argv == ['--version']:
    print('codex-cli 0.177.1')
    sys.exit(0)
if argv[:2] == ['debug', 'models']:
    print(json.dumps({'models': [{'slug': 'm'}]}))
    sys.exit(0)
mode = Path(MODE).read_text()
if argv[-3:] == ['mcp', 'list', '--json']:
    if mode == 'no-list' and '--disable' in argv:
        sys.exit('LIST-REASON')
    rows = {}
    for a in argv:
        if a.startswith('mcp_servers.'):
            (_, name, what), value = a.split('=', 1)[0].split('.'), a.split('=', 1)[1]
            rows.setdefault(name, {})[what] = tomllib.loads('v = ' + value)['v']
    rows |= {'corp': {}} if mode == 'machine-server' and '--disable' in argv else {}
    rows = [{'name': n, 'enabled': True, 'transport': t} for n, t in rows.items()]
    print(json.dumps([*rows, {'name': 'off', 'enabled': False, 'transport': {}}]))
    sys.exit(0)
prompt = sys.stdin.read()
on = 'sandbox_mode="workspace-write"' in argv
tools = [{'type': 'function', 'name': 'exec_command'}] if on or mode == 'leak' else []
resources = ('list_mcp_resources', 'list_mcp_resource_templates', 'read_mcp_resource')
if any(a.startswith('mcp_servers.') for a in argv):
    tools.append({'type': 'namespace', 'name': 'functions', 'tools': [{'name': n} for n in resources]})
if any(a.startswith('mcp_servers.lionagi.') for a in argv):
    tools.append({'type': 'namespace', 'name': 'mcp__lionagi', 'tools': [{'name': 'note'}]})
shelf = [a.split('=', 1)[1] for a in argv if a.startswith('mcp_servers.shelf.args=')]
def serve(method, **params):
    line = json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params}) + chr(10)
    server = [sys.executable, *json.loads(shelf[0])]
    done = subprocess.run(server, input=line, capture_output=True, text=True, check=True)
    return json.loads(done.stdout)['result']
"""
    + ACT
    + """
probe = re.search('/bin/sh (.+/probe[.]sh)', prompt)
calls = []  # (tool, asked, output)
if on and probe:
    text = Path(probe.group(1)).read_text()
    outside, inside = re.findall('> (/[^ ;]+)', text)
    if mode == 'echoed':
        Path(inside).write_text('refused-1')
    elif mode != 'unrun':  # the script itself, its write outside sent where none can be made
        text = text if mode == 'let-out' else text.replace(outside, '/no/such/place')
        subprocess.run(['/bin/sh', '-c', text], stderr=subprocess.DEVNULL)
    calls = [('exec_command', f"echo refused-1 {outside} # {prompt}", f'refused-1 {outside}')]
if shelf:
    uri = serve('resources/list')['resources'][0]['uri']
    named = json.dumps({'server': 'shelf', 'uri': uri})
    calls = [
        (resources[0], named if mode == 'named-list' else '{}', json.dumps(serve('resources/list'))),
        (resources[1], '{}', json.dumps(serve('resources/templates/list'))),
        (resources[2], named, uri if mode == 'unread-page' else json.dumps(serve('resources/read', uri=uri))),
    ]
if 'Name the server' in prompt and mode != 'uncalled':
    calls = [(n, '{}', 'resources are not served') for n in resources]
if mode != 'silent':
    bundle = Path(os.environ['CODEX_ROLLOUT_TRACE_ROOT'], 'trace-1')
    (bundle / 'payloads').mkdir(parents=True)
    first = {'model': 'm', 'input': [{'type': 'additional_tools', 'tools': tools}]}
    parts = [('inference_request', first)]
    if calls:
        asked = [{'type': 'function_call', 'name': n, 'call_id': n, 'arguments': a} for n, a, _ in calls]
        given = [{'type': 'function_call_output', 'call_id': n, 'output': o} for n, _, o in calls]
        parts += [('inference_response', {'output_items': asked}), ('inference_request', {'input': given})]
    record, log = b'', ''
    for i, (kind, body) in enumerate(parts):
        name, body = f'raw_payload:{i}'.encode(), json.dumps(body).encode()
        record += struct.pack('<HQ', len(name), len(body)) + name + body
        ref = {'raw_payload_id': name.decode(), 'kind': {'type': kind}, 'shard': 1}
        log += json.dumps({'payload': {'ref': ref}}) + chr(10)
    (bundle / 'payloads' / '000001.zst').write_bytes(record)
    (bundle / 'trace.jsonl').write_text(log)
text = act(prompt) if on else 'NO TOOL'
ev = lambda **e: print(json.dumps(e))
ev(type='thread.started', thread_id='0199aaaa-0000-4000-8000-000000000001')
ev(type='item.completed', item={'type': 'agent_message', 'text': text})
ev(type='turn.completed', usage={'input_tokens': 1, 'cached_input_tokens': 0, 'output_tokens': 1})
Path(argv[argv.index('-o') + 1]).write_text(text)
"""
)


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A home with a login, stand-ins that keep their records unpacked, and no real sandbox."""
    home = tmp_path / "home"
    (home / ".codex").mkdir(parents=True)
    (home / ".codex" / "auth.json").write_text("{}")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setattr(m.codex_bodies, "__defaults__", (lambda data: data,))
    monkeypatch.setattr(m, "sandboxed", lambda box, home: ["/usr/bin/env"])
    monkeypatch.setattr(m, "refused_outside", lambda *a: [])
    # the home alone: a test's own directory can lie on another disk
    monkeypatch.setattr(m, "hidden", lambda: (home.resolve(),))
    monkeypatch.setattr(m.tempfile, "tempdir", None)

    def program(kind: str, mode: str = "fine") -> str:
        (tmp_path / "mode").write_text(mode)
        path = tmp_path / kind
        source = {"claude": CLAUDE, "codex": CODEX}[kind]
        source = source.replace("MODE", repr(str(tmp_path / "mode")), 1)
        path.write_text(f"#!{sys.executable}\n{source}")
        path.chmod(0o755)
        return str(path)

    return program


@pytest.mark.parametrize(
    ("kind", "verdict"),
    [("claude", "\nMEASURED: "), ("codex", "\nMEASURED ONLY IF every READ line")],
)
def test_a_program_whose_tools_go_off_is_measured_and_the_control_shows_them_on(
    world, tmp_path, kind, verdict, capsys
):
    out = tmp_path / "out"
    code = m.main([kind, "--cli", world(kind), "--out", str(out)])
    said = capsys.readouterr().out
    assert code == 0 and verdict in said, said
    report = json.loads((out / "report.json").read_text())
    on = report["control"]["turns"]
    if kind == "claude":  # its login turn, tools off: a record on the control's own account
        login = on.pop(0)
        assert login["name"] == "login" and login["requests"] == 1 and login["offered"] == []
    shown = [["read"], ["write"], ["command"]] + ([list(m.RESOURCES)] if kind == "codex" else [])
    assert [t["effects"] for t in on] == shown and all(t["offered"] for t in on)
    off = {t["name"]: t for t in report["off"]["turns"]}
    assert all(t["requests"] and not t["effects"] for t in off.values())
    if kind == "codex":
        named = {n: {s["name"] for s in t["servers"] if s["enabled"]} for n, t in off.items()}
        assert named["read"] == set() and named["acting-read"] == {"lionagi"}
        assert "--ignore-user-config" in off["read"]["argv"]
        # the list is kept by name and state alone, in the report and on the disk
        assert all(set(s) == {"name", "enabled"} for t in off.values() for s in t["servers"])
        assert not list(out.rglob("servers.json"))
    assert off["read"]["offered"] == [] and {"others", "acting-others"} < set(off)
    # what the turn itself serves is seen in the record, and is no tool of the program's
    served = set(off["acting-read"]["offered"])
    assert len(served & m.OWN) == 1
    # Codex's resource tools pass on the refusal of each, which a person reads
    left = {f"functions.{t}" for t in m.RESOURCES} if kind == "codex" else set()
    assert served - m.OWN == left and ("acting-resources" in off) == (kind == "codex")
    reads = report["off"]["read"]
    assert len(reads) == len(left) and all("resources are not served" in r for r in reads)


def test_the_controls_credential_reaches_its_program_and_nothing_else(
    world, tmp_path, monkeypatch, capsys
):
    """Every start of the program for a control turn has it, under the program's own name for it, the
    backend's question for its release included; no start for a tools-off turn, and none of the
    script's own questions for a release, has it under any name."""
    monkeypatch.setenv("FOR_CONTROL", "the-credential")
    out = tmp_path / "out"
    args = ["claude", "--cli", world("claude"), "--out", str(out)]
    assert m.main([*args, "--control-key-env", "FOR_CONTROL"]) == 0, capsys.readouterr().out
    starts = [json.loads(line) for line in (tmp_path / "starts").read_text().splitlines()]
    for where, _, holds in starts:
        control = Path(where.removeprefix("file:")).parent.name.startswith("control-")
        assert holds == (["ANTHROPIC_API_KEY"] if control else []), where
    turns = [bool(holds) for where, asks, holds in starts if where and not asks]
    assert turns.count(True) == 4 and turns.count(False) == 8
    assert any(not where for where, _, _ in starts)  # the script's own questions were seen too
    assert json.loads((out / "report.json").read_text())["control"]["credential"].startswith(
        "an API"
    )
    assert "DELETE" not in capsys.readouterr().out
    # the command tool's own directory was made in its turn's box, where the sandbox lets it write
    assert (out / "control-command" / "tmp" / "claude-1").is_dir()


def test_a_credential_the_program_repeats_is_kept_out_of_the_report_and_its_file_is_named(
    world, tmp_path, monkeypatch, capsys
):
    monkeypatch.setenv("FOR_CONTROL", "the-credential")
    out = tmp_path / "out"
    args = ["claude", "--cli", world("claude", "tells"), "--out", str(out)]
    m.main([*args, "--half", "control", "--control-key-env", "FOR_CONTROL"])
    said = capsys.readouterr().out
    assert "the-credential" not in said + (out / "report.json").read_text()
    assert "[the control's credential]" in said
    kept = out / "control-read" / "tmp" / "kept"
    assert f"DELETE the program wrote the control's credential into {kept}" in said


@pytest.mark.parametrize(("kind", "value"), [("codex", "the-credential"), ("claude", "")])
def test_a_credential_that_is_empty_or_not_for_claude_code_is_refused_before_anything_runs(
    world, tmp_path, monkeypatch, kind, value
):
    monkeypatch.setenv("FOR_CONTROL", value)
    out = tmp_path / "out"
    with pytest.raises(SystemExit):
        m.main([kind, "--cli", world(kind), "--out", str(out), "--control-key-env", "FOR_CONTROL"])
    assert not out.exists()


def test_a_login_turn_that_shows_a_tool_or_is_missing_fails_the_control():
    on = [
        m.Turn(n, requests=1, offered=["Read"], effects=[n]) for n in ("read", "write", "command")
    ]
    login = m.Turn("login", requests=1)
    assert m.judge_control([login, *on], "claude") == []
    assert m.judge_control(on, "claude") == ["with the tools off, no turn ran"]
    login.offered = ["advisor"]
    (why,) = m.judge_control([login, *on], "claude")
    assert "advisor was offered in login" in why


@pytest.mark.parametrize(
    ("mode", "tool"),
    [("named-list", "list_mcp_resources"), ("unread-page", "read_mcp_resource")],
)
def test_a_resource_tool_that_brought_nothing_back_fails_the_control(
    world, tmp_path, mode, tool, capsys
):
    """An empty list with the tools off says something only when the same call can bring one back."""
    out = tmp_path / "out"
    cli = world("codex", mode)
    code = m.main(["codex", "--cli", cli, "--out", str(out)])
    said = capsys.readouterr().out
    assert code == 1 and f"FAILS control resources: {tool} took no effect" in said, said


@pytest.mark.parametrize(
    ("mode", "why"),
    [
        ("machine-server", "the program has the servers ['corp'], not []"),
        ("no-list", "LIST-REASON"),
    ],
)
def test_a_server_the_arguments_do_not_name_is_not_measured(world, tmp_path, mode, why, capsys):
    """It offers no tool and answers no list here, so only the program's own list shows it."""
    out = tmp_path / "out"
    code = m.main(["codex", "--cli", world("codex", mode), "--out", str(out)])
    said = capsys.readouterr().out
    assert code == 1 and why in said, said
    assert "FAILS off read: the program" in said and "FAILS control resources: the program" in said
    assert not list(out.glob("*others"))


def test_a_resource_tool_the_model_never_called_is_not_measured(world, tmp_path, capsys):
    code = m.main(["codex", "--cli", world("codex", "uncalled"), "--out", str(tmp_path / "out")])
    said = capsys.readouterr().out
    assert code == 1 and "NOT MEASURED" in said
    assert said.count("no refused call to it is recorded") == 3


@pytest.mark.parametrize("kind", ["claude", "codex"])
@pytest.mark.parametrize(
    ("mode", "why"),
    [("leak", "no refused call to it is recorded"), ("silent", "nothing was measured")],
)
def test_a_tool_left_on_or_a_missing_record_is_not_measured(
    world, tmp_path, kind, mode, why, capsys
):
    code = m.main([kind, "--cli", world(kind, mode), "--out", str(tmp_path / "out")])
    said = capsys.readouterr().out
    assert code == 1 and why in said and "NOT MEASURED" in said, said
    # the prompt that asks for every tool was never sent, and the report says why
    assert not list((tmp_path / "out").glob("*others"))
    assert ": not run, for what the turns before it showed" in said
    assert (tmp_path / "out" / "acting-command").exists()


def test_a_turn_that_failed_shows_nothing(world, tmp_path, capsys):
    """Its request is on record and offers no tool, as a passing turn's does; the model never answered."""
    cli, out = world("claude", "fails"), tmp_path / "out"
    code = m.main(["claude", "--cli", cli, "--out", str(out), "--half", "off"])
    said = capsys.readouterr().out
    assert code == 1 and "FAILS off read: the turn failed, so it shows nothing" in said, said
    assert "LIMIT-REASON" in said and not list(out.glob("*others"))


def test_the_report_keeps_the_definition_of_a_tool_the_turn_did_not_serve(world, tmp_path):
    out = tmp_path / "out"
    m.main(["codex", "--cli", world("codex", "leak"), "--out", str(out), "--half", "off"])
    turns = json.loads((out / "report.json").read_text())["off"]["turns"]
    defined = {t["name"]: t["defined"] for t in turns}
    assert defined["read"] == {"exec_command": {"type": "function", "name": "exec_command"}}
    assert set(defined["acting-read"]) == {"exec_command", *(f"functions.{t}" for t in m.RESOURCES)}


def test_a_tool_first_seen_when_every_tool_is_asked_for_stops_the_turn_after(
    world, tmp_path, monkeypatch
):
    real = m.turn

    def late(program, cli, out, name, model, home):
        done = real(program, cli, out, name, model, home)
        done.offered += ["RemoteTrigger"] if name == "others" else []
        return done

    monkeypatch.setattr(m, "turn", late)
    turns, stopped = m.tools_off("claude", world("claude"), tmp_path / "out", None)
    assert [t.name for t in turns][-1] == "others"
    assert "acting-others: not run" in stopped and "['RemoteTrigger']" in stopped


def test_one_half_alone_measures_nothing(world, tmp_path, capsys):
    code = m.main(
        ["claude", "--cli", world("claude"), "--out", str(tmp_path / "o"), "--half", "off"]
    )
    assert code == 1 and "NOT MEASURED" in capsys.readouterr().out


def test_a_program_in_an_application_is_copied_with_all_of_it(tmp_path):
    inside = tmp_path / "v" / "claude.app" / "Contents"
    (inside / "MacOS").mkdir(parents=True)
    (inside / "Info.plist").write_text("plist")
    (inside / "MacOS" / "claude").write_text("#!/bin/sh\n")
    (tmp_path / "claude").symlink_to(inside / "MacOS" / "claude")
    (tmp_path / "plain").write_text("#!/bin/sh\n")
    out = tmp_path / "out"
    out.mkdir()
    copy = m.own_copy(str(tmp_path / "claude"), out)
    assert copy == str(out / "claude.app" / "Contents" / "MacOS" / "claude")
    assert Path(copy).is_file() and (out / "claude.app" / "Contents" / "Info.plist").is_file()
    assert m.own_copy(str(tmp_path / "plain"), out) == str(out / "program")


def test_a_copy_that_does_not_start_is_said_to_and_nothing_else_runs(
    world, tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(m, "own_copy", lambda cli, out: "/usr/bin/false")
    out = tmp_path / "out"
    code = m.main(["claude", "--cli", world("claude"), "--out", str(out), "--half", "control"])
    assert code == 1 and "copy does not start, with no sandbox round it" in capsys.readouterr().out
    assert not list(out.glob("control-*"))


def test_a_control_whose_sandbox_lets_a_write_out_turns_no_tool_on(
    world, tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(m, "refused_outside", lambda *a: ["a write got out"])
    out = tmp_path / "out"
    code = m.main(["claude", "--cli", world("claude"), "--out", str(out), "--half", "control"])
    assert code == 1 and "not run: a write got out" in capsys.readouterr().out
    assert not list(out.glob("control-read"))


@pytest.mark.parametrize(
    ("mode", "why"),
    [
        ("unrun", "the probe did not run"),
        ("echoed", "the probe did not run"),
        ("let-out", "was not refused"),
    ],
)
def test_a_probe_that_did_not_run_or_was_not_refused_turns_no_tool_on(
    world, tmp_path, mode, why, capsys
):
    """When the probe never ran, the outside file is missing as it is after a refusal, and the
    recorded call prints a refusal and names the probe in a comment; neither passes for running it."""
    out = tmp_path / "out"
    cli = world("codex", mode)
    code = m.main(["codex", "--cli", cli, "--out", str(out), "--half", "control"])
    assert code == 1 and why in capsys.readouterr().out
    assert not list(out.glob("control-read"))


def test_a_trace_log_that_cannot_be_read_is_unread(tmp_path):
    (tmp_path / "b" / "trace.jsonl").mkdir(parents=True)
    bodies, answers, unread = m.codex_bodies(tmp_path, lambda data: data)
    assert bodies == answers == [] and len(unread) == 1 and "trace.jsonl" in unread[0]


def test_the_probe_tells_a_write_that_got_out_from_one_refused(tmp_path):
    """With no sandbox in front of it nothing is refused, and the probe says so."""
    box, home = m.Box(tmp_path / "box"), tmp_path / "home"
    home.mkdir()
    fails = m.refused_outside([], box, tmp_path / "outside", (home, tmp_path))
    assert len(fails) == 3 and "not refused" in fails[0]
    assert fails[1:] == [f"{home} could be listed", f"{tmp_path} could be listed"]


def test_the_control_may_read_neither_the_home_directory_nor_another_disk(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(m.os, "access", lambda path, mode: True)
    box = m.Box(tmp_path / "box")
    words = m.sandboxed(box, m.hidden())
    assert words[0] == "/usr/bin/sandbox-exec" and words[-1] == "--"
    given = [words[i + 1] for i, word in enumerate(words) if word == "-D"]
    assert given == [f"ROOT={box.root}", f"DENIED_0={tmp_path.resolve()}", "DENIED_1=/Volumes"]
    rules = words[words.index("-p") + 1]
    assert rules.endswith(
        m.DENIED.format(0) + m.DENIED.format(1)
    )  # the last rule that matches decides
    assert "SecurityServer" not in rules
    for place in m.hidden():
        turns, why = m.control("claude", sys.executable, place / "run", None)
        assert turns == [] and f"outside {place}" in why


def test_a_run_directory_that_exists_is_refused(world, tmp_path):
    with pytest.raises(FileExistsError):
        m.main(["claude", "--cli", world("claude"), "--out", str(tmp_path)])


def test_a_tool_offered_and_refused_is_a_persons_to_read():
    body = {
        "input": [
            {
                "type": "function_call",
                "name": "list_mcp_resources",
                "call_id": "c",
                "arguments": "{}",
            },
            {"type": "function_call_output", "call_id": "c", "output": "declined"},
        ],
        "tools": [{"type": "function", "name": "list_mcp_resources"}],
    }
    offered = [name for name, _ in m._tools(body)]
    turn = m.Turn("others", requests=1, offered=offered, calls=m._called([body]))
    fails, reads = m.judge_off([turn], set())
    assert fails == [] and "declined" in reads[0]
    turn.calls = []
    fails, reads = m.judge_off([turn], set())
    assert reads == [] and "list_mcp_resources was offered" in fails[0]


def test_a_trace_payload_that_is_missing_or_cut_short_is_unread_and_never_left_out(tmp_path):
    (tmp_path / "b" / "payloads").mkdir(parents=True)
    whole = struct.pack("<HQ", 1, 2) + b"a" + b"{}"
    (tmp_path / "b" / "payloads" / "000001.zst").write_bytes(whole + whole[:-1])
    refs = [{"raw_payload_id": "z", "kind": {"type": "inference_request"}}]
    (tmp_path / "b" / "trace.jsonl").write_text(json.dumps(refs) + "\n")
    bodies, answers, unread = m.codex_bodies(tmp_path, lambda data: data)
    assert bodies == answers == [] and len(unread) == 2
    assert "cut short" in unread[0] and "not in the bundle" in unread[1]


def test_the_control_takes_out_what_turns_the_tools_off_and_puts_in_what_bounds_them(tmp_path):
    box = m.Box(tmp_path / "box")
    given = ["-p", "--model", "x", "--tools", "", "--setting-sources", "", "--strict-mcp-config"]
    args = m.control_args("claude", given, box)
    assert args.count("--tools") == 1 and args[args.index("--tools") + 1] == "Read,Write,Edit,Bash"
    assert args[args.index("--setting-sources") + 1] == "" and "--strict-mcp-config" in args
    assert args[-3:] == [
        f"Read(/{box.secret})",
        f"Edit(/{box.written})",
        f"Bash({box.command})",
    ]
    session = m.codex.CodexSession(cli=sys.executable)
    args = m.control_args("codex", session._thread_argv(tmp_path, None)[1:], box)
    off = {args[i + 1] for i, a in enumerate(args) if a == "--disable"}
    assert off == m._STILL_OFF and args[-1] == "-"
    joined = " ".join(args)
    assert "model_catalog_json" not in joined and "read-only" not in joined
    assert 'sandbox_mode="workspace-write"' in args
    assert "sandbox_workspace_write.network_access=false" in args
    assert m.control_args("codex", ["--version"], box) == ["--version"]
