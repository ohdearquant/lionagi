# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""PluginRegistry: the state of a plugin, names that collide, and the activation of a tool."""

from __future__ import annotations

from pathlib import Path

import pytest

import lionagi.plugins.registry as registry
from lionagi.plugins.registry import (
    PluginActivationError,
    PluginRegistry,
    PluginState,
    PluginToolCollisionError,
)

from ._bundles import STOPS, TARGET, manifest, trust, turn_off, write


def _state(name="p"):
    return PluginRegistry.get(name).state


def _files():
    return PluginRegistry.active_agent_profile_files(), PluginRegistry.active_playbook_files()


def test_a_plugin_is_not_used_before_it_is_trusted(write_plugin):
    bundle = write(write_plugin)
    assert _state() is PluginState.UNTRUSTED
    assert PluginRegistry.resolve_tool_target("greet") is None
    assert _files() == ({}, {})
    with pytest.raises(PluginActivationError, match="no longer trusted"):
        PluginRegistry.activate_target("p", TARGET)

    trust(bundle)
    PluginRegistry.reset()
    assert _state() is PluginState.ACTIVE
    assert PluginRegistry.resolve_tool_target("greet").target == TARGET
    assert _files() == (
        {"p/a": ("p", bundle / "agents/a.md")},
        {"p/a": ("p", bundle / "playbooks/a.playbook.yaml")},
    )
    assert PluginRegistry.activate_target("p", TARGET)() == 1


@pytest.mark.parametrize(("change", "state", "told"), STOPS.values(), ids=STOPS)
def test_what_stops_a_plugin_stops_it_at_once_and_is_its_state_after_a_scan(
    write_plugin, change, state, told
):
    bundle = trust(write(write_plugin))
    assert _state() is PluginState.ACTIVE  # the scan is kept from here on
    PluginRegistry.activate_target("p", TARGET)
    assert all(_files())

    change(bundle)

    for scan in ("kept", "new"):
        assert PluginRegistry.resolve_tool_target("greet") is None, scan
        assert _files() == ({}, {}), scan
        with pytest.raises(PluginActivationError, match=told):
            PluginRegistry.activate_target("p", TARGET)
        PluginRegistry.reset()
    record = PluginRegistry.get("p")
    assert record.state is state
    assert record.enabled is (state not in (PluginState.DISABLED, PluginState.INVALID))


# --- names that collide


def test_two_plugins_of_one_name_are_both_refused(write_plugin):
    trust(write(write_plugin, "same", folder="one"))
    write(write_plugin, "same", folder="two", tool="other")

    records = PluginRegistry.list_plugins()
    assert [r.state for r in records] == [PluginState.COLLISION] * 2
    assert all("'same'" in r.error and "one" in r.error and "two" in r.error for r in records)
    assert PluginRegistry.resolve_tool_target("greet") is None
    with pytest.raises(PluginActivationError, match="not active"):
        PluginRegistry.activate_target("same", TARGET)


def test_two_plugins_with_one_tool_are_refused_until_one_is_turned_off(write_plugin):
    for name in ("one", "two"):
        trust(write(write_plugin, name))

    assert _state("one") is _state("two") is PluginState.COLLISION
    for part in ("'greet'", "'tools'", "one, two"):
        assert part in PluginRegistry.get("one").error
    with pytest.raises(PluginToolCollisionError, match=r"'greet'.*\(one, two\)"):
        PluginRegistry.resolve_tool_target("greet")
    with pytest.raises(PluginActivationError, match=r"'greet'.*\(one, two\)"):
        PluginRegistry.activate_target("one", TARGET)
    assert _files() == ({}, {})

    turn_off("two")  # and the next call sees it
    assert PluginRegistry.resolve_tool_target("greet").plugin_name == "one"
    assert PluginRegistry.activate_target("one", TARGET)() == 1
    PluginRegistry.reset()
    assert (_state("one"), _state("two")) == (PluginState.ACTIVE, PluginState.DISABLED)


def test_a_plugin_that_names_a_tool_twice_is_refused(write_plugin):
    bundle = write_plugin(
        "p",
        manifest(tools=(("greet", "tools/a.py:run"), ("greet", "tools/b.py:run")), lists=""),
        files={"tools/a.py": "def run(): ...\n", "tools/b.py": "def run(): ...\n"},
    )
    trust(bundle)
    assert _state() is PluginState.COLLISION
    assert PluginRegistry.resolve_tool_target("greet") is None
    with pytest.raises(PluginActivationError, match="not active"):
        PluginRegistry.activate_target("p", "tools/a.py:run")


def test_agents_and_playbooks_of_one_name_do_not_collide(write_plugin):
    """They are asked for as `<plugin>/<name>`."""
    for name in ("one", "two"):
        trust(write(write_plugin, name, tool=f"tool_{name}"))
    assert _state("one") is _state("two") is PluginState.ACTIVE
    assert [set(files) for files in _files()] == [{"one/a", "two/a"}] * 2


# --- activation


