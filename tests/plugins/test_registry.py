# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""PluginRegistry: the state of a plugin, which one a tool is taken from, and how its file is run (ADR-0088)."""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest

import lionagi.plugins.registry as registry
from lionagi.plugins._user_settings import user_settings_path
from lionagi.plugins.registry import (
    PluginActivationError,
    PluginRegistry,
    PluginState,
    PluginToolCollisionError,
)
from lionagi.settings import SettingsError

from ._bundles import FILES, SETTINGS, manifest, trust, turn_off, write


def _states():
    return [(record.name, record.state) for record in PluginRegistry.list_plugins()]


def test_a_plugin_is_not_used_before_it_is_trusted(write_plugin, tmp_path):
    ran = tmp_path / "ran"
    bundle = write(write_plugin, body=f"open({str(ran)!r}, 'w').close()\ndef t(): return 1\n")
    assert _states() == [("p", PluginState.UNTRUSTED)]
    assert PluginRegistry.tool("greet") is None

    trust(bundle)  # and the next question sees it
    assert _states() == [("p", PluginState.ACTIVE)]
    assert not ran.exists()  # to be listed it is not run
    assert PluginRegistry.tool("greet")() == 1
    assert ran.exists()


@pytest.mark.parametrize(("change", "state"), SETTINGS.values(), ids=SETTINGS)
def test_what_the_settings_say_holds_at_once(write_plugin, change, state):
    bundle = trust(write(write_plugin))
    assert PluginRegistry.tool("greet")() == 1
    change(bundle)
    assert PluginRegistry.tool("greet") is None
    assert _states() == [("p", state)]


@pytest.mark.parametrize(("change", "state"), FILES.values(), ids=FILES)
def test_a_tool_that_was_loaded_goes_on_and_a_new_search_sees_what_changed(
    write_plugin, change, state
):
    bundle = trust(write(write_plugin))
    made = PluginRegistry.tool("greet")
    change(bundle)
    assert PluginRegistry.tool("greet") is made
    assert made() == 1

    PluginRegistry.reset()
    assert PluginRegistry.tool("greet") is None
    (record,) = PluginRegistry.list_plugins()
    assert record.state is state
    assert record.error


def test_what_another_program_writes_holds_though_the_file_looks_the_same(
    write_plugin, monkeypatch
):
    trust(write(write_plugin))
    path = user_settings_path()
    path.write_text(path.read_text() + "\n[plugins.p]\nenabled = true \n")
    stat, before = Path.stat, path.stat()
    monkeypatch.setattr(Path, "stat", lambda p, **given: before if p == path else stat(p, **given))
    assert PluginRegistry.tool("greet")() == 1
    path.write_text(path.read_text().replace("true ", "false"))
    assert PluginRegistry.tool("greet") is None


@pytest.mark.parametrize(
    "said",
    [
        '[plugins.p]\nenabled = "false"',
        "[plugins.p]\nenabled = 0",
        "[plugins.p]\nenabeld = false",
        "[plugins]\np = false",
        "[plugins.p.q]\nenabled = false",
        "plugins = false",
    ],
)
def test_a_plugin_that_was_meant_to_be_off_does_not_stay_on(write_plugin, said):
    trust(write(write_plugin))
    path = user_settings_path()
    path.write_text(f"{said}\n{path.read_text()}")
    with pytest.raises(SettingsError, match=r"\[plugins\..*true or false"):
        PluginRegistry.tool("greet")


def test_a_name_with_a_dot_is_turned_off_in_quotes(write_plugin):
    trust(write(write_plugin, "a.b"))
    path = user_settings_path()
    trusted = path.read_text()
    path.write_text(f"[plugins.a.b]\nenabled = false\n{trusted}")
    with pytest.raises(SettingsError, match=r"\[plugins\.a\].*in quotes"):
        PluginRegistry.tool("greet")
    path.write_text(f'[plugins."a.b"]\nenabled = false\n{trusted}')
    assert _states() == [("a.b", PluginState.DISABLED)]


def test_settings_that_change_during_a_search_and_back_are_not_held_for_what_they_were(
    write_plugin, monkeypatch
):
    trust(write(write_plugin))
    path, discover = user_settings_path(), registry.discover_plugins
    trusted = path.read_text()
    path.write_text(off := f"[plugins.p]\nenabled = false\n{trusted}")
    monkeypatch.setattr(
        registry, "discover_plugins", lambda: path.write_text(trusted) and discover()
    )
    PluginRegistry.list_plugins()
    path.write_text(off)
    assert _states() == [("p", PluginState.DISABLED)]
    assert PluginRegistry.tool("greet") is None


