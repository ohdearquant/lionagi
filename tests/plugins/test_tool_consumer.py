# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""The tools of a Branch and those of the plugins (ADR-0088 D3, D6): a name the Branch does not have is looked
for among the plugins, and a tool of the Branch always wins, which a warning says."""

from __future__ import annotations

import logging
import sys

import pytest

import lionagi.conversation._tools as tools_module
from lionagi import Branch
from lionagi.plugins.registry import PluginRegistry, PluginToolCollisionError

from ._bundles import STOPS, trust, turn_off, write

CALL = {"function": "greet", "arguments": {}}


@pytest.fixture(autouse=True)
def _drop_the_modules_of_plugins():
    before = set(sys.modules)
    yield
    for name in set(sys.modules) - before:
        if name.startswith("_lionagi_plugin_"):
            sys.modules.pop(name, None)


def greet():
    return "local"


def _tools(*tools):
    made = Branch()._action_manager
    for tool in tools:
        made.register_tool(tool)
    return made


async def test_a_tool_of_a_plugin_runs_under_the_name_of_the_manifest(write_plugin):
    trust(write(write_plugin, result="hi"))  # its function is called `t`
    tools = _tools()
    assert (await tools.invoke(CALL)).execution.response == "hi"

    first, second = tools.match_tool(CALL).func_tool, tools.match_tool(CALL).func_tool
    assert first.function == "greet"
    assert first is not second
    assert first.func_callable is second.func_callable
    assert tools.registry == {}  # so that the next call looks again


def test_a_name_that_no_plugin_in_use_has_is_not_registered(write_plugin):
    write(write_plugin)  # not trusted
    for name in ("greet", "ghost"):
        with pytest.raises(ValueError, match=f"Function {name} is not registered"):
            _tools().match_tool(CALL | {"function": name})


@pytest.mark.parametrize("change", [stop[0] for stop in STOPS.values()], ids=STOPS)
def test_a_tool_is_gone_as_soon_as_its_plugin_is_stopped(write_plugin, change):
    bundle = trust(write(write_plugin))
    tools = _tools()
    tools.match_tool(CALL)
    change(bundle)
    with pytest.raises(ValueError, match="Function greet is not registered"):
        tools.match_tool(CALL)


def test_a_tool_of_two_plugins_is_an_error_until_one_is_turned_off(write_plugin):
    for name in ("one", "two"):
        trust(write(write_plugin, name, result=name))
    tools = _tools()
    with pytest.raises(PluginToolCollisionError, match=r"'greet'.*\(one, two\)"):
        tools.match_tool(CALL)
    turn_off("two")
    assert tools.match_tool(CALL).func_tool.func_callable() == "one"


# --- a tool of the Branch with the name of a plugin's tool


@pytest.fixture
def warned(caplog):
    caplog.set_level(logging.WARNING, logger=tools_module.__name__)
    return lambda: [record.getMessage() for record in caplog.records]


def _runs_its_own(tools):
    assert tools.match_tool(CALL).func_tool.func_callable is greet


def test_the_tool_of_the_branch_wins_and_a_warning_says_so_once(write_plugin, warned):
    trust(write(write_plugin))
    tools = _tools(greet)
    for _ in range(2):
        _runs_its_own(tools)
    (told,) = warned()
    assert "'p'" in told and "'greet'" in told


@pytest.mark.parametrize("plugins", [0, 1])
def test_nothing_is_said_where_no_plugin_has_the_name(write_plugin, warned, plugins):
    if plugins:
        trust(write(write_plugin, tool="other"))
    _runs_its_own(_tools(greet))
    assert warned() == []


def test_trusting_a_plugin_is_seen_by_the_next_call(write_plugin, warned):
    bundle = write(write_plugin)
    tools = _tools(greet)
    _runs_its_own(tools)
    assert warned() == []
    trust(bundle)
    _runs_its_own(tools)
    assert len(warned()) == 1


def test_two_plugins_that_collide_do_not_stop_the_tool_of_the_branch(write_plugin, warned):
    for name in ("one", "two"):
        trust(write(write_plugin, name))
    tools = _tools(greet)
    _runs_its_own(tools)
    assert warned() == []
    turn_off("two")  # one is left that has the name
    _runs_its_own(tools)
    assert ["'one'" in told for told in warned()] == [True]


def test_a_change_of_a_bundle_is_seen_within_a_minute(write_plugin, warned, monkeypatch):
    clock = [10.0]
    monkeypatch.setattr(tools_module, "_plugin_shadow_cache_now", lambda: clock[0])
    for name in ("one", "two"):
        trust(write(write_plugin, name))
    tools = _tools(greet)
    _runs_its_own(tools)
    write(write_plugin, "two", result="changed")
    clock[0] += tools_module._PLUGIN_SHADOW_CACHE_SECONDS - 0.5
    _runs_its_own(tools)
    assert warned() == []
    clock[0] += 0.5
    _runs_its_own(tools)
    assert ["'one'" in told for told in warned()] == [True]


def test_the_plugins_are_read_once_for_many_calls(write_plugin, monkeypatch):
    clock, asked = [0.0], []
    resolve = PluginRegistry.resolve_tool_target
    monkeypatch.setattr(tools_module, "_plugin_shadow_cache_now", lambda: clock[0])
    monkeypatch.setattr(
        PluginRegistry, "resolve_tool_target", lambda name: asked.append(name) or resolve(name)
    )
    trust(write(write_plugin))
    tools = _tools(greet)
    for _ in range(100):
        _runs_its_own(tools)
        clock[0] += 0.1
    assert asked == ["greet"]
    PluginRegistry.reset()
    _runs_its_own(tools)
    assert asked == ["greet"] * 2
