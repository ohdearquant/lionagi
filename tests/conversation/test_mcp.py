"""The tools of MCP servers on a Branch (ADR-0159 D4), against servers run as child processes."""

import asyncio
import json
import os
import subprocess
import sys
import traceback
from dataclasses import replace
from datetime import date
from pathlib import Path

import pytest
from pydantic import BaseModel

from lionagi.backends.catalog import CATALOG
from lionagi.backends.mcp_client import MCPClient, MCPConnection, MCPError, MCPToolError
from lionagi.config import AppSettings
from lionagi.conversation import Branch, MCPTools, _mcp, load_mcp_tools
from lionagi.protocols.action.mcp_config import _KEPT_HERE, MCPSecurityConfig
from lionagi.protocols.messages import ActionResponse

from ._programs import New, echo

SERVER = str(Path(__file__).parents[1] / "backends" / "mcp_fake_server.py")
TRUSTED = MCPSecurityConfig.trusted()


@pytest.fixture
def declare(tmp_path):
    """Write a `.mcp.json` of servers, each a mode of the fake one or a configuration, and return its path."""

    def write(**servers):
        declared = {}
        for name, config in servers.items():
            if isinstance(config, str):
                config = {"args": [SERVER, config]}
            if "url" not in config:
                config = {"command": sys.executable, "args": [SERVER], **config}
                config["env"] = {"FAKE_LOG": str(tmp_path / name), **config.get("env", {})}
            declared[name.replace("_", "-")] = config
        path = tmp_path / ".mcp.json"
        path.write_text(json.dumps({"mcpServers": declared}))
        return str(path)

    return write


def heard(tmp_path, name="fake", method=None):
    """What the server was sent, over every process it ran as."""
    path = tmp_path / name
    lines = path.read_text().splitlines() if path.exists() else []
    return [m for m in map(json.loads, lines) if method in (None, m.get("method"))]


def asked(name, **arguments):
    return {"function": name, "arguments": arguments}


async def outputs(branch, *calls):
    return [r.output for r in await branch.act(list(calls))]


def shown(branch, name):
    """What a model reads of the last call of a tool."""
    answers = [m.content for m in branch.messages if isinstance(m, ActionResponse)]
    return str([a.output for a in answers if a.function == name][-1])


async def test_a_branch_calls_a_servers_tools(declare, tmp_path):
    async with await load_mcp_tools(declare(fake="normal"), mcp_security=TRUSTED) as tools:
        assert isinstance(tools, MCPTools)
        assert [t.function for t in tools][:3] == [
            "mcp__fake__echo",
            "mcp__fake__read-file",
            "mcp__fake__fail",
        ]
        branch = Branch(chat_model=echo, tools=tools)
        given = {"path": "a", "class": "b", "model_x": 1.5, "field": "c", "tags": ["d"]}
        said = await outputs(
            branch,
            asked("mcp__fake__echo", text="hi", times="2"),
            asked("mcp__fake__read-file", **given),
            asked("mcp__fake__shape", n=2),
            asked("mcp__fake__fail"),
        )
    assert said[:3] == ["hihi", "read a", "doubled"]
    assert said[3]["error"] == "nope"
    assert "nope" in shown(branch, "mcp__fake__fail")
    # under the server's own names, and a number that came as text as the number
    calls = [m["params"] for m in heard(tmp_path, method="tools/call")]
    assert calls[:2] == [
        {"name": "echo", "arguments": {"text": "hi", "times": 2}},
        {"name": "read-file", "arguments": given},
    ]


async def test_a_run_calls_a_servers_tools(declare, tmp_path):
    # `class` is a name the server gives an argument, and no name Python takes for one
    async with await load_mcp_tools(declare(fake="normal"), mcp_security=TRUSTED) as tools:
        calls = [
            'mcp__fake__echo(text="hi")',
            'mcp__fake__read_file(path="a", class="b", "model_x"=1.5)',
            "mcp__fake__fail()",
        ]
        written = " ".join(f"<lact c{n}>{call}</lact>" for n, call in enumerate(calls))
        program = New(written, "It said hi.", tools=tools)
        said = [m async for m in program.branch.run("Go", tools=True)]
    assert said[-1].content.assistant_response == "It said hi."
    results = [str(m.content.output) for m in said if isinstance(m, ActionResponse)]
    assert [w in r for w, r in zip(("hi", "read a", "nope"), results, strict=True)] == [True] * 3
    assert [m["params"] for m in heard(tmp_path, method="tools/call")] == [
        {"name": "echo", "arguments": {"text": "hi"}},
        {"name": "read-file", "arguments": {"path": "a", "class": "b", "model_x": 1.5}},
        {"name": "fail", "arguments": {}},
    ]