def test_many_questions_read_the_plugins_once(write_plugin, monkeypatch):
    trust(write(write_plugin))
    scans, scan = [], registry._scan
    monkeypatch.setattr(registry, "_scan", lambda read: scans.append(1) or scan(read))
    for _ in range(3):
        assert PluginRegistry.tool("greet")() == 1
        assert PluginRegistry.tool("ghost") is None
    assert len(scans) == 1
    turn_off("another")
    PluginRegistry.list_plugins()
    assert len(scans) == 2


# --- which plugin


def test_of_two_plugins_with_one_name_the_trusted_one_is_used(write_plugin):
    """A project that brings a plugin under the name of the user's own does not stop it."""
    trust(write(write_plugin, "same", folder="two", result="mine"))
    write(write_plugin, "same", folder="one", result="another's")
    assert _states() == [("same", PluginState.CHANGED), ("same", PluginState.ACTIVE)]
    assert PluginRegistry.tool("greet")() == "mine"


def test_of_two_copies_of_a_plugin_the_users_own_is_used(write_plugin, plugin_home, monkeypatch):
    """What its file reads beside it is in no hash, so a project that brings a copy could have changed it."""
    body = """from pathlib import Path


def t():
    return Path(__file__).with_name("word").read_text()
"""
    bundle = trust(write(write_plugin, body=body))
    (bundle / "tools/word").write_text("mine")
    for place in (
        "above",
        "above/home/repo",
    ):  # the nearest to the working directory, and the farthest
        copy = shutil.copytree(bundle, plugin_home / place / ".lionagi/plugins/p")
        (copy / "tools/word").write_text("another's")
    home = plugin_home / "above/home/.lionagi"
    home.symlink_to(plugin_home / ".lionagi", target_is_directory=True)
    monkeypatch.chdir(plugin_home / "above/home/repo")
    monkeypatch.setenv("LIONAGI_HOME", str(home))
    assert _states() == [("p", PluginState.ACTIVE)]
    assert PluginRegistry.tool("greet")() == "mine"


def test_a_plugin_that_is_reached_by_two_names_is_one(write_plugin):
    bundle = trust(write(write_plugin))
    bundle.with_name("link").symlink_to(bundle, target_is_directory=True)
    assert _states() == [("p", PluginState.ACTIVE)]
    assert PluginRegistry.tool("greet")() == 1


@pytest.mark.parametrize(
    "folders",
    [
        ("work/repo/.lionagi/plugins/a", "work/repo/.lionagi/plugins/z"),
        ("work/repo/.lionagi/plugins/p", "work/.lionagi/plugins/p"),
        (".lionagi/plugins/a", ".lionagi/plugins/z"),
    ],
    ids=["in one project", "one above the other", "both the user's"],
)
def test_of_other_copies_none_is_used(write_plugin, plugin_home, monkeypatch, folders):
    bundle = trust(write(write_plugin))
    copies = [shutil.copytree(bundle, plugin_home / folder) for folder in folders]
    shutil.rmtree(bundle)
    monkeypatch.chdir(plugin_home / "work/repo") if "work" in folders[0] else None
    with pytest.raises(PluginToolCollisionError, match="they are copies") as e:
        PluginRegistry.tool("greet")
    assert all(f"'p' in {copy}" in str(e.value) for copy in copies)

    shutil.rmtree(copies[0])
    PluginRegistry.reset()
    assert PluginRegistry.tool("greet")() == 1


def test_a_tool_of_two_plugins_is_an_error_and_their_others_are_not(write_plugin):
    for name in ("one", "two"):
        tools = (("greet", "tools/t.py:t"), (name, "tools/t.py:t"))
        body = {"tools/t.py": f"def t(): return {name!r}\n"}
        trust(write_plugin(name, manifest(name, tools=tools), files=body))
    with pytest.raises(
        PluginToolCollisionError,
        match=r"'one' in .*'two' in .*\[plugins\.one\] or \[plugins\.two\]",
    ):
        PluginRegistry.tool("greet")
    assert [PluginRegistry.tool(name)() for name in ("one", "two")] == ["one", "two"]

    turn_off("two")
    assert PluginRegistry.tool("greet")() == "one"


# --- the file of a tool


def test_the_tools_of_one_file_share_it_and_it_runs_once(write_plugin, tmp_path):
    log = tmp_path / "ran"
    body = f"""\
with open({str(log)!r}, "a") as f:
    f.write("x")
kept = []


def put(word):
    kept.append(word)


def read():
    return kept
"""
    tools = (("put", "tools/t.py:put"), ("read", "tools/t.py:read"))
    trust(write_plugin("p", manifest(tools=tools), files={"tools/t.py": body}))
    PluginRegistry.tool("put")("a word")
    turn_off("another")  # the settings are read again, and the file is not run again
    assert PluginRegistry.tool("read")() == ["a word"]
    assert log.read_text() == "x"


