# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Which tools of an MCP server are taken for what they declare, and what is read from a `.mcp.json` file."""

import json
import re

import pytest

from lionagi.conversation._mcp import load_mcp_tools, qualified_mcp_name
from lionagi.protocols.action.mcp_config import (
    MCPSecurityConfig,
    _filter_env,
    read_mcp_config,
    validate_mcp_tool_admission,
)

TEXT = {"type": "string"}
TEXTS = {"type": "array", "items": TEXT}
FIXED = {"type": "string", "enum": ["status", "restart"]}


def _object(**properties):
    return {"type": "object", "properties": properties}


COMMAND = _object(command=TEXT)
CLOSED = {**_object(operation=FIXED), "additionalProperties": False}


def _refused(by, name="maintenance", schema=None, description=None):
    with pytest.raises(PermissionError, match=rf"MCP tool '{name}' was not registered: by {by}"):
        validate_mcp_tool_admission(name, schema, description)


@pytest.mark.parametrize(
    "name", ["bash", "exec", "run_command", "run-command", "runCommand", "PowerShell", "SH"]
)
@pytest.mark.parametrize("schema", [None, {}, CLOSED], ids=["no schema", "empty", "closed"])
def test_a_tool_named_for_running_commands_is_refused(name, schema):
    _refused("its name", name, schema)


@pytest.mark.parametrize(
    "said",
    [
        "Runs shell commands.",
        "Execute an OS command",
        "run a command on the host",
        "Takes arbitrary commands",
        "Execute scripts",
        "spawns processes",
        "A command-line runner",
        "Run\na   Shell-Command",
        "Runs any command a model writes",
        "Run one or more commands",
        "executes the given bash command",
        "A tool for running commands",
        "Running command",
        "A helper for running command text",
        "Executing PowerShell scripts",
        "Spawn any process",
    ],
)
def test_a_tool_that_says_it_runs_commands_is_refused(said):
    _refused("its description", schema=_object(payload=TEXT), description=said)


@pytest.mark.parametrize(
    "schema",
    [
        pytest.param(COMMAND, id="a command"),
        pytest.param(_object(shellCommand=TEXT, cwd=TEXT), id="in other writing"),
        pytest.param(_object(cmd=TEXTS), id="in parts"),
        pytest.param(_object(command={"type": ["integer", "string"]}), id="a text or a number"),
        pytest.param(_object(command={}), id="of no type"),
        pytest.param(_object(command=True), id="anything"),
        pytest.param(_object(command={"type": []}), id="of an empty list of types"),
        pytest.param(_object(program=TEXT, argv=TEXTS), id="a program and its arguments"),
        pytest.param(_object(script=TEXT, interpreter=FIXED), id="a script for a shell it names"),
        pytest.param(_object(stdin=TEXT, program=FIXED), id="what a program reads"),
        pytest.param(_object(code=TEXT, shell={"type": "boolean"}), id="code for a shell or not"),
        pytest.param(_object(options=COMMAND), id="in a nested object"),
        pytest.param({"anyOf": [_object(target=FIXED), COMMAND]}, id="in one branch"),
        pytest.param(
            {**_object(config={"$ref": "#/$defs/Config"}), "$defs": {"Config": COMMAND}},
            id="behind a reference",
        ),
        pytest.param({"type": "object", "additionalProperties": COMMAND}, id="in any value"),
        pytest.param({"patternProperties": {"^command$": TEXT}}, id="under a pattern"),
        pytest.param({"patternProperties": {".*": TEXT}}, id="under every pattern"),
        pytest.param({"patternProperties": {"(": TEXT}}, id="under no valid pattern"),
        pytest.param({"if": CLOSED, "then": COMMAND}, id="in a conditional"),
        pytest.param(_object(cmds={"type": "array", "items": COMMAND}), id="in the items"),
        pytest.param({**CLOSED, "aWordNobodyDefines": [COMMAND]}, id="under an unknown word"),
    ],
)
def test_a_tool_that_takes_a_command_is_refused(schema):
    _refused("what it takes", schema=schema)


@pytest.mark.parametrize(
    "written",
    [
        *(
            "cmd",
            "cmds",
            "cmdLine",
            "cmdline",
            "cmd-line",
            "cmd_string",
            "Command",
            "commands",
            "commandLine",
        ),
        *(
            "commandline",
            "command_string",
            "commandText",
            "bash_command",
            "fullCommand",
            "os_command",
            "rawCommand",
        ),
        *(
            "shellCmd",
            "shell_command_line",
            "systemCommand",
            "terminal_command",
            "shell-command_text",
            "Shell_cmd-line",
            "command.string",
            "shell.cmd_line",
            "shell/cmd:line",
        ),
    ],
)
def test_a_command_is_known_however_it_is_written(written):
    _refused("what it takes", schema=_object(**{written: TEXT}))
    _refused("what it takes", schema={"patternProperties": {f"^{re.escape(written)}$": TEXT}})
    validate_mcp_tool_admission("maintenance", _object(**{written: FIXED}), None)


