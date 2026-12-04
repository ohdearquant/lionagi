# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Round-trip guarantees for the public-surface expectation files."""

import json

import pytest

from tests.contracts._snapshot import compact, expand, load_baseline


def test_snapshot_fragments_preserve_literals_types_and_object_order():
    fragments = {"schema": {"$ref": "#/components/schemas/ValidationError", "example": 1}}
    schema = fragments["schema"]
    raw = [
        schema,
        {**schema, "example": True},
        {**schema, "example": 1.0},
        dict(reversed(schema.items())),
        "@fixture/schema",
        "@@fixture/schema",
        {"@fixture/schema": None},
    ]
    stored = compact(raw, fragments)
    assert stored[0] == "@fixture/schema"
    assert stored[1:4] == raw[1:4]
    assert json.dumps(expand(stored, fragments)) == json.dumps(raw)


def test_reused_nested_fragments_expand_to_independent_objects():
    fragments = {"actions": ["--help"], "parser": {"actions": "@fixture/actions"}}
    first, second = expand(["@fixture/parser", "@fixture/parser"], fragments)
    first["actions"].append("--other")
    assert second == {"actions": ["--help"]}
    assert fragments["actions"] == ["--help"]


def test_loaded_mcp_projections_have_independent_argument_schemas():
    projections = load_baseline("mcp")["projections"]
    agent_theme = projections["agent"]["schema"]["properties"]["theme"]
    flow_theme = projections["orchestrate flow"]["schema"]["properties"]["theme"]
    assert agent_theme is not flow_theme
    assert agent_theme["enum"] is not flow_theme["enum"]


@pytest.mark.parametrize(
    ("fragments", "error"),
    [
        ({"parser": ["@fixture/missing"]}, "Unknown snapshot fragment 'missing'"),
        ({"parser": "@fixture/action", "action": "@fixture/parser"}, "parser -> action -> parser"),
    ],
)
def test_invalid_fragment_reports_its_name(fragments, error):
    with pytest.raises(ValueError, match=error):
        expand("@fixture/parser", fragments)
