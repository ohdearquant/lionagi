# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Round-trip guarantees for the CLI and OpenAPI expectation files."""

import json

import pytest

from tests.contracts._snapshot import compact, expand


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


def test_changed_cli_help_is_reported_by_the_surface_gate(monkeypatch):
    from tests.contracts import _capture, test_public_surfaces

    live = _capture.capture_cli()
    action = live["per_command_detail"]["orchestrate"]["fanout"]["actions"][0]
    assert action["dest"] == "help"
    action["help"] += " (changed)"
    monkeypatch.setattr(_capture, "capture_cli", lambda: live)
    with pytest.raises(AssertionError):
        test_public_surfaces.test_cli_surface_matches_baseline()


def test_changed_validation_response_is_reported_by_the_surface_gate(monkeypatch):
    from tests.contracts import _capture, test_public_surfaces

    live = _capture.capture_http()
    response = live["openapi"]["paths"]["/api/admin/doctor"]["get"]["responses"]["422"]
    response["description"] += " (changed)"
    monkeypatch.setattr(_capture, "capture_http", lambda: live)
    with pytest.raises(AssertionError):
        test_public_surfaces.test_http_routes_match_baseline()