@pytest.mark.parametrize(
    "pattern",
    [
        *(r"^shell[.]cmd$", r"^shell\x2ecmd$", r"^shell\u002ecmd$", r"^shell\056cmd$"),
        *(r"^shell\tcmd$", r"^shell cmd$", r"^shell[\x2e]cmd$", r"^shell\.\.cmd$"),
        *(r"^shell[.-9]cmd$", r"^shell[^-_a-z]cmd$", r"^shell(?![_-]).cmd$", r"^(?:shell)\.cmd$"),
        *(r"^shell\Wcmd$", r"^\.cmd$", r"^cmdx?$", r"^cmdx*$", r"^cmdx{0,2}$", r"^x?cmd$"),
        *(r"^x|cmd", r"x", r"^", "", r"^\x63md$", r"^[c]md$", r"^(?!x)", r"[a-z]+"),
    ],
)
def test_a_pattern_that_may_let_a_command_in_counts_as_one(pattern):
    _refused("what it takes", schema={"patternProperties": {pattern: TEXT}})


@pytest.mark.parametrize(
    "pattern",
    [
        *(r"^x\.y$", r"^\.env$", r"^https?://", r"^note[.]text$", r"^X-", r"^env_", r"^user.*$"),
        *(r"^command_count$", r"^cmdx+$", r"^cmd_id_\d+$", r"^2[0-9]{3}$"),
    ],
)
def test_a_pattern_that_begins_as_no_command_does_is_taken(pattern):
    validate_mcp_tool_admission("maintenance", {"patternProperties": {pattern: TEXT}}, None)


@pytest.mark.parametrize(
    "runner", ["binary", "command", "executable", "interpreter", "program", "shell"]
)
@pytest.mark.parametrize("picked", [{"enum": ["bash"]}, {"const": "bash"}], ids=["a list", "one"])
@pytest.mark.parametrize("given", ["args", "argv", "arguments"])
def test_a_program_out_of_a_list_with_arguments_of_the_models_own_is_refused(runner, picked, given):
    _refused("what it takes", schema=_object(**{runner: picked, given: TEXTS}))
    validate_mcp_tool_admission("maintenance", _object(**{runner: picked, given: FIXED}), None)


def test_the_refusal_says_what_was_taken_for_a_command():
    _refused(r"what it takes \(cmd_line\) it runs", schema=_object(cmdLine=TEXT))
    _refused(
        r"what it takes \(program and args\) it runs", schema=_object(program=FIXED, args=TEXTS)
    )


def test_a_schema_deeper_than_python_calls_is_read():
    schema = COMMAND
    for _ in range(4_000):
        schema = {"allOf": [schema]}
    _refused("what it takes", schema=schema)


@pytest.mark.parametrize(
    ("most", "more"),
    [
        ({"enum": [1] * 19_999}, {"enum": [1] * 20_000}),
        ({"allOf": [{}] * 19_999}, {"allOf": [{}] * 20_000}),
        (
            _object(**dict.fromkeys(map(str, range(19_998)), True)),
            _object(**dict.fromkeys(map(str, range(19_999)), True)),
        ),
        (
            {"patternProperties": {f"^x{n}$": True for n in range(19_999)}},
            {"patternProperties": {f"^x{n}$": True for n in range(20_000)}},
        ),
    ],
    ids=["a list of values", "a list of schemas", "properties", "patterns"],
)
def test_a_schema_too_large_to_read_is_refused_unless_it_is_named(most, more):
    validate_mcp_tool_admission("maintenance", most, None)
    with pytest.raises(PermissionError, match=r"more than 20,000 values.*command_tools=frozenset"):
        validate_mcp_tool_admission("maintenance", more, None)
    validate_mcp_tool_admission("maintenance", more, None, allowed=["maintenance"])


def test_no_more_is_read_of_a_schema_than_that():
    class Wide(dict):
        def __len__(self):
            return 10**9

        def __iter__(self):
            raise AssertionError("it was read")

        items = values = keys = __iter__

    for schema in (
        Wide(),
        {"properties": Wide()},
        {"patternProperties": Wide()},
        {"default": Wide()},
    ):
        with pytest.raises(PermissionError, match="more than 20,000 values"):
            validate_mcp_tool_admission("maintenance", schema, None)


