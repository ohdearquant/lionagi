# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""The tools of a Branch and those of the plugins (ADR-0088 D3): a name the Branch does not have is looked for
among the plugins, and a tool of its own asks nothing of them."""

from __future__ import annotations

import sys

import pytest

from lionagi import Branch
from lionagi.plugins.registry import PluginRegistry, PluginToolCollisionError
from lionagi.settings import SettingsError

from ._bundles import SETTINGS, trust, turn_off, write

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
    bundle = trust(write(write_plugin, result="hi"))  # its function is called `t`
    tools = _tools()
    assert (await tools.invoke(CALL)).execution.response == "hi"

    first, second = tools.match_tool(CALL).func_tool, tools.match_tool(CALL).func_tool
    assert first.function == "greet"
    assert first is second  # described once
    assert tools.registry == {}  # so that the next call looks again

    write(write_plugin, result="hello")
    trust(bundle)
    assert (await tools.invoke(CALL)).execution.response == "hello"


def test_a_name_that_no_plugin_in_use_has_is_not_registered(write_plugin):
    write(write_plugin)  # not trusted
    for name in ("greet", "ghost"):
        with pytest.raises(ValueError, match=f"Function {name} is not registered"):
            _tools().match_tool(CALL | {"function": name})


@pytest.mark.parametrize("change", [stop[0] for stop in SETTINGS.values()], ids=SETTINGS)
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
    with pytest.raises(PluginToolCollisionError, match=r"'greet'.*'one' in .*'two' in "):
        tools.match_tool(CALL)
    turn_off("two")
    assert tools.match_tool(CALL).func_tool.func_callable() == "one"


async def test_a_tool_of_the_branch_asks_nothing_of_the_plugins(
    write_plugin, plugin_home, monkeypatch
):
    trust(write(write_plugin))
    monkeypatch.setattr(PluginRegistry, "list_plugins", lambda: pytest.fail("it was asked"))
    assert (await _tools(greet).invoke(CALL)).execution.response == "local"


async def test_settings_that_cannot_be_read_end_the_call_that_needs_them_and_no_other(
    write_plugin, plugin_home
):
    trust(write(write_plugin, tool="theirs"))
    (plugin_home / ".lionagi/settings.toml").write_text("not = [toml")
    tools = _tools(greet)
    assert (await tools.invoke(CALL)).execution.response == "local"
    with pytest.raises(SettingsError):
        await tools.invoke(CALL | {"function": "theirs"})
