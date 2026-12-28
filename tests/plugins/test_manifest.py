# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Tests for the plugin manifest schema: declarative, pure-data, strict validation."""

from __future__ import annotations

from pathlib import Path

import pytest

from lionagi import __version__
from lionagi.plugins.manifest import (
    ManifestError,
    PluginManifest,
    parse_manifest,
    parse_tool_target,
)

VALID_MANIFEST = """\
name = "web-research"
version = "0.3.0"
description = "Web research toolkit"
lionagi = ">=0.20,<1.0"

[capabilities]
agents = ["agents/researcher.md"]
playbooks = ["playbooks/deep-research.playbook.yaml"]
packs = ["packs/research.yaml"]

[[capabilities.tools]]
name = "web_search"
target = "tools/search.py:web_search"

[[capabilities.hooks_external.PreToolUse]]
matcher = "web_search"

[[capabilities.hooks_external.PreToolUse.hooks]]
type = "command"
command = ["hooks/rate_guard"]

[[capabilities.providers]]
module = "providers/searchapi.py"
"""


def test_valid_manifest_parses(tmp_path: Path):
    path = tmp_path / "plugin.toml"
    path.write_text(VALID_MANIFEST)

    manifest = parse_manifest(path)

    assert manifest.name == "web-research"
    assert manifest.version == "0.3.0"
    assert manifest.lionagi == ">=0.20,<1.0"
    assert [t.name for t in manifest.capabilities.tools] == ["web_search"]
    assert manifest.capabilities.tools[0].target == "tools/search.py:web_search"
    assert manifest.capabilities.agents == ["agents/researcher.md"]
    assert manifest.capabilities.playbooks == ["playbooks/deep-research.playbook.yaml"]
    assert manifest.capabilities.providers[0].module == "providers/searchapi.py"
    assert manifest.capabilities.packs == ["packs/research.yaml"]
    hooks = manifest.capabilities.hooks_external["PreToolUse"]
    assert hooks[0].matcher == "web_search"
    assert hooks[0].hooks[0].command == ["hooks/rate_guard"]


def test_manifest_parsing_imports_nothing(tmp_path: Path):
    """Parsing must never import the target/module strings it declares."""
    path = tmp_path / "plugin.toml"
    path.write_text(VALID_MANIFEST)

    # The declared target/module files don't even exist on disk; if parsing
    # tried to import them it would raise here.
    manifest = parse_manifest(path)
    assert manifest.capabilities.tools[0].target == "tools/search.py:web_search"


def test_unknown_top_level_key_is_load_time_error(tmp_path: Path):
    path = tmp_path / "plugin.toml"
    path.write_text(
        "name = 'x'\nversion = '1.0'\nlionagi = '>=0.0'\nplaybook = 'playbooks/oops.yaml'\n"
    )

    with pytest.raises(ManifestError) as excinfo:
        parse_manifest(path)
    assert str(path) in str(excinfo.value)


def test_unknown_capability_key_is_load_time_error(tmp_path: Path):
    path = tmp_path / "plugin.toml"
    path.write_text("name = 'x'\nversion = '1.0'\nlionagi = '>=0.0'\ncapabilities.tols = []\n")

    with pytest.raises(ManifestError):
        parse_manifest(path)


def test_vendor_prefixed_keys_are_ignored(tmp_path: Path):
    path = tmp_path / "plugin.toml"
    path.write_text(
        "name = 'x'\nversion = '1.0'\nlionagi = '>=0.0'\nx-provenance = 'some vendor note'\n"
    )

    manifest = parse_manifest(path)
    assert manifest.name == "x"


@pytest.mark.parametrize(
    "bad_name",
    ["Web-Research", "web_research", "-web", "a" * 33, "", "web research"],
)
def test_invalid_plugin_name_rejected(tmp_path: Path, bad_name: str):
    path = tmp_path / "plugin.toml"
    path.write_text(f"name = {bad_name!r}\nversion = '1.0'\nlionagi = '>=0.0'\n")

    with pytest.raises(ManifestError):
        parse_manifest(path)


def test_malformed_version_specifier_rejected(tmp_path: Path):
    path = tmp_path / "plugin.toml"
    path.write_text("name = 'x'\nversion = '1.0'\nlionagi = 'not a specifier!!'\n")

    with pytest.raises(ManifestError):
        parse_manifest(path)


def test_is_compatible_true_within_range():
    manifest = PluginManifest(name="x", version="1.0", lionagi=">=0.20,<1.0")
    assert manifest.is_compatible("0.28.0") is True


def test_is_compatible_false_outside_range():
    manifest = PluginManifest(name="x", version="1.0", lionagi=">=0.20,<0.25")
    assert manifest.is_compatible("0.28.0") is False


def test_missing_manifest_file_raises_manifest_error(tmp_path: Path):
    with pytest.raises(ManifestError):
        parse_manifest(tmp_path / "does-not-exist.toml")


def test_manifest_that_is_not_utf8_raises(tmp_path: Path):
    path = tmp_path / "plugin.toml"
    path.write_bytes(b"name = '\xff'\n")

    with pytest.raises(ManifestError):
        parse_manifest(path)


def test_invalid_toml_raises_manifest_error(tmp_path: Path):
    path = tmp_path / "plugin.toml"
    path.write_text("name = [unterminated\n")

    with pytest.raises(ManifestError):
        parse_manifest(path)