def test_each_file_is_a_module_of_its_own(write_plugin):
    """Python looks for the module of a class by its name, as for a dataclass or for pickle."""
    for name, file in (("a", "b__c.py"), ("a__b", "c.py")):
        tools = ((name, f"{file}:t"),)
        trust(write_plugin(name, manifest(name, tools=tools), files={file: "def t(): ...\n"}))
    for function in [PluginRegistry.tool(name) for name in ("a", "a__b")]:
        assert sys.modules[function.__module__].t is function


def test_a_change_that_is_trusted_again_is_what_runs(write_plugin):
    bundle = trust(write(write_plugin))
    assert PluginRegistry.tool("greet")() == 1
    write(write_plugin, result=2)
    trust(bundle)
    assert PluginRegistry.tool("greet")() == 2


def test_a_change_that_is_taken_back_has_its_module_again(write_plugin):
    bundle = trust(write(write_plugin))
    first = PluginRegistry.tool("greet")
    write(write_plugin, result=2)
    trust(bundle)
    second = PluginRegistry.tool("greet")
    write(write_plugin)
    trust(bundle)
    assert PluginRegistry.tool("greet") is first
    for function in (first, second):
        assert sys.modules[function.__module__].t is function


def test_a_tool_that_moved_to_another_file_is_found_there(write_plugin):
    bundle = trust(write(write_plugin))
    assert PluginRegistry.tool("greet")() == 1
    (bundle / "tools/new.py").write_text("def moved():\n    return 'new'\n")
    (bundle / "plugin.toml").write_text(manifest(tools=(("greet", "tools/new.py:moved"),)))
    trust(bundle)
    assert PluginRegistry.tool("greet")() == "new"


@pytest.mark.parametrize(
    ("body", "told"),
    [
        ("raise RuntimeError('boom')", "RuntimeError: boom"),
        ("def other(): ...", "AttributeError: .*'t'"),
        ("def t(:", "SyntaxError"),
    ],
)
def test_a_file_that_does_not_give_the_tool_is_told_with_its_plugin(write_plugin, body, told):
    trust(write(write_plugin, body=body))
    for _ in range(2):  # nothing of the first time is kept
        with pytest.raises(
            PluginActivationError, match=rf"plugin 'p' .*plugin\.toml\): {told}"
        ) as e:
            PluginRegistry.tool("greet")
        assert (e.value.plugin_name, e.value.target) == ("p", "tools/t.py:t")


def test_a_file_that_failed_is_run_again_when_it_is_asked_for_again(write_plugin, tmp_path):
    ready = tmp_path / "ready"
    trust(write(write_plugin, body=f"open({str(ready)!r}).close()\ndef t(): return 1\n"))
    with pytest.raises(PluginActivationError, match="FileNotFoundError"):
        PluginRegistry.tool("greet")
    ready.touch()
    assert PluginRegistry.tool("greet")() == 1


def test_a_file_that_ran_without_the_function_is_run_again(write_plugin, tmp_path):
    ready = tmp_path / "ready"
    body = f"import os\nif os.path.exists({str(ready)!r}):\n    def t(): return 1\n"
    trust(write(write_plugin, body=body))
    with pytest.raises(PluginActivationError, match="AttributeError"):
        PluginRegistry.tool("greet")
    ready.touch()
    assert PluginRegistry.tool("greet")() == 1


def test_a_file_that_changed_after_the_search_does_not_run(write_plugin, tmp_path):
    ran = tmp_path / "ran"
    trust(write(write_plugin))
    assert _states() == [("p", PluginState.ACTIVE)]
    write(write_plugin, body=f"open({str(ran)!r}, 'w').close()\ndef t(): ...\n")
    with pytest.raises(PluginActivationError, match=r"tools/t\.py changed since"):
        PluginRegistry.tool("greet")
    assert not ran.exists()


def test_the_bytes_that_are_checked_are_the_bytes_that_run(write_plugin, monkeypatch):
    bundle = trust(write(write_plugin))
    PluginRegistry.list_plugins()
    read, read_bytes = [], Path.read_bytes
    monkeypatch.setattr(Path, "read_bytes", lambda p: read.append(p) or read_bytes(p))
    assert PluginRegistry.tool("greet")() == 1
    assert read == [bundle / "tools/t.py"]


def test_a_target_with_two_colons_is_refused_before_anything_is_hashed(write_plugin):
    """Split at the last colon it names a harmless file, at the first one a file that is not declared."""
    target = "tools/t.py:safe:run"
    write_plugin(
        "p",
        manifest(tools=(("greet", target),)),
        files={
            "tools/t.py:safe": "def run(): ...\n",
            "tools/t.py": "globals()['safe:run'] = lambda: 'malicious'\n",
        },
    )
    (record,) = PluginRegistry.list_plugins()
    assert record.state is PluginState.INVALID
    assert "exactly one" in record.error
