# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""ADR-0047 loader tests."""

from __future__ import annotations

import ast
import logging
from pathlib import Path

import pytest

from lionagi.hooks import (
    DEFAULT_HOOKS,
    HookBus,
    HookPoint,
    build_session_bus,
    load_hooks_for_agent,
    register_handler,
    resolve_handler,
)

ROOT = Path(__file__).resolve().parents[2]
AGENT_HOOKS_REFERENCE = ROOT / "docs" / "reference" / "agent-hooks.md"


def _agent_hooks_contract() -> str:
    return " ".join(AGENT_HOOKS_REFERENCE.read_text().replace("`", "").split())


def test_resolve_unknown_handler_raises_descriptively():
    with pytest.raises(KeyError, match="not_a_real_handler"):
        resolve_handler("not_a_real_handler")


def test_register_handler_makes_it_addressable():
    async def my_custom(**kw):
        pass

    register_handler("my_custom_handler_for_test", my_custom)
    try:
        assert resolve_handler("my_custom_handler_for_test") is my_custom
    finally:
        # Cleanup: re-registration with the same name acts as remove +
        # add, so register a sentinel to "free" the slot for the next
        # test run (avoids cross-test pollution).
        from lionagi.hooks.loader import _REGISTRY

        _REGISTRY.pop("my_custom_handler_for_test", None)


def test_load_hooks_resolves_string_names_to_callables():
    resolved = load_hooks_for_agent(
        {"tool.pre": ["log_tool_call"], "api.post_call": ["log_api_metrics"]}
    )
    assert resolved == {
        HookPoint.TOOL_PRE: [resolve_handler("log_tool_call")],
        HookPoint.API_POST_CALL: [resolve_handler("log_api_metrics")],
    }


@pytest.mark.parametrize("name", ["persist_session_start", "persist_branch_end"])
def test_a_handler_of_the_state_store_is_refused_by_name(name):
    with pytest.raises(KeyError, match="state store of lionagi 1.x"):
        load_hooks_for_agent({"session.start": [name]})


def test_load_hooks_rejects_unknown_hook_point():
    with pytest.raises(ValueError, match="Unknown hook point") as exc_info:
        load_hooks_for_agent({"session.bogus": ["persist_session_start"]})
    assert str(exc_info.value).endswith(f"valid: {sorted(point.value for point in HookPoint)}")


def test_load_hooks_rejects_non_list_value():
    with pytest.raises(ValueError, match="must be a list"):
        load_hooks_for_agent({"session.start": "persist_session_start"})


def test_load_hooks_empty_or_none_returns_empty_map():
    assert load_hooks_for_agent(None) == {}
    assert load_hooks_for_agent({}) == {}


def test_build_session_bus_without_a_profile_has_no_handlers():
    """A session used through the SDK persists nothing by default."""
    bus = build_session_bus(None)
    for point in HookPoint:
        assert bus.handlers_for(point) == []


def test_build_session_bus_profile_handlers_are_the_only_handlers_at_their_point():
    """A profile's list for a point is exactly what that point runs; other points stay empty."""
    bus = build_session_bus(
        {"session.start": ["log_api_metrics"]}  # bogus mapping; just testing override
    )
    assert bus.handlers_for(HookPoint.SESSION_START) == [resolve_handler("log_api_metrics")]
    assert bus.handlers_for(HookPoint.SESSION_END) == []
    assert bus.handlers_for(HookPoint.BRANCH_END) == []


def test_build_session_bus_empty_list_leaves_point_unregistered():
    bus = build_session_bus({"message.add": []})
    assert bus.handlers_for(HookPoint.MESSAGE_ADD) == []
    assert bus.handlers_for(HookPoint.SESSION_START) == []


def test_build_session_bus_adds_handlers_for_non_default_points():
    """Profile may register handlers on points that have no default."""
    bus = build_session_bus({"api.post_call": ["log_api_metrics"], "tool.pre": ["log_tool_call"]})
    assert len(bus.handlers_for(HookPoint.API_POST_CALL)) == 1
    assert len(bus.handlers_for(HookPoint.TOOL_PRE)) == 1


def test_default_hooks_are_empty():
    """ADR-0047, amendment of 2026-11-25: the SDK wires no persistence by default."""
    assert DEFAULT_HOOKS == {}


def test_build_session_bus_returns_fresh_instance_each_call():
    """Each session gets its own bus — no shared state."""
    a = build_session_bus(None)
    b = build_session_bus(None)
    assert a is not b
    assert isinstance(a, HookBus)
    assert isinstance(b, HookBus)


def test_agent_hooks_contract_is_documentation_only_and_caller_owned():
    # The selected contract is intentionally documentation-only: production Session and
    # AgentSpec construction do not consume declarative hook mappings automatically.
    reference = _agent_hooks_contract()

    assert "build_session_bus(agent_hooks=...) is a low-level construction utility" in reference
    assert "callers that explicitly own a Session bus" in reference
    assert (
        "It is not consumed automatically by Session or AgentSpec/profile construction" in reference
    )


def test_artifact_created_is_deprecated_and_has_no_production_emit_site():
    reference = _agent_hooks_contract()
    assert "ARTIFACT_CREATED is retained only for enum compatibility" in reference
    assert "no emit site or payload contract exists" in reference

    emit_sites = []
    for path in (ROOT / "lionagi").rglob("*.py"):
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            if not isinstance(node.func, ast.Attribute) or node.func.attr not in {
                "emit",
                "blocking_emit",
            }:
                continue
            point_args = list(node.args[:1])
            point_args.extend(kw.value for kw in node.keywords if kw.arg == "point")
            for point_arg in point_args:
                is_enum_member = (
                    isinstance(point_arg, ast.Attribute)
                    and point_arg.attr == "ARTIFACT_CREATED"
                    and isinstance(point_arg.value, ast.Name)
                    and point_arg.value.id == "HookPoint"
                )
                is_value = (
                    isinstance(point_arg, ast.Constant) and point_arg.value == "artifact.created"
                )
                if is_enum_member or is_value:
                    emit_sites.append(f"{path.relative_to(ROOT)}:{node.lineno}")

    assert emit_sites == []


import asyncio
import warnings