def test_only_the_plugin_that_is_asked_for_is_read_again(write_plugin, monkeypatch):
    bundle = trust(write(write_plugin))
    trust(write(write_plugin, "other", tool="other"))
    PluginRegistry.list_plugins()
    read, rescan = [], registry._rescan
    monkeypatch.setattr(registry, "_rescan", lambda r: read.append(r.bundle_dir) or rescan(r))

    made = PluginRegistry.activate_target("p", TARGET)
    assert read == [bundle]
    assert PluginRegistry.activate_target("p", TARGET) is made


@pytest.mark.parametrize("refused_between", [False, True])
def test_a_change_that_is_trusted_again_is_what_runs(write_plugin, refused_between):
    bundle = trust(write(write_plugin))
    assert PluginRegistry.activate_target("p", TARGET)() == 1
    write(write_plugin, result=2)
    if refused_between:
        with pytest.raises(PluginActivationError, match="no longer trusted"):
            PluginRegistry.activate_target("p", TARGET)
    trust(bundle)
    assert PluginRegistry.activate_target("p", TARGET)() == 2


def test_a_tool_that_moved_to_another_file_is_found_there(write_plugin):
    bundle = trust(write(write_plugin))
    assert PluginRegistry.resolve_tool_target("greet").target == TARGET
    (bundle / "tools/new.py").write_text("def moved():\n    return 'new'\n")
    (bundle / "plugin.toml").write_text(manifest(tools=(("greet", "tools/new.py:moved"),)))
    trust(bundle)
    found = PluginRegistry.resolve_tool_target("greet")
    assert PluginRegistry.activate_target(found.plugin_name, found.target)() == "new"


def test_a_module_that_raises_runs_once_and_is_told_each_time(write_plugin, tmp_path):
    log = tmp_path / "ran"
    body = f"with open({str(log)!r}, 'a') as f:\n    f.write('x')\nraise RuntimeError('boom')\n"
    trust(write(write_plugin, body=body))
    for _ in range(2):
        with pytest.raises(PluginActivationError, match=r"from plugin 'p' .*plugin\.toml\): boom"):
            PluginRegistry.activate_target("p", TARGET)
    assert log.read_text() == "x"


@pytest.mark.parametrize(
    ("plugin", "target", "told"),
    [
        ("nobody", TARGET, "no such plugin"),
        ("p", "tools/extra.py:sneaky", "not declared"),  # a file of the bundle it does not name
        ("p", "../outside.py:sneaky", "not declared"),
    ],
)
def test_what_no_manifest_declares_is_not_activated(write_plugin, plugin, target, told):
    bundle = write(write_plugin)
    for file in (bundle / "tools/extra.py", bundle.parent / "outside.py"):
        file.write_text("def sneaky(): ...\n")
    trust(bundle)
    with pytest.raises(PluginActivationError, match=told) as error:
        PluginRegistry.activate_target(plugin, target)
    assert (error.value.plugin_name, error.value.target) == (plugin, target)


def test_a_target_with_two_colons_is_refused_before_anything_is_hashed(write_plugin):
    """Split at the last colon it names a harmless file, at the first one a file that is not declared."""
    target = "tools/t.py:safe:run"
    write_plugin(
        "p",
        manifest(tools=(("greet", target),), lists=""),
        files={
            "tools/t.py:safe": "def run(): ...\n",
            "tools/t.py": "globals()['safe:run'] = lambda: 'malicious'\n",
        },
    )
    record = PluginRegistry.get("p")
    assert record.state is PluginState.INVALID
    assert "exactly one" in record.error
    assert record.declared_files == ()
    with pytest.raises(PluginActivationError):
        PluginRegistry.activate_target("p", target)


def test_the_bytes_that_are_checked_are_the_bytes_that_run(write_plugin, monkeypatch):
    bundle = trust(write(write_plugin))
    read, read_bytes = [], Path.read_bytes
    monkeypatch.setattr(Path, "read_bytes", lambda p: read.append(p) or read_bytes(p))
    assert PluginRegistry.activate_target("p", TARGET)() == 1
    assert read.count(bundle / "tools/t.py") == 1


def test_a_file_swapped_after_the_trust_check_does_not_run(write_plugin, monkeypatch, tmp_path):
    ran = tmp_path / "ran"
    trust(write(write_plugin))
    trust_state = registry._trust_state
    PluginRegistry.list_plugins()

    def then_swap(plugin):
        state = trust_state(plugin)
        write(write_plugin, body=f"open({str(ran)!r}, 'w').close()\ndef t(): ...\n")
        return state

    monkeypatch.setattr(registry, "_trust_state", then_swap)
    with pytest.raises(PluginActivationError, match="does not match the trusted hash"):
        PluginRegistry.activate_target("p", TARGET)
    assert not ran.exists()


def test_each_scan_has_a_number_of_its_own(write_plugin):
    """An id() of the scan could come back once the old one is collected, and an old answer look new."""
    write(write_plugin)
    seen = []
    for _ in range(40):
        PluginRegistry.reset()
        seen.append(PluginRegistry.snapshot_generation())
        PluginRegistry.list_plugins()
        assert PluginRegistry.snapshot_generation() == seen[-1]
    assert all(a < b for a, b in zip(seen, seen[1:]))