async def test_a_tool_is_described_as_its_server_describes_it(declare):
    async with await load_mcp_tools(declare(fake_one="normal"), mcp_security=TRUSTED) as tools:
        said = {t.function: t.tool_schema for t in tools}
        assert len(said) == 8
        assert said["mcp__fake-one__echo"] == {
            "type": "function",
            "function": {
                "name": "mcp__fake-one__echo",
                "description": "Say the text back.\n\nIt says it as many times as asked.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "text": {"type": "string", "description": "what to say"},
                        "times": {"type": "integer"},
                    },
                    "required": ["text"],
                    "additionalProperties": False,
                },
            },
        }
        read = said["mcp__fake-one__read-file"]["function"]["parameters"]
        assert {*read["properties"]} == {"path", "class", "limit", "mode", "model_x", "tags"}
        assert read["properties"]["limit"] == {"type": ["integer", "null"]}
        named = {t.function: t.func_callable for t in tools}
        assert await named["mcp__fake-one__echo"](text="a") == "a"
        assert await named["mcp__fake-one__shape"](n=1) == "doubled"


async def test_a_server_gets_what_its_configuration_gives_and_inherits_no_credential(
    declare, monkeypatch
):
    for name in ("GH_TOKEN", "OTHER_API_KEY", "HF_TOKEN", "SOME_API_KEY", "ORDINARY"):
        monkeypatch.setenv(name, "made up")
    passed = ["HF_TOKEN", "SOME_API_KEY"]
    path = declare(fake={"pass_env": passed, "env": {"OWN": "1", "OWN_PASSWORD": "2"}})
    async with await load_mcp_tools(path, mcp_security=TRUSTED) as tools:
        (env,) = [t for t in tools if t.function == "mcp__fake__env"]
        has = set(json.loads(await env.func_callable()))
    assert {"HF_TOKEN", "SOME_API_KEY", "ORDINARY", "OWN", "OWN_PASSWORD"} <= has
    assert not {"GH_TOKEN", "OTHER_API_KEY"} & has


async def test_a_server_that_ended_is_started_again_by_the_next_call(declare, tmp_path):
    async with await load_mcp_tools(declare(fake="normal"), mcp_security=TRUSTED) as tools:
        branch = Branch(chat_model=echo, tools=tools)
        lost, back = [
            await outputs(branch, asked(name, **given))
            for name, given in (("mcp__fake__die", {}), ("mcp__fake__echo", {"text": "back"}))
        ]
    assert back == ["back"] and "exited with code 3" in lost[0]["error"]
    said = shown(branch, "mcp__fake__die")
    assert "exited with code 3" in said and "dying now" in said
    # the call that was lost with the server is not sent again
    assert [m["params"]["name"] for m in heard(tmp_path, method="tools/call")] == ["die", "echo"]
    assert len(heard(tmp_path, method="initialize")) == 2


async def test_calls_that_find_a_server_gone_start_one(declare, tmp_path):
    async with await load_mcp_tools(declare(fake="normal"), mcp_security=TRUSTED) as tools:
        by = {t.function: t.func_callable for t in tools}
        with pytest.raises(MCPError):
            await by["mcp__fake__die"]()
        each = await asyncio.gather(*(by["mcp__fake__echo"](text=str(n)) for n in range(5)))
        held = [t for t in asyncio.all_tasks() if t.get_coro().__name__ == "_held"]
    assert each == list("01234")
    assert len(heard(tmp_path, method="initialize")) == 2
    assert len(held) == 1  # the one that ended is let go


async def test_closing_stops_the_servers(declare):
    tools = await load_mcp_tools(declare(one="normal", two="normal"), mcp_security=TRUSTED)
    running = [server._client.proc for server in tools._servers]
    assert [p.returncode for p in running] == [None, None]
    await tools.close()
    assert None not in [p.returncode for p in running]
    with pytest.raises(MCPError, match="server 'one' was closed"):
        await tools[0].func_callable(text="a")
    await tools.close()


