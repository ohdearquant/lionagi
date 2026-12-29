# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""The YAML settings and plugin manifests of lionagi 1.x: converted once, never passed over in silence."""

from __future__ import annotations

import logging
import os
import shlex
import subprocess
import sys
from pathlib import PurePosixPath

import pytest
import yaml

from lionagi import Branch, Session
from lionagi.ln import AlcallParams
from lionagi.migration.convert import toml_text
from lionagi.plugins import PluginRegistry, PluginState, discovery, trust
from lionagi.settings import SettingsError, SettingsNotConvertedError, convert_command
from lionagi.testing import TestBranch

MANIFEST = {
    "name": "greeter",
    "version": "0.1.0",
    "description": "Says hi",
    "lionagi": ">=0.0,<100.0",
    "capabilities": {"tools": [{"name": "greet", "target": "tools/impl.py:greet"}]},
}
CODE = "def greet():\n    return 'hi from the plugin'\n"


def add(a: int, b: int) -> int:
    """Add two numbers."""
    return a + b


def _bundle(home, suffix):
    bundle = home / ".lionagi" / "plugins" / "greeter"
    (bundle / "tools").mkdir(parents=True)
    (bundle / "tools" / "impl.py").write_text(CODE)
    text = yaml.safe_dump(MANIFEST) if suffix == ".yaml" else toml_text(MANIFEST)
    (bundle / "plugin").with_suffix(suffix).write_text(text)
    return bundle


def _trusted(bundle):
    """The settings that lionagi 1.6.0 wrote when the bundle above was trusted."""
    record = {
        "manifest": "455c108c10ca7863cf6c8d73ba9285ee471f4988447e51578d9cf2c5022eb50d",
        "targets": {
            "tools/impl.py": "1f45810d52f183c6c51f139ea267e72996a8556f8d5841ffe78b9f954624f5ba"
        },
        "bundle_path": str(bundle.resolve()),
    }
    return {"trusted_plugins": {"greeter": record}}


@pytest.fixture
def warned(monkeypatch, caplog):
    monkeypatch.setattr(discovery, "_named", set())
    caplog.set_level(logging.WARNING, logger=discovery.logger.name)
    return lambda: [r.getMessage() for r in caplog.records if r.name == discovery.logger.name]


def _run(command):
    program, *rest = shlex.split(command)
    assert program == "python"
    done = subprocess.run(
        [sys.executable, *rest], capture_output=True, text=True, check=False, env=dict(os.environ)
    )
    assert done.returncode == 0, done.stdout + done.stderr
    PluginRegistry.reset()


def test_a_plugin_trusted_in_1x_is_trusted_once_both_files_are_converted(plugin_home):
    bundle = _bundle(plugin_home, ".yaml")
    settings = plugin_home / ".lionagi" / "settings.yaml"
    settings.write_text(yaml.safe_dump(_trusted(bundle)))

    (record,) = PluginRegistry.list_plugins()
    assert record.state is PluginState.INVALID
    command = convert_command(bundle / "plugin.yaml")
    assert command in record.error
    _run(command)

    with pytest.raises(SettingsNotConvertedError) as refused:
        PluginRegistry.list_plugins()
    command = convert_command(settings)
    assert command in str(refused.value)
    assert "pip install pyyaml" in str(refused.value)  # what the command needs where 2 is alone
    _run(command)

    (record,) = PluginRegistry.list_plugins()
    assert record.state is PluginState.ACTIVE
    assert (
        PluginRegistry.activate_target("greeter", "tools/impl.py:greet")() == "hi from the plugin"
    )


CALL = {"function": "add", "arguments": {"a": 1, "b": 2}}
NATIVE = {"type": "tool_call", "name": "add", "arguments": {"a": 1, "b": 2}}
WRITTEN = {"type": "structured", "data": {"action_required": True, "action_requests": [CALL]}}


async def _act(branch):
    await branch.act(CALL)


async def _operate(branch):
    await branch.operate(instruction="Add 1 and 2", tools=True, actions=True)


async def _run_tools(branch):
    async for _ in branch.run(instruction="Add 1 and 2", tools=True):
        pass


@pytest.mark.parametrize("unread", ["settings.yaml", "settings.toml", "a link to nothing"])
@pytest.mark.parametrize("ask", [_act, _operate, _run_tools])
async def test_a_tool_call_ends_its_operation_while_the_settings_cannot_be_read(
    plugin_home, ask, unread
):
    _bundle(plugin_home, ".toml")
    if unread == "a link to nothing":
        unread = "settings.toml"
        (plugin_home / ".lionagi" / unread).symlink_to(plugin_home / "nothing")
    else:
        (plugin_home / ".lionagi" / unread).write_text("plugins: {}\n")
    asks = WRITTEN if ask is _operate else NATIVE
    branch = TestBranch.from_responses([asks, {"type": "text", "content": "never asked"}])
    branch.register_tools([add])
    with pytest.raises(SettingsError) as refused:
        await ask(branch)
    assert str(plugin_home / ".lionagi" / unread) in str(refused.value)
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
    plugin_home, params
):
    _bundle(plugin_home, ".toml")
    (plugin_home / ".lionagi" / "settings.yaml").write_text("plugins: {}\n")
    branch = Branch(tools=[add])
    with pytest.raises(SettingsNotConvertedError):
        await branch.act(CALL, call_params=params)