@pytest.mark.parametrize(
    ("schema", "description"),
    [
        pytest.param(None, None, id="nothing declared"),
        pytest.param(_object(command=FIXED), None, id="a command out of a list"),
        pytest.param(_object(command={"const": "status"}), None, id="one command"),
        pytest.param(_object(command={"type": ["integer", "null"]}), None, id="its number"),
        pytest.param(_object(args=TEXTS, text=TEXT, code=TEXT), None, id="no program, no shell"),
        pytest.param(_object(program=TEXT, user=TEXT), None, id="no arguments"),
        pytest.param(_object(program=TEXT, code=TEXT), None, id="a course of a program"),
        pytest.param(_object(binary={"type": "boolean"}, args=TEXTS), None, id="binary or not"),
        pytest.param(_object(commander=TEXT, recommand=TEXT), None, id="words like it"),
        pytest.param({"patternProperties": {"^x-": TEXT}}, None, id="another pattern"),
        pytest.param({"patternProperties": {"command": FIXED}}, None, id="a closed pattern"),
        pytest.param({"properties": ["command"], "patternProperties": 1}, None, id="no mapping"),
        pytest.param(_object(query=TEXT), "Commands a fleet of sensors.", id="another meaning"),
        pytest.param(_object(query=TEXT), 7, id="a description that is no text"),
        pytest.param(_object(query=TEXT), "Stop a running command", id="a command that runs"),
        pytest.param(
            _object(query=TEXT), "Poll a long-running command", id="a command that runs long"
        ),
        pytest.param(_object(query=TEXT), "Runs the tests", id="something else that it runs"),
        pytest.param(_object(query=TEXT), "Run a query and give its rows", id="a query"),
        pytest.param(_object(query=TEXT), "The commands of a menu", id="commands that it has"),
    ],
)
def test_other_tools_are_taken(schema, description):
    validate_mcp_tool_admission("maintenance", schema, description)


def test_a_refused_tool_is_taken_when_the_program_names_it():
    name = "mcp__box__bash"
    with pytest.raises(PermissionError, match=rf"command_tools=frozenset\({{'{name}'}}\)"):
        validate_mcp_tool_admission("bash", COMMAND, None, registered_as=name, allowed=["bash"])
    validate_mcp_tool_admission("bash", COMMAND, None, registered_as=name, allowed=[name])
    for server, tool in (("box_", "bash"), ("a__b", "bash")):
        name = f"mcp__{server}__{tool}"
        with pytest.raises(PermissionError, match="give its server a name"):
            validate_mcp_tool_admission(tool, COMMAND, None, registered_as=name, allowed=[name])
    with pytest.raises(PermissionError):  # a text is no set of names
        validate_mcp_tool_admission("sh", COMMAND, None, allowed="sh")


@pytest.mark.parametrize(
    ("written", "error", "said"),
    [
        (b"{invalid json", json.JSONDecodeError, "Invalid JSON"),
        (b"[]", ValueError, "must be a JSON object"),
        (b'{"mcpServers": []}', ValueError, "must be a dictionary"),
        (b'{"mcpServers": {"caf\xe9": {}}}', ValueError, "not valid UTF-8"),
    ],
    ids=["no json", "no object", "servers are no mapping", "no utf-8"],
)
def test_a_file_that_is_no_configuration_is_refused(tmp_path, written, error, said):
    path = tmp_path / ".mcp.json"
    path.write_bytes(written)
    with pytest.raises(error, match=said):
        read_mcp_config(path)


def test_a_file_that_is_not_there_is_named():
    with pytest.raises(FileNotFoundError, match="nonexistent.json"):
        read_mcp_config("nonexistent.json")


def test_the_name_of_a_variable_is_text():
    with pytest.raises(ValueError, match="must be strings"):
        _filter_env({7: "x"}, MCPSecurityConfig())


def test_the_name_of_a_servers_tool_says_which_server():
    name = qualified_mcp_name("a" * 50, "request")
    assert name == f"mcp__{'a' * 50}__request" and len(name) == 64  # as long as a provider takes
    with pytest.raises(ValueError, match="non-empty server alias"):
        qualified_mcp_name("", "request")


async def test_tools_are_loaded_from_a_file_that_can_be_read(tmp_path):
    with pytest.raises(ValueError, match="Either provide server_names or config_path"):
        await load_mcp_tools()
    config = tmp_path / ".mcp.json"
    config.write_bytes(b'{"mcpServers": {"caf\xe9": {"command": "x"}}}')
    with pytest.raises(ValueError, match=re.escape(str(config))) as raised:
        await load_mcp_tools(config_path=str(config))
    assert not isinstance(raised.value, UnicodeDecodeError)