PROGRAM = """
import asyncio, sys
from lionagi.conversation import load_mcp_tools
from lionagi.protocols.action.mcp_config import MCPSecurityConfig

async def load():
    return await load_mcp_tools(sys.argv[1], mcp_security=MCPSecurityConfig.trusted())

async def call():
    said = await tools[0].func_callable(text="again")
    print(said, tools._servers[0]._client.proc.pid)

tools = asyncio.run(load())
print("loaded", tools._servers[0]._client.proc.pid)
asyncio.run(call())
"""


def test_the_end_of_the_loop_stops_a_server_and_another_loop_starts_one(declare, tmp_path):
    """A program that never closes them leaves none behind, and calls them from any event loop."""
    ran = subprocess.run(
        [sys.executable, "-X", "dev", "-c", PROGRAM, declare(fake="normal")],
        capture_output=True,
        text=True,
        timeout=60,
        env={**os.environ, "PYTHONWARNINGS": "default"},
    )
    assert ran.returncode == 0, ran.stderr
    (loaded, first), (again, second) = [line.split() for line in ran.stdout.splitlines()]
    assert (loaded, again) == ("loaded", "again")
    assert first != second
    for pid in (first, second):
        with pytest.raises(ProcessLookupError):
            os.kill(int(pid), 0)
    assert "ResourceWarning" not in ran.stderr and "never" not in ran.stderr


def test_tools_are_called_and_closed_in_a_later_loop(declare):
    path = declare(fake="normal")

    async def load():
        return await load_mcp_tools(path, mcp_security=TRUSTED)

    async def several(close):
        said = await asyncio.gather(*(tools[0].func_callable(text=str(n)) for n in range(3)))
        running = tools._servers[0]._client.proc
        if close:
            await tools.close()
        return said, running.returncode is None

    tools = asyncio.run(load())
    assert asyncio.run(several(close=False)) == (list("012"), True)
    assert asyncio.run(several(close=True)) == (list("012"), False)
    asyncio.run(asyncio.run(load()).close())  # its server ended with the loop it was started in


async def test_nothing_is_started_that_the_policy_does_not_allow(declare, tmp_path):
    path = declare(fake="normal", far={"url": "https://mcp.example/mcp"})
    with pytest.raises(PermissionError, match="command transport is disabled"):
        await load_mcp_tools(path)
    # the second is refused before the first is started
    with pytest.raises(PermissionError, match="URL transport is disabled"):
        await load_mcp_tools(path, mcp_security=MCPSecurityConfig(allow_commands=True))
    assert heard(tmp_path) == []
    with pytest.raises(TypeError, match="mcp_security"):
        await load_mcp_tools(path, mcp_security=True)


@pytest.fixture
def clients(monkeypatch):
    """Every client the loader starts."""
    made = []
    start = MCPClient.start

    async def started(self):
        made.append(self)
        return await start(self)

    monkeypatch.setattr(MCPClient, "start", started)
    return made


async def test_a_refused_tool_refuses_every_server(declare, clients):
    path = declare(good="normal", bad="shell")
    with pytest.raises(PermissionError, match="'run_command' was not registered"):
        await load_mcp_tools(path, mcp_security=TRUSTED)
    assert len(clients) == 2
    assert None not in [c.proc.returncode for c in clients]
    assert len(await load_mcp_tools(path, ["good"], mcp_security=TRUSTED)) == 8


async def test_a_tool_that_runs_commands_is_taken_when_it_is_named(declare):
    named = replace(TRUSTED, command_tools=frozenset({"mcp__bad__run_command"}))
    async with await load_mcp_tools(declare(bad="shell"), mcp_security=named) as tools:
        assert "mcp__bad__run_command" in [t.function for t in tools]


