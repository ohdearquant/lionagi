# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Where plugins are looked for, what is read there, and a manifest or a path that is refused."""

from __future__ import annotations

import os
import shutil
from contextlib import contextmanager
from pathlib import Path

import pytest

from lionagi.plugins.discovery import discover_plugins

from ._bundles import manifest, write


def test_a_bundle_is_read_and_a_folder_without_a_manifest_is_not(write_plugin, plugin_home):
    write(write_plugin)
    (plugin_home / ".lionagi/plugins/wip").mkdir()
    (plugin,) = discover_plugins()
    assert (plugin.manifest.name, plugin.error) == ("p", None)
    assert plugin.declared_files == ("tools/t.py",)


def _plugin(root, name):
    (root / "plugins" / name).mkdir(parents=True)
    (root / "plugins" / name / "plugin.toml").write_text(manifest(name))


def test_plugins_are_those_of_the_project_and_of_the_home_in_force(plugin_home, monkeypatch):
    """The user's are beside the settings that trust them, so `~/.lionagi` is not read where another is named."""
    inner = plugin_home / "repo" / "pkg"
    inner.mkdir(parents=True)
    _plugin(inner / ".lionagi", "inner")
    _plugin(plugin_home / "repo" / ".lionagi", "outer")
    for name in ("home", "chosen"):
        _plugin(plugin_home / name / ".lionagi", name)
    monkeypatch.setenv("HOME", str(plugin_home / "home"))
    monkeypatch.chdir(inner)

    def found():
        return [plugin.dir_name for plugin in discover_plugins()]

    monkeypatch.setenv("LIONAGI_HOME", str(plugin_home / "chosen" / ".lionagi"))
    assert found() == ["inner", "outer", "chosen"]
    monkeypatch.delenv("LIONAGI_HOME")
    assert found() == ["inner", "outer", "home"]


def test_a_directory_that_is_reached_by_two_names_is_read_once(
    write_plugin, plugin_home, monkeypatch
):
    write(write_plugin)
    link = plugin_home / "link"
    link.symlink_to(plugin_home / ".lionagi", target_is_directory=True)
    monkeypatch.setenv("LIONAGI_HOME", str(link))
    assert len(discover_plugins()) == 1


def test_a_plugin_that_several_projects_have_is_the_nearest_ones(plugin_home, monkeypatch):
    outer, inner = plugin_home / "repo/.lionagi", plugin_home / "repo/pkg/.lionagi"
    for root, name in ((inner, "b"), (inner, "c"), (outer, "a")):
        _plugin(root, name)
    (outer / "plugins/b").symlink_to(inner / "plugins/b", target_is_directory=True)
    monkeypatch.chdir(inner.parent)
    assert [p.bundle_dir for p in discover_plugins()] == [
        inner / "plugins/b",
        inner / "plugins/c",
        outer / "plugins/a",
    ]
    (plugin_home / ".lionagi/plugins").mkdir(parents=True, exist_ok=True)
    users = plugin_home / ".lionagi/plugins/mine"
    users.symlink_to(inner / "plugins/b", target_is_directory=True)
    assert [p.dir_name for p in discover_plugins()] == ["c", "a", "mine"]


def test_a_plugin_that_goes_away_while_they_are_read_takes_no_other_with_it(
    plugin_home, monkeypatch
):
    for name in ("a", "gone", "z"):
        _plugin(plugin_home / ".lionagi", name)
    there = Path.stat

    def and_gone(path, **given):
        answer = there(path, **given)
        if path.parent.name == "gone":
            shutil.rmtree(path.parent, ignore_errors=True)
        return answer

    monkeypatch.setattr(Path, "stat", and_gone)
    found = {p.dir_name: p.error for p in discover_plugins()}
    assert (found["a"], found["z"]) == (None, None) and found["gone"]


def test_an_entry_whose_kind_is_not_told_takes_no_other_with_it(plugin_home, monkeypatch):
    """Some file systems do not list it, and asked for it the entry may be gone or closed."""
    for name in ("a", "odd", "z"):
        _plugin(plugin_home / ".lionagi", name)
    scandir = os.scandir

    class Untold:
        def __init__(self, name):
            self.name = name

        def is_file(self, **given):
            raise PermissionError(f"Permission denied: {self.name}")

    @contextmanager
    def untold(path):
        with scandir(path) as entries:
            yield [*(Untold("odd") if e.name == "odd" else e for e in entries), Untold("gone")]

    monkeypatch.setattr(os, "scandir", untold)
    found = [(p.dir_name, p.error) for p in discover_plugins()]
    assert found == [("a", None), ("odd", None), ("z", None)]


