# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""The trust of a plugin: a hash of its manifest and of each file it declares, in the settings of the user."""

from __future__ import annotations

import hashlib
import shutil

import pytest

from lionagi.plugins._user_settings import locked_user_settings
from lionagi.plugins.discovery import discover_plugins
from lionagi.plugins.registry import PluginState
from lionagi.plugins.trust import (
    TrustState,
    build_trust_disclosure,
    gc_trust_records,
    read_trusted_plugins,
    trust_plugin,
    trust_state,
)

from ._bundles import RANGE, STOPS, manifest, trust, write

CHANGES = {name: stop[0] for name, stop in STOPS.items() if stop[1] is PluginState.CHANGED}


def _trust_state():
    (plugin,) = discover_plugins()
    return trust_state(plugin)


def test_trust_is_recorded_in_the_settings_of_the_user(write_plugin, plugin_home):
    bundle = write(write_plugin)
    assert _trust_state() is TrustState.UNTRUSTED
    trust(bundle)
    assert _trust_state() is TrustState.TRUSTED

    assert (plugin_home / ".lionagi/settings.toml").is_file()
    record = read_trusted_plugins()["p"]
    assert record["bundle_path"] == str(bundle.resolve())
    assert record["targets"] == {
        file: hashlib.sha256((bundle / file).read_bytes()).hexdigest()
        for file in ("tools/t.py", "agents/a.md", "playbooks/a.playbook.yaml")
    }


@pytest.mark.parametrize("change", CHANGES.values(), ids=CHANGES)
def test_a_plugin_that_changed_is_no_longer_trusted(write_plugin, change):
    change(trust(write(write_plugin)))
    assert _trust_state() is TrustState.CHANGED


def test_a_comment_in_the_manifest_changes_nothing(write_plugin):
    bundle = trust(write(write_plugin))
    (bundle / "plugin.toml").write_text("# a comment\n\n" + manifest())
    assert _trust_state() is TrustState.TRUSTED


def test_a_plugin_without_a_file_it_declares_cannot_be_trusted(write_plugin):
    bundle = write(write_plugin)
    (bundle / "tools/t.py").unlink()
    with pytest.raises(FileNotFoundError, match=r"'p'.*tools/t\.py"):
        trust(bundle)
    assert read_trusted_plugins() == {}


def test_all_that_a_plugin_declares_is_shown_before_it_is_trusted(write_plugin):
    lists = 'agents = ["a.md"]\nplaybooks = ["b.playbook.yaml"]\npacks = ["c.yaml"]'
    more = """
[[capabilities.providers]]
module = "d.py"

[[capabilities.hooks_external.PreToolUse]]
matcher = "web_search"

[[capabilities.hooks_external.PreToolUse.hooks]]
command = ["hooks/guard", "--strict", "--limit=5"]
"""
    files = ("tools/t.py", "a.md", "b.playbook.yaml", "c.yaml", "d.py", "hooks/guard")
    write_plugin(
        "p", 'description = "d"\n' + manifest(lists=lists) + more, files=dict.fromkeys(files, "x")
    )
    (plugin,) = discover_plugins()
    shown = build_trust_disclosure(plugin)
    assert shown == {
        "name": "p",
        "version": "0.1.0",
        "description": "d",
        "lionagi": RANGE,
        "tools": [{"name": "greet", "target": "tools/t.py:t"}],
        "hooks_external": [
            {
                "event": "PreToolUse",
                "matcher": "web_search",
                "argv": ["hooks/guard", "--strict", "--limit=5"],
            }
        ],
        "agents": ["a.md"],
        "playbooks": ["b.playbook.yaml"],
        "providers": ["d.py"],
        "packs": ["c.yaml"],
    }
    assert trust_plugin(plugin) == shown
    assert set(read_trusted_plugins()["p"]["targets"]) == set(files)


# --- the records of plugins that are gone (ADR-0088 D7)


@pytest.mark.parametrize("has_path", [True, False])  # a record of an early version has no path
@pytest.mark.parametrize("what", ["stays", "gone"])
def test_the_record_of_a_plugin_goes_with_its_folder(write_plugin, has_path, what):
    bundle = trust(write(write_plugin))
    trust(write(write_plugin, "other"))
    if not has_path:
        with locked_user_settings() as settings:
            del settings["trusted_plugins"]["p"]["bundle_path"]
    if what == "gone":
        shutil.rmtree(bundle)

    gone = ["p"] if what == "gone" else []
    assert gc_trust_records(discover_plugins()) == gone
    assert set(read_trusted_plugins()) == {"p", "other"} - set(gone)
    assert gc_trust_records(discover_plugins()) == []

    write(write_plugin)  # the same files again: trusted only where the record stayed
    plugin = next(d for d in discover_plugins() if d.dir_name == "p")
    assert trust_state(plugin) is (TrustState.UNTRUSTED if gone else TrustState.TRUSTED)


def test_a_manifest_that_cannot_be_read_now_is_not_a_plugin_that_is_gone(write_plugin):
    bundle = trust(write(write_plugin))
    (bundle / "plugin.toml").write_text("not = [toml")
    (plugin,) = discover_plugins()
    assert plugin.manifest is None
    assert gc_trust_records([plugin]) == []
    assert "p" in read_trusted_plugins()


@pytest.mark.parametrize("trusted", [None, "no table"])
def test_where_nothing_is_trusted_nothing_is_removed(plugin_home, trusted):
    if trusted is not None:
        with locked_user_settings() as settings:
            settings["trusted_plugins"] = trusted
    assert gc_trust_records([]) == []
    assert read_trusted_plugins() == {}