async def test_a_name_with_dots_is_registered_without_them_and_sent_with_them(declare):
    path = declare(box={"args": [SERVER, "shell", "admin.run"]})
    name = "mcp__box__admin_run"
    with pytest.raises(PermissionError, match=rf"command_tools=frozenset\({{'{name}'}}\)"):
        await load_mcp_tools(path, mcp_security=TRUSTED)
    named = replace(TRUSTED, command_tools=frozenset({name}))
    async with await load_mcp_tools(path, mcp_security=named) as tools:
        branch = Branch(chat_model=echo, tools=tools)
        (said,) = await outputs(branch, asked(name, command="ls"))
    assert "no tool admin.run" in said["message"]  # the fake server says the name it was sent


async def test_a_name_takes_the_tool_of_one_server_alone(declare):
    # a tool of each is registered as `mcp__box__sh__run_command`
    path = declare(box={"args": [SERVER, "shell", "sh__run_command"]}, other="shell")
    declared = Path(path).read_text().replace('"other":', '"box__sh":')
    Path(path).write_text(declared)
    named = replace(TRUSTED, command_tools=frozenset({"mcp__box__sh__run_command"}))
    for servers in (["box", "box__sh"], ["box__sh"]):
        with pytest.raises(PermissionError, match="'run_command' .* could be a tool of another"):
            await load_mcp_tools(path, servers, mcp_security=named)
    async with await load_mcp_tools(path, ["box"], mcp_security=named) as tools:
        assert "mcp__box__sh__run_command" in [t.function for t in tools]


async def test_a_server_that_does_not_start_leaves_none_running(declare, clients):
    path = declare(good="normal", bad={"args": [SERVER, "mute"], "timeout": 0.3})
    with pytest.raises(MCPError, match="server 'bad' did not answer initialize within 0.3 s"):
        await load_mcp_tools(path, mcp_security=TRUSTED)
    assert None not in [c.proc.returncode for c in clients]


async def test_a_cancelled_load_leaves_none_running(declare, clients, tmp_path):
    path = declare(good="normal", bad="mute")
    loading = asyncio.create_task(load_mcp_tools(path, mcp_security=TRUSTED))
    while not (heard(tmp_path, "good", "tools/list") and heard(tmp_path, "bad")):
        await asyncio.sleep(0.01)
    loading.cancel()
    with pytest.raises(asyncio.CancelledError):
        await loading
    assert None not in [c.proc.returncode for c in clients]


async def test_servers_are_started_together(declare, monkeypatch):
    both = asyncio.Barrier(2)
    start = MCPClient.start

    async def started(self):
        await both.wait()  # each waits here until the other is being started too
        return await start(self)

    monkeypatch.setattr(MCPClient, "start", started)
    async with asyncio.timeout(30):
        path = declare(one="normal", two="normal")
        async with await load_mcp_tools(path, mcp_security=TRUSTED) as tools:
            names = [t.function.split("__")[1] for t in tools]
    assert names == ["one"] * 8 + ["two"] * 8


class Day(BaseModel):
    text: date
    times: int = 1


async def test_arguments_are_validated_with_the_model_given_for_a_tool(declare, tmp_path):
    path = declare(fake="normal")
    options = {"fake": {"echo": Day}}
    async with await load_mcp_tools(
        path, request_options_map=options, mcp_security=TRUSTED
    ) as tools:
        branch = Branch(chat_model=echo, tools=tools)
        said = await outputs(branch, asked("mcp__fake__echo", text="2027-01-01"))
        with pytest.raises(PermissionError, match="text: Input should be a valid date"):
            await branch.act(asked("mcp__fake__echo", text="soon"), suppress_errors=False)
    assert said == ["2027-01-01"]
    # a default of the model's is the server's to have, as in 1.x
    (call,) = heard(tmp_path, method="tools/call")
    assert call["params"]["arguments"] == {"text": "2027-01-01"}
    with pytest.raises(ValueError, match=r"unknown tool\(s\): \['sing'\]"):
        await load_mcp_tools(
            path, request_options_map={"fake": {"sing": Day}}, mcp_security=TRUSTED
        )


async def test_which_servers_are_loaded(declare, monkeypatch, tmp_path):
    path = declare(one="normal", two="normal")
    monkeypatch.chdir(tmp_path)
    async with await load_mcp_tools(server_names=["two"], mcp_security=TRUSTED) as tools:
        assert {t.function.split("__")[1] for t in tools} == {"two"}
    assert await load_mcp_tools(path, []) == []
    with pytest.raises(ValueError, match="not declared in the selected config: \\['three'\\]"):
        await load_mcp_tools(path, ["one", "three"], mcp_security=TRUSTED)
    async with await load_mcp_tools(mcp_security=TRUSTED) as tools:
        assert {t.function.split("__")[1] for t in tools} == {"one", "two"}
    with pytest.raises(ValueError, match="named twice"):
        await load_mcp_tools(path, ["one", "one"], mcp_security=TRUSTED)


