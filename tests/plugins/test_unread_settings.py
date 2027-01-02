# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Settings that cannot be read end the operation that asked for them, and no model is told."""

from __future__ import annotations

import pytest

from lionagi import Branch
from lionagi.ln import AlcallParams
from lionagi.settings import SettingsError

from ._bundles import trust, write

CALL = {"function": "greet", "arguments": {}}


async def _act(branch):
    await branch.act(CALL)


async def _operate(branch):
    await branch.operate(instruction="Greet", tools="greet", actions=True)


@pytest.mark.parametrize("unread", ["no TOML", "a link to nothing"])
@pytest.mark.parametrize("ask", [_act, _operate])
async def test_a_call_of_a_plugins_tool_ends_its_operation_while_the_settings_cannot_be_read(
    write_plugin, plugin_home, ask, unread
):
    trust(write(write_plugin))
    settings = plugin_home / ".lionagi/settings.toml"
    asked = []

    def breaks(messages):
        asked.append(messages)
        if unread == "a link to nothing":
            settings.unlink()
            settings.symlink_to(plugin_home / "nothing")
        else:
            settings.write_text("plugins: {}\n")
        return "<lact c>greet()</lact>"

    branch = Branch(chat_model=breaks)
    if ask is _act:
        breaks(None)
    with pytest.raises(SettingsError) as refused:
        await ask(branch)
    assert str(settings) in str(refused.value)
    assert not any(str(plugin_home) in str(message.to_dict()) for message in branch.messages)
    assert len(asked) == 1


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
    with pytest.raises(SettingsError):
        await Branch().act(CALL, call_params=params)


async def test_a_tool_that_raises_a_settings_error_of_its_own_is_told_as_any_other(plugin_home):
    def broken():
        """Fail."""
        raise SettingsError("the tool's own")

    branch = Branch(tools=[broken])
    (answer,) = await branch.act({"function": "broken", "arguments": {}})
    assert answer.output["error"] == "the tool's own"
    assert "the tool's own" in str(branch.messages[-1].to_dict())


async def test_without_a_plugin_settings_that_cannot_be_read_are_no_error(plugin_home):
    (plugin_home / ".lionagi").mkdir()
    (plugin_home / ".lionagi/settings.toml").write_text("hooks: {}\n")
    (answer,) = await Branch().act(CALL)
    assert answer.output["error"] == "Function greet is not registered."