async def test_a_tool_that_raises_a_settings_error_of_its_own_is_told_as_any_other(plugin_home):
    def broken():
        """Fail."""
        raise SettingsError("the tool's own")

    branch = Branch(tools=[broken])
    (answer,) = await branch.act({"function": "broken", "arguments": {}})
    assert answer.output is None
    assert "the tool's own" in str(branch.messages[-1].to_dict())


async def test_without_a_plugin_the_settings_of_1x_stop_nothing(plugin_home):
    (plugin_home / ".lionagi").mkdir()
    (plugin_home / ".lionagi" / "settings.yaml").write_text("hooks: {}\n")
    (answer,) = await Branch(tools=[add]).act(CALL)
    assert answer.output == 3


async def test_a_bundle_with_the_old_manifest_alone_is_named_once_and_stops_no_other_tool(
    plugin_home, warned
):
    bundle = _bundle(plugin_home, ".yaml")
    (plugin_home / ".lionagi" / "settings.yaml").write_text(yaml.safe_dump(_trusted(bundle)))
    branch = Branch(tools=[add])
    for _ in range(2):
        PluginRegistry.reset()
        (answer,) = await branch.act(CALL)
        assert answer.output == 3
    (message,) = warned()
    assert convert_command(bundle / "plugin.yaml") in message


def test_a_trust_record_with_an_empty_key_asks_for_trust_again_once_converted(plugin_home):
    bundle = plugin_home / ".lionagi" / "plugins" / "quiet"
    bundle.mkdir(parents=True)
    manifest = {**MANIFEST, "name": "quiet", "capabilities": {}}
    (bundle / "plugin.toml").write_text(toml_text(manifest))
    (found,) = discovery.discover_plugins()
    hashes = trust.compute_trust_hashes(found)
    assert hashes["targets"] == {}  # a plugin that declares no file
    record = {"manifest": hashes["manifest"], "targets": None, "bundle_path": str(bundle.resolve())}
    settings = plugin_home / ".lionagi" / "settings.yaml"
    settings.write_text(yaml.safe_dump({"trusted_plugins": {"quiet": record}}))
    _run(convert_command(settings))
    (listed,) = PluginRegistry.list_plugins()
    assert listed.state is PluginState.UNTRUSTED


def test_a_plugin_turned_off_by_an_empty_enabled_is_off_once_converted(plugin_home):
    bundle = _bundle(plugin_home, ".toml")
    settings = plugin_home / ".lionagi" / "settings.yaml"
    settings.write_text(yaml.safe_dump(_trusted(bundle)) + "plugins:\n  greeter:\n    enabled:\n")
    _run(convert_command(settings))
    (record,) = PluginRegistry.list_plugins()
    assert record.state is PluginState.DISABLED


@pytest.mark.parametrize(
    ("platform", "quoted"),
    [("linux", "'/a b' '/a b/plugin.yaml'"), ("win32", '"/a b" "/a b/plugin.yaml"')],
)
def test_the_command_is_quoted_for_the_shell_it_is_pasted_into(monkeypatch, platform, quoted):
    monkeypatch.setattr(sys, "platform", platform)
    command = convert_command(PurePosixPath("/a b/plugin.yaml"))
    assert command == f"python -m lionagi.migration convert --output-dir {quoted}"


@pytest.mark.parametrize("name", ["settings.yaml", "settings.toml"])
def test_a_settings_file_of_a_project_is_named_and_turns_nothing_off(
    plugin_home, monkeypatch, warned, name
):
    bundle = _bundle(plugin_home, ".toml")
    user_file = plugin_home / ".lionagi" / "settings.toml"
    user_file.write_text(toml_text(_trusted(bundle)))
    project = plugin_home / "project"
    file = project / ".lionagi" / name
    file.parent.mkdir(parents=True)
    off = {"plugins": {"greeter": {"enabled": False}}}
    file.write_text(yaml.safe_dump(off) if name.endswith("yaml") else toml_text(off))
    monkeypatch.chdir(project)

    for _ in range(2):
        PluginRegistry.reset()
        assert PluginRegistry.get("greeter").state is PluginState.ACTIVE
    (message,) = warned()
    assert str(file) in message and str(user_file) in message
    assert "[plugins.<name>]" in message

    # What the message says to do turns the plugin off.
    user_file.write_text(toml_text(_trusted(bundle) | off))
    PluginRegistry.reset()
    assert PluginRegistry.get("greeter").state is PluginState.DISABLED


@pytest.mark.parametrize("where", ["home", "lionagi-home"])
def test_the_users_own_settings_file_is_not_named(plugin_home, monkeypatch, warned, where):
    directory = plugin_home / ".lionagi"
    if where == "lionagi-home":
        directory = plugin_home / "project" / ".lionagi"
        monkeypatch.setenv("LIONAGI_HOME", str(directory))
    directory.mkdir(parents=True)
    monkeypatch.chdir(directory.parent)
    (directory / "settings.toml").write_text("")
    (directory / "settings.yaml").write_text("")
    assert PluginRegistry.list_plugins() == []
    assert warned() == []
