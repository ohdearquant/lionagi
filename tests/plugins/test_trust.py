# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""The trust of a plugin: a hash of its manifest and of each file it declares, in the settings of the user."""

from __future__ import annotations

import hashlib
import json

import pytest

from lionagi.plugins import PluginRegistry, PluginState
from lionagi.plugins._user_settings import read_user_settings, user_settings_path
from lionagi.plugins.discovery import discover_plugins
from lionagi.plugins.trust import build_trust_disclosure, trust_plugin

from ._bundles import RANGE, TARGET, manifest, set_record, trust, write


def _state():
    PluginRegistry.reset()
    (record,) = PluginRegistry.list_plugins()
    return record.state


def test_trust_is_recorded_in_the_settings_of_the_user(write_plugin, plugin_home):
    bundle = trust(write(write_plugin))
    assert _state() is PluginState.ACTIVE
    assert (plugin_home / ".lionagi/settings.toml").is_file()
    record = read_user_settings()["trusted_plugins"]["p"]
    assert set(record) == {"manifest", "targets"}
    assert record["targets"] == {
        "tools/t.py": hashlib.sha256((bundle / "tools/t.py").read_bytes()).hexdigest()
    }


def test_what_1x_trusted_is_not_trusted(write_plugin, plugin_home):
    trust(write(write_plugin))
    (plugin_home / ".lionagi/settings.yaml").write_text(json.dumps(read_user_settings()))  # is YAML
    (plugin_home / ".lionagi/settings.toml").unlink()
    assert _state() is PluginState.UNTRUSTED


def test_a_comment_in_the_manifest_changes_nothing(write_plugin):
    bundle = trust(write(write_plugin))
    (bundle / "plugin.toml").write_text("# a comment\n\n" + manifest())
    assert _state() is PluginState.ACTIVE


def test_a_plugin_without_a_file_it_declares_cannot_be_trusted(write_plugin):
    bundle = write(write_plugin)
    (bundle / "tools/t.py").unlink()
    with pytest.raises(FileNotFoundError, match=r"'p'.*tools/t\.py"):
        trust(bundle)
    assert read_user_settings() == {}


def test_a_plugin_whose_file_is_a_link_to_itself_stops_no_other(write_plugin):
    bundle = write(write_plugin)
    (bundle / "tools/t.py").unlink()
    (bundle / "tools/t.py").symlink_to("t.py")
    trust(write(write_plugin, "q"))
    PluginRegistry.reset()
    states = {record.name: record.state for record in PluginRegistry.list_plugins()}
    assert states == {"p": PluginState.UNTRUSTED, "q": PluginState.ACTIVE}
    with pytest.raises(FileNotFoundError, match=r"'p'.*tools/t\.py"):
        trust(bundle)


def test_what_is_added_to_a_record_by_hand_is_not_ignored(write_plugin):
    trust(write(write_plugin))
    path = user_settings_path()
    text = path.read_text()
    assert "[trusted_plugins.p]\n" in text
    path.write_text(text.replace("[trusted_plugins.p]\n", "[trusted_plugins.p]\nenabled = false\n"))
    assert _state() is PluginState.CHANGED


def test_all_that_a_plugin_declares_is_shown_before_it_is_trusted(write_plugin):
    tools = (("greet", TARGET), ("part", "lib/part.py:run"))
    files = ("tools/t.py", "lib/part.py")
    write_plugin(
        "p", 'description = "d"\n' + manifest(tools=tools), files=dict.fromkeys(files, "x")
    )
    (plugin,) = discover_plugins()
    shown = build_trust_disclosure(plugin)
    assert shown == {
        "name": "p",
        "version": "0.1.0",
        "description": "d",
        "lionagi": RANGE,
        "tools": [{"name": name, "target": target} for name, target in tools],
    }
    assert trust_plugin(plugin) == shown
    assert set(read_user_settings()["trusted_plugins"]["p"]["targets"]) == set(files)


def test_the_trust_of_one_plugin_leaves_that_of_another(write_plugin):
    set_record("other", {"manifest": "a", "targets": {}})
    trust(write(write_plugin))
    assert set(read_user_settings()["trusted_plugins"]) == {"other", "p"}