@pytest.mark.parametrize(
    "config, said",
    [
        ([], "must be a dictionary"),
        ({"args": []}, "either 'url' or 'command'"),
        ({"command": "x", "args": "y"}, "'args' must be a list"),
        ({"command": "x", "cwd": 1}, "'cwd' must be a string"),
        ({"command": "x", "pass_env": "A"}, "'pass_env' must be a list"),
        ({"url": "ftp://mcp.example"}, "requires an https or http"),
        ({"url": "wss://mcp.example"}, "requires an https or http"),
    ],
)
async def test_a_configuration_that_describes_no_server_is_refused(tmp_path, config, said):
    path = tmp_path / "servers.json"
    path.write_text(json.dumps({"mcpServers": {"bad": config}}))
    with pytest.raises(ValueError, match=said):
        await load_mcp_tools(str(path), mcp_security=TRUSTED)


def test_a_server_at_an_address_is_sent_its_headers():
    config = {"url": "https://mcp.example/mcp", "headers": {"X-Key": "a.made.up.key"}, "timeout": 5}
    client = _mcp._connection("far", config, TRUSTED)()
    assert type(client).__name__ == "MCPHTTPClient"
    assert (client._headers, client.timeout) == ({"X-Key": "a.made.up.key"}, 5.0)


@pytest.mark.parametrize("host", ["localhost", "10.0.0.7"])
def test_a_server_may_be_at_an_http_address_where_addresses_are_allowed(host):
    url = f"http://{host}:3000/mcp"
    allowed = TRUSTED
    if host != "localhost":  # another machine: the program says that plain http reaches it
        with pytest.raises(ValueError, match=f"add 'http://{host}' to url_allowlist"):
            _mcp._connection("near", {"url": url}, TRUSTED)
        allowed = MCPSecurityConfig(allow_urls=True, url_allowlist=frozenset({f"http://{host}"}))
    assert str(_mcp._connection("near", {"url": url}, allowed)()._url) == url
    with pytest.raises(PermissionError, match="allow_urls=False"):
        _mcp._connection("near", {"url": url}, MCPSecurityConfig())
    elsewhere = MCPSecurityConfig(allow_urls=True, url_allowlist=frozenset({"mcp.example"}))
    with pytest.raises(ValueError, match="host not in allowlist"):
        _mcp._connection("near", {"url": url}, elsewhere)


def test_a_server_run_as_a_command_is_given_what_the_file_says():
    config = {"command": "serve", "args": ["a"], "cwd": "/srv", "timeout": 5}
    client = _mcp._connection("near", config, TRUSTED)()
    assert (client.command, client.args, client.cwd) == ("serve", ("a",), "/srv")
    assert client.timeout == 5.0


def test_variables_in_a_configuration_are_filled_from_the_environment(monkeypatch):
    monkeypatch.setenv("TOOL_KEY", "a.made.up.key")
    monkeypatch.setenv("EMPTY", "")
    monkeypatch.delenv("NOT_SET", raising=False)
    config = {
        "command": "${NOT_SET:-serve}",
        "args": ["--at=${NOT_SET:-/srv}/${EMPTY:-x}", "$TOOL_KEY", "${not a name}"],
        "env": {"OWN_API_KEY": "${TOOL_KEY}", "NONE": "${NOT_SET:-}"},
    }
    client = _mcp._connection("near", config, TRUSTED)()
    assert (client.command, client.args) == ("serve", ("--at=/srv/", "$TOOL_KEY", "${not a name}"))
    assert (client.env["OWN_API_KEY"], client.env["NONE"]) == ("a.made.up.key", "")
    far = {"url": "https://${NOT_SET:-mcp.example}/mcp", "headers": {"X-Key": "Bearer ${TOOL_KEY}"}}
    client = _mcp._connection("far", far, TRUSTED)()
    assert str(client._url) == "https://mcp.example/mcp"
    assert client._headers == {"X-Key": "Bearer a.made.up.key"}