class TestParseToolTarget:
    """The single parser discovery's declared-file collection and registry's activation
    both use — a target with anything other than exactly one ':' has no well-defined
    path/callable split, and a permissive parser letting two call sites split it
    differently is exactly how a hashed file and an executed file can diverge."""

    def test_single_separator_round_trips(self):
        assert parse_tool_target("tools/search.py:web_search") == (
            "tools/search.py",
            "web_search",
        )

    def test_zero_separators_rejected(self):
        with pytest.raises(ValueError, match="exactly one"):
            parse_tool_target("tools/search.py")

    def test_two_separators_rejected(self):
        with pytest.raises(ValueError, match="exactly one"):
            parse_tool_target("tools/t.py:safe:run")

    def test_many_separators_rejected(self):
        with pytest.raises(ValueError, match="exactly one"):
            parse_tool_target("a:b:c:d:e")

    def test_empty_path_part_rejected(self):
        with pytest.raises(ValueError):
            parse_tool_target(":callable")

    def test_empty_callable_part_rejected(self):
        with pytest.raises(ValueError):
            parse_tool_target("tools/t.py:")

    @pytest.mark.parametrize(
        "callable_name",
        [
            "has space",
            "has/slash",
            "has.dot",
            "123starts_with_digit",
            "has-dash",
            "has(paren)",
        ],
    )
    def test_non_identifier_callable_names_rejected(self, callable_name: str):
        with pytest.raises(ValueError):
            parse_tool_target(f"tools/t.py:{callable_name}")


def test_tool_target_with_two_separators_is_rejected_at_manifest_parse_time(tmp_path: Path):
    """The exact multi-colon bypass shape: `tools/t.py:safe:run` could be split as file
    'tools/t.py:safe' + callable 'run' (last-colon-wins) or file 'tools/t.py' + callable
    'safe:run' (first-colon-wins) — two different files. The manifest schema refuses this
    target shape outright at parse time, before any file is declared, hashed, or trusted."""
    path = tmp_path / "plugin.toml"
    path.write_text(
        "name = 'x'\nversion = '1.0'\nlionagi = '>=0.0'\n"
        "[[capabilities.tools]]\nname = 't'\ntarget = 'tools/t.py:safe:run'\n"
    )

    with pytest.raises(ManifestError, match="exactly one"):
        parse_manifest(path)


@pytest.mark.parametrize(
    ("bound", "admitted"),
    [
        ("", "1.6.0 2.0.0b1 2.0.0 2.1.0"),
        (">=1.0", "1.6.0 2.0.0b1 2.0.0 2.1.0"),
        (">=1.0,<2", "1.6.0"),
        (">=2", "2.0.0 2.1.0"),
        (">=2.0.0b1, <3", "2.0.0b1 2.0.0 2.1.0"),
        ("<2.0.0rc1", "1.6.0 2.0.0b1"),
        ("<=2", "1.6.0 2.0.0b1 2.0.0"),
        (">2.0", "2.1.0"),
        ("~=2.0", "2.0.0 2.1.0"),
        ("~=2.0.0", "2.0.0"),
        ("==2.0.*", "2.0.0b1 2.0.0"),
        ("!=2.0.*", "1.6.0 2.1.0"),
        ("== 2.0", "2.0.0"),
        ("!=2.0.0", "1.6.0 2.0.0b1 2.1.0"),
    ],
)
def test_a_range_admits_what_pip_admits(bound, admitted):
    manifest = PluginManifest(name="x", version="1.0", lionagi=bound)
    versions = ("1.6.0", "2.0.0b1", "2.0.0", "2.1.0")
    assert " ".join(v for v in versions if manifest.is_compatible(v)) == admitted


def test_the_version_of_this_lionagi_can_be_compared():
    """A release whose version the bounds cannot read would fail each plugin that names a range."""
    assert PluginManifest(name="x", version="1.0", lionagi=">=1.0").is_compatible(__version__)


def test_every_kind_of_version_is_ordered_as_pip_orders_it():
    """Each operator over each pair of versions, against the library pip uses."""
    from packaging.specifiers import InvalidSpecifier, SpecifierSet

    ends = ["", "a1", "b1", "b2", "rc1", ".post1", ".dev0", ".dev1", "b1.dev1", "b1.post1"]
    ends += [".post2", ".post1.dev0", ".post1.dev1", "rc1.post1.dev1"]
    versions = [number + end for number in ("1.9", "2", "2.0.0", "2.0.1", "2.1") for end in ends]
    bounds = [op + v for op in ("~=", "==", "!=", "<=", ">=", "<", ">") for v in versions]
    bounds += [f"{op}{v}.*" for op in ("==", "!=") for v in versions]
    read = 0
    for bound in bounds:
        try:
            pip = SpecifierSet(bound)
        except InvalidSpecifier:
            with pytest.raises(ValueError, match="invalid lionagi version specifier"):
                PluginManifest(name="x", version="1.0", lionagi=bound)
            continue
        manifest = PluginManifest(name="x", version="1.0", lionagi=bound)
        for version in versions:
            read += 1
            wanted = pip.contains(version, prereleases=True)
            assert manifest.is_compatible(version) is wanted, (version, bound)
    assert read > 30_000


@pytest.mark.parametrize(
    "bound",
    [
        "2.0",
        "=2",
        ">=2.x",
        "~=2",
        ">=2.*",
        "==2.0b1.*",
        ">=2 <3",
        "===2.0",
        ">=1!2.0",
        "==2.0+here",
        ">=v2.0",
        ">=2.0-beta1",
    ],
)
def test_a_range_that_cannot_be_read_is_refused(bound):
    with pytest.raises(ValueError, match="invalid lionagi version specifier"):
        PluginManifest(name="x", version="1.0", lionagi=bound)
