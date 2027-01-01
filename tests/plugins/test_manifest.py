# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""The manifest of a plugin: plain data, checked when it is read."""

from __future__ import annotations

import pytest

from lionagi import __version__
from lionagi.plugins.manifest import (
    ManifestError,
    PluginManifest,
    parse_manifest,
    parse_tool_target,
)

VALID = """\
name = "web-research"
version = "0.3.0"
description = "Web research toolkit"
lionagi = ">=0.20,<1.0"
x-note = "a key that begins with x- is the author's own"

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
command = ["hooks/rate_guard"]

[[capabilities.providers]]
module = "providers/searchapi.py"
"""


def test_a_manifest_is_read_without_the_files_it_names(tmp_path):
    path = tmp_path / "plugin.toml"
    path.write_text(VALID)
    assert parse_manifest(path).model_dump() == {
        "name": "web-research",
        "version": "0.3.0",
        "description": "Web research toolkit",
        "lionagi": ">=0.20,<1.0",
        "capabilities": {
            "tools": [{"name": "web_search", "target": "tools/search.py:web_search"}],
            "hooks_external": {
                "PreToolUse": [
                    {
                        "matcher": "web_search",
                        "hooks": [{"type": "command", "command": ["hooks/rate_guard"]}],
                    }
                ]
            },
            "agents": ["agents/researcher.md"],
            "playbooks": ["playbooks/deep-research.playbook.yaml"],
            "providers": [{"module": "providers/searchapi.py"}],
            "packs": ["packs/research.yaml"],
        },
    }


HEAD = "version = '1.0'\nlionagi = '>=0.0'\n"
HOOK = "[[capabilities.hooks_external.Stop]]\nmatcher = 'x'\nhooks = [{command = []}]\n"
TWO_COLONS = "[[capabilities.tools]]\nname = 't'\ntarget = 'tools/t.py:safe:run'\n"
NAMES = ["Web-Research", "web_research", "-web", "a" * 33, "", "web research"]


@pytest.mark.parametrize(
    ("text", "told"),
    [
        (None, "could not read"),
        (b"name = '\xff'", "invalid TOML"),
        (b"name = [unterminated", "invalid TOML"),
        (f"name = 'x'\nplaybook = 'oops.yaml'\n{HEAD}".encode(), "playbook"),
        (f"name = 'x'\n{HEAD}capabilities.tols = []\n".encode(), "tols"),
        (f"name = 'x'\n{HEAD}{HOOK}".encode(), "must not be empty"),
        (f"name = 'x'\n{HEAD}{TWO_COLONS}".encode(), "exactly one"),
        (b"name = 'x'\nversion = '1.0'\nlionagi = 'not a range!!'\n", "version specifier"),
        *((f"name = '{name}'\n{HEAD}".encode(), "invalid plugin name") for name in NAMES),
    ],
)
def test_a_manifest_that_is_refused_is_named_with_the_reason(tmp_path, text, told):
    path = tmp_path / "plugin.toml"
    if text is not None:
        path.write_bytes(text)
    with pytest.raises(ManifestError, match=told) as error:
        parse_manifest(path)
    assert str(error.value).startswith(str(path))


def test_a_tool_target_is_a_file_and_a_name():
    """What is hashed and what is run are split here alike, so only a text with one reading is taken."""
    assert parse_tool_target("tools/search.py:web_search") == ("tools/search.py", "web_search")
    for target in ("tools/search.py", "tools/t.py:safe:run", "a:b:c:d:e"):
        with pytest.raises(ValueError, match="exactly one"):
            parse_tool_target(target)
    for target in (":run", "tools/t.py:"):
        with pytest.raises(ValueError, match="must be 'relative"):
            parse_tool_target(target)
    for name in ("has space", "has/slash", "has.dot", "1digit", "has-dash", "has(paren)"):
        with pytest.raises(ValueError, match="plain Python identifier"):
            parse_tool_target(f"tools/t.py:{name}")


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
