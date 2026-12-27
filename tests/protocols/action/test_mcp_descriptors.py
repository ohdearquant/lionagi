# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Which tools of an MCP server are admitted for what they declare, and what is read from a `.mcp.json` file."""

import json

import pytest

from lionagi.protocols.action.mcp_config import (
    MCPSecurityConfig,
    _filter_env,
    read_mcp_config,
    validate_mcp_tool_admission,
)

TEXT = {"type": "string"}
COMMAND = {"type": "object", "properties": {"command": TEXT}}
STATUS = {"const": "status"}
CLOSED = {"type": "object", "properties": {"operation": STATUS}, "additionalProperties": False}


def _object(**properties):
    return {"type": "object", "properties": properties}


def _deep(levels):
    schema = dict(STATUS)
    for _ in range(levels):
        schema = {"allOf": [schema]}
    return schema


@pytest.mark.parametrize(
    "schema",
    [
        pytest.param(_object(options=COMMAND), id="in a nested object"),
        pytest.param(
            {
                "type": "object",
                "anyOf": [_object(target={"type": "string", "enum": ["a", "b"]}), COMMAND],
            },
            id="in one branch of anyOf",
        ),
        pytest.param(
            {**_object(config={"$ref": "#/$defs/Config"}), "$defs": {"Config": COMMAND}},
            id="behind a local reference",
        ),
        pytest.param({"type": "object", "additionalProperties": TEXT}, id="under any name"),
        pytest.param({"type": "object", "additionalProperties": COMMAND}, id="in any value"),
        pytest.param(
            {"type": "object", "patternProperties": {"^command$": TEXT}}, id="under a pattern"
        ),
        pytest.param(
            {"type": "object", "if": _object(mode={"const": "advanced"}), "then": COMMAND},
            id="in a conditional",
        ),
        pytest.param(_object(cmds={"type": "array", "items": COMMAND}), id="in the items"),
        pytest.param(_object(cmds={"type": "array", "items": [COMMAND]}), id="in a list of items"),
        pytest.param(
            _object(cmds={"type": "array", "prefixItems": [COMMAND]}), id="in the first items"
        ),
        pytest.param(
            {"type": "object", "patternProperties": ["not-a-mapping"]}, id="patterns are no mapping"
        ),
        pytest.param({"type": "object", "patternProperties": {"(": TEXT}}, id="no valid pattern"),
    ],
)
def test_a_tool_that_says_it_runs_commands_and_takes_one_is_refused(schema):
    with pytest.raises(PermissionError, match="maintenance"):
        validate_mcp_tool_admission("maintenance", schema, "runs shell commands")


@pytest.mark.parametrize(
    "schema",
    [
        pytest.param(_object(operation=STATUS), id="an open object"),
        pytest.param(
            _object(operation={"type": "string", "enum": ["run"]}, executable_path=TEXT),
            id="a path to run",
        ),
        pytest.param(
            _object(operation=STATUS, args={"type": "array", "items": {"type": "array"}}),
            id="open nested items",
        ),
        pytest.param(
            _object(operation=STATUS, args={"type": "array", "prefixItems": [{"enum": ["fixed"]}]}),
            id="open items after the first",
        ),
        pytest.param(
            _object(
                operation=STATUS,
                args={"type": "array", "items": {"enum": ["fixed"]}, "prefixItems": [TEXT]},
            ),
            id="an open first item",
        ),
        pytest.param(
            {**CLOSED, "minCustomVocabulary": COMMAND}, id="a schema under a word nobody defines"
        ),
    ],
)
def test_a_tool_named_for_running_commands_is_refused_unless_every_input_is_bounded(schema):
    with pytest.raises(PermissionError, match="exec"):
        validate_mcp_tool_admission("exec", schema, None)


def test_a_bounded_tool_is_admitted_whatever_its_name():
    validate_mcp_tool_admission("exec", CLOSED, None)
    named = _object(operation={"type": "string", "enum": ["status"]}, service_id=TEXT)
    validate_mcp_tool_admission("exec", {**named, "additionalProperties": False}, None)
    options = _object(verbosity={"type": "string", "enum": ["low", "high"]}, label=TEXT)
    validate_mcp_tool_admission("maintenance", _object(options=options), None)


@pytest.mark.parametrize(
    "change",
    [
        pytest.param({"type": "string"}, id="no object"),
        pytest.param({"$ref": 7}, id="a reference that is no text"),
        pytest.param({"$ref": "https://example.com/schema"}, id="a reference elsewhere"),
        pytest.param({"$ref": "#/$defs/none"}, id="a reference to nothing"),
        pytest.param({"allOf": {}}, id="branches that are no list"),
        pytest.param({"allOf": []}, id="no branch"),
        pytest.param({"allOf": ["status"]}, id="a branch that is no schema"),
        pytest.param({"properties": ["operation"]}, id="properties that are no mapping"),
        pytest.param({"properties": {"operation": "status"}}, id="a property that is no schema"),
        pytest.param({"$defs": ["status"]}, id="definitions that are no mapping"),
        pytest.param({"$defs": {"one": "status"}}, id="a definition that is no schema"),
        pytest.param({"properties": {"operation": {"allOf": "x"}}}, id="inner branches"),
        pytest.param({"properties": {"operation": {"allOf": ["x"]}}}, id="an inner branch"),
        pytest.param({"properties": {"operation": {"$ref": "other"}}}, id="an inner reference"),
        pytest.param(
            {"properties": {"operation": {"$ref": "#/$defs/none"}}},
            id="an inner reference to nothing",
        ),
        pytest.param({"properties": {"operation": _deep(200)}}, id="deeper than is read"),
    ],
)
def test_a_schema_that_cannot_be_read_bounds_nothing(change):
    with pytest.raises(PermissionError, match="exec"):
        validate_mcp_tool_admission("exec", {**CLOSED, **change}, None)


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