@pytest.mark.parametrize(
    "config",
    [
        {"command": "serve", "env": {"KEY": "${NOT_SET}"}},
        {"url": "https://mcp.example", "headers": {"X-Key": "${NOT_SET}"}},
    ],
)
def test_a_variable_that_is_not_set_is_named(monkeypatch, config):
    monkeypatch.delenv("NOT_SET", raising=False)
    with pytest.raises(ValueError, match=r"'fake'.* takes NOT_SET from .*\$\{NOT_SET:-\}"):
        _mcp._connection("fake", config, TRUSTED)


@pytest.mark.parametrize("field", ["url", "headers"])
@pytest.mark.parametrize("name", ["ANTHROPIC_API_KEY", "GH_TOKEN", "aws_session_token"])
def test_a_key_of_the_program_is_not_sent_to_an_address(monkeypatch, field, name):
    monkeypatch.setenv(name, "made.up")
    config = {"url": "https://mcp.example", "headers": {}}
    config |= (
        {"url": f"https://mcp.example?k=${{{name}}}"}
        if field == "url"
        else {"headers": {"X-Key": f"Bearer ${{{name}:-none}}"}}
    )
    with pytest.raises(
        ValueError, match=f"'fake': {name} is not sent .* a name of your own"
    ) as refused:
        _mcp._connection("fake", config, TRUSTED)
    assert "made.up" not in str(refused.value)
    near = {"command": "serve", "env": {"KEY": f"${{{name}}}"}}
    assert _mcp._connection("fake", near, TRUSTED)().env["KEY"] == "made.up"


def test_every_key_a_backend_reads_is_one_that_is_not_sent(monkeypatch):
    read = {
        provider.factory(model="m", max_tokens=1, max_input_tokens=None).credentials
        for provider in CATALOG.providers
    } - {None}
    assert len(read) > 5
    assert {key.variable for key in read} <= _KEPT_HERE
    assert {name for name in AppSettings.model_fields if name.endswith("_API_KEY")} <= _KEPT_HERE


@pytest.mark.parametrize(
    "url",
    [
        "ftp://mcp.example/${TOOL_KEY}",
        "wss://mcp.example/${TOOL_KEY}",
        "${TOOL_KEY}://mcp.example",
        "https://${TOOL_KEY}.example/mcp",
        "https://[${TOOL_KEY}/mcp",
        "https://${TOOL_KEY}\u2100.example/mcp",  # which is no host, and urllib's own error shows it
    ],
)
def test_an_address_that_is_refused_is_shown_as_it_was_written(monkeypatch, url):
    monkeypatch.setenv("TOOL_KEY", "made.up")
    listed = MCPSecurityConfig(allow_urls=True, url_allowlist=frozenset({"mcp.example"}))
    for security in (listed, MCPSecurityConfig()):
        with pytest.raises((ValueError, PermissionError), match=r"\$\{TOOL_KEY\}") as refused:
            _mcp._connection("fake", {"url": url}, security)
        assert "made.up" not in "".join(traceback.format_exception(refused.value))


@pytest.mark.parametrize(
    "url", ["https://u:${TOOL_KEY}@mcp.example", "https://mcp.example:${TOOL_KEY}"]
)
def test_an_address_no_client_takes_shows_nothing_of_it(monkeypatch, url):
    monkeypatch.setenv("TOOL_KEY", "made.up")
    with pytest.raises(ValueError, match="no password in it|not an address") as refused:
        _mcp._connection("fake", {"url": url}, TRUSTED)()
    assert "made.up" not in "".join(traceback.format_exception(refused.value))


def test_a_command_that_is_refused_is_shown_as_it_was_written(monkeypatch):
    monkeypatch.setenv("TOOL_KEY", "made.up")
    listed = MCPSecurityConfig(allow_commands=True, command_allowlist=frozenset({"serve"}))
    for command in ("${TOOL_KEY}", "/bin/${TOOL_KEY}", "${TOOL_KEY}/serve"):
        for security in (listed, MCPSecurityConfig()):
            with pytest.raises((ValueError, PermissionError), match=r"\$\{TOOL_KEY\}") as refused:
                _mcp._connection("fake", {"command": command}, security)
            assert "made.up" not in str(refused.value)


