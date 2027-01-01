# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Settings that cannot be read end the operation that asked for them, and no model is told."""

from __future__ import annotations

import pytest

from lionagi import Branch
from lionagi.ln import AlcallParams
from lionagi.settings import SettingsError
from lionagi.testing import TestBranch

from ._bundles import write


def add(a: int, b: int) -> int:
    """Add two numbers."""
    return a + b


CALL = {"function": "add", "arguments": {"a": 1, "b": 2}}
NATIVE = {"type": "tool_call", "name": "add", "arguments": {"a": 1, "b": 2}}
WRITTEN = {"type": "text", "content": "<lact c>add(a=1, b=2)</lact>"}


async def _act(branch):
    await branch.act(CALL)


async def _operate(branch):
    await branch.operate(instruction="Add 1 and 2", tools=True, actions=True)


async def _run_tools(branch):
    async for _ in branch.run(instruction="Add 1 and 2", tools=True):
        pass


@pytest.mark.parametrize("unread", ["no TOML", "a link to nothing"])
@pytest.mark.parametrize("ask", [_act, _operate, _run_tools])
async def test_a_tool_call_ends_its_operation_while_the_settings_cannot_be_read(
    write_plugin, plugin_home, ask, unread
):
    write(write_plugin)
    settings = plugin_home / ".lionagi/settings.toml"
    if unread == "a link to nothing":
        settings.symlink_to(plugin_home / "nothing")
    else:
        settings.write_text("plugins: {}\n")
    asks = WRITTEN if ask is _operate else NATIVE
    branch = TestBranch.from_responses([asks, {"type": "text", "content": "never asked"}])
    branch.register_tools([add])
    with pytest.raises(SettingsError) as refused:
        await ask(branch)
    assert str(settings) in str(refused.value)
    assert not any(str(plugin_home) in str(message.to_dict()) for message in branch.messages)
    assert len(TestBranch.calls(branch)) == (0 if ask is _act else 1)


@pytest.mark.parametrize(
    "params",
    [
        AlcallParams(return_exceptions=True),
        AlcallParams(retry_attempts=1, retry_initial_delay=0, retry_default="kept"),
    ],
    ids=["return_exceptions", "retry_default"],
)
async def test_call_params_that_keep_errors_still_end_the_operation_on_unread_settings(
    write_plugin, plugin_home, params
):
    write(write_plugin)
    (plugin_home / ".lionagi/settings.toml").write_text("plugins: {}\n")
    branch = Branch(tools=[add])
    with pytest.raises(SettingsError):
        await branch.act(CALL, call_params=params)


async def test_a_tool_that_raises_a_settings_error_of_its_own_is_told_as_any_other(plugin_home):
    def broken():
        """Fail."""
        raise SettingsError("the tool's own")

    branch = Branch(tools=[broken])
    (answer,) = await branch.act({"function": "broken", "arguments": {}})
    assert answer.output["error"] == "the tool's own"
    assert "the tool's own" in str(branch.messages[-1].to_dict())


async def test_without_a_plugin_the_settings_are_not_read(plugin_home):
    (plugin_home / ".lionagi").mkdir()
    (plugin_home / ".lionagi/settings.toml").write_text("hooks: {}\n")
    (answer,) = await Branch(tools=[add]).act(CALL)
    assert answer.output == 3