def test_what_was_listed_before_the_listing_broke_is_read(plugin_home, monkeypatch):
    for name in ("a", "b"):
        _plugin(plugin_home / ".lionagi", name)
    scandir = os.scandir

    @contextmanager
    def breaks(path):
        with scandir(path) as entries:
            listed = list(entries)

        def each():
            yield from listed
            raise OSError(5, "Input/output error")

        yield each()

    monkeypatch.setattr(os, "scandir", breaks)
    a, b, *broken = discover_plugins()
    assert [(p.dir_name, p.error) for p in (a, b)] == [("a", None), ("b", None)]
    assert broken and all("Input/output error" in p.error for p in broken)


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="it may read all")
@pytest.mark.parametrize(
    ("closed", "mode", "named"),
    [
        (".lionagi", 0o000, ".lionagi/plugins"),
        (".lionagi/plugins", 0o000, ".lionagi/plugins"),
        (".lionagi/plugins", 0o300, ".lionagi/plugins"),  # it may be entered and not listed
        (".lionagi/plugins", 0o600, "a"),  # it may be listed and not entered
        (".lionagi/plugins/a", 0o000, "a"),
    ],
)
def test_what_may_not_be_read_is_told_and_the_others_are_read(
    plugin_home, monkeypatch, closed, mode, named
):
    above = plugin_home / "shared"
    _plugin(above / ".lionagi", "a")
    (above / ".lionagi/plugins/notes.txt").write_text("no plugin")
    _plugin(plugin_home / ".lionagi", "z")
    (above / "work").mkdir()
    monkeypatch.chdir(above / "work")
    (above / closed).chmod(mode)
    try:
        found = {p.dir_name: p for p in discover_plugins()}
    finally:
        (above / closed).chmod(0o700)
    if named != "a":
        named = str(above / named)
    assert set(found) == {"z", named} and found["z"].error is None
    assert found[named].manifest is None and "Permission denied" in found[named].error


@pytest.mark.parametrize("broken", ["a", "a/plugin.toml"])
def test_what_cannot_be_read_for_another_reason_is_told_too(plugin_home, broken):
    """A link to itself, here. One to what is not there is no plugin."""
    plugins = plugin_home / ".lionagi/plugins"
    _plugin(plugin_home / ".lionagi", "z")
    (plugins / broken).parent.mkdir(exist_ok=True)
    (plugins / broken).symlink_to(plugins / broken)
    (plugins / "gone").symlink_to(plugins / "nowhere")
    a, z = discover_plugins()
    assert (a.dir_name, a.manifest, z.error) == ("a", None, None)
    assert "symbolic links" in a.error


def test_plugins_are_told_apart_where_no_file_has_a_number(plugin_home, monkeypatch):
    """Some file systems give 0 for the inode of everything."""
    for name in ("a", "b"):
        _plugin(plugin_home / ".lionagi", name)
    stat = Path.stat

    def unnumbered(path, **given):
        mode, _, *rest = stat(path, **given)
        return os.stat_result((mode, 0, *rest))

    monkeypatch.setattr(Path, "stat", unnumbered)
    assert [p.dir_name for p in discover_plugins()] == ["a", "b"]


@pytest.mark.parametrize(
    ("text", "told"),
    [
        ("name = 123\nversion = '1.0'\nlionagi = '>=0.0'\n", "valid string"),
        (manifest(tools=(("t", "../../../../etc/passwd:t"),)), "traversal"),
        (manifest(tools=(("t", "/etc/passwd:t"),)), "not absolute"),
        (manifest(tools=(("t", " :t"),)), "is empty"),
        (manifest(tools=(("t", "link.py:t"),)), "outside the plugin bundle"),
    ],
)
def test_a_bundle_that_is_refused_says_why_and_the_others_are_read(
    write_plugin, plugin_home, text, told
):
    bundle = write_plugin("bad", text)
    (plugin_home / "outside.py").write_text("def t(): ...\n")
    (bundle / "link.py").symlink_to(plugin_home / "outside.py")
    write(write_plugin, "good")

    bad, good = discover_plugins()
    assert bad.manifest is None
    assert told in bad.error
    assert (good.manifest.name, good.error) == ("good", None)