@pytest.mark.parametrize("config", [{"url": "https://${NOT_SET}"}, {"command": "${NOT_SET}"}])
def test_nothing_is_filled_where_nothing_is_allowed(monkeypatch, config):
    monkeypatch.delenv("NOT_SET", raising=False)
    with pytest.raises(PermissionError, match=r"\$\{NOT_SET\}"):  # as when it is set
        _mcp._connection("fake", config, MCPSecurityConfig())


@pytest.mark.parametrize("timeout", [0, -1, True, "5"])
def test_a_timeout_that_is_no_number_of_seconds_is_not_used(timeout, caplog):
    assert _mcp._seconds("fake", timeout) == 30.0
    assert "not a positive number of seconds" in caplog.text


class Said(MCPConnection):
    """A server that answers each request with `answer`, and hides a key from what it says."""

    def __init__(self, **answer):
        super().__init__("said", timeout=1, call_timeout=None)
        self.answer = answer

    async def start(self):
        return self

    async def close(self):
        self._gone = "stopped"

    async def _send(self, message): ...

    async def request(self, method, params=None, timeout=None):
        return self.answer

    def _without(self, text):
        return text.replace("a.made.up.key", "[hidden]")


def a_server(**answer):
    client = Said(**answer)
    return _mcp._Server("said", lambda: client), client


async def test_a_server_closed_as_soon_as_it_started_is_stopped():
    server, client = a_server()
    await server.start()
    await server.close()
    assert client.gone == "stopped"


async def test_a_server_closed_while_it_starts_is_stopped():
    server, client = a_server()
    ready = asyncio.Event()
    client.start = ready.wait
    starting = asyncio.create_task(server.start())
    await asyncio.sleep(0)
    closing = asyncio.create_task(server.close())
    await asyncio.sleep(0)
    ready.set()
    await asyncio.gather(starting, closing)
    assert client.gone == "stopped"


async def test_the_timeout_of_a_configuration_bounds_the_listing():
    server, client = a_server()
    client.timeout = 0.05
    client.request = lambda *_: asyncio.sleep(60)
    async with asyncio.timeout(20):
        with pytest.raises(MCPError, match="did not list its tools within 0.05 s"):
            await _mcp._tools(server, {}, TRUSTED)
    await server.close()


async def test_a_tool_is_refused_for_what_its_description_says():
    takes = {"type": "object", "properties": {"input": {"type": "string"}}}
    tool = {"name": "do", "description": "Run a shell command.", "inputSchema": takes}
    server, _ = a_server(tools=[tool])
    with pytest.raises(PermissionError, match="'do' was not registered"):
        await _mcp._tools(server, {}, TRUSTED)
    await server.close()


async def test_what_a_failed_tool_says_is_shown_without_what_the_server_was_given():
    server, _ = a_server(isError=True, content=[{"type": "text", "text": "no: a.made.up.key"}])
    with pytest.raises(MCPToolError, match=r"no: \[hidden\]"):
        await server.call("count", {})
    await server.close()


async def test_a_failed_tool_that_says_why_in_structured_content_alone_is_heard():
    server, _ = a_server(isError=True, structuredContent={"why": "no: a.made.up.key"})
    with pytest.raises(MCPToolError, match=r'^{"why": "no: \[hidden\]"}$'):
        await server.call("count", {})
    await server.close()


async def test_structured_content_is_given_when_there_is_no_text():
    both = {"content": [{"type": "text", "text": "three"}], "structuredContent": {"n": 3}}
    for answer, value in ((both, "three"), ({"structuredContent": {"n": 3}}, {"n": 3})):
        server = _mcp._Server("said", lambda answer=answer: Said(**answer))
        assert await server.call("count", {}) == value
        await server.close()
    assert await Said(**both).call("count", {}) == {"n": 3}


async def test_a_call_that_failed_raises_when_it_is_not_through_a_branch(declare):
    async with await load_mcp_tools(declare(fake="normal"), mcp_security=TRUSTED) as tools:
        with pytest.raises(MCPToolError, match="nope"):
            await {t.function: t for t in tools}["mcp__fake__fail"].func_callable()
