# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""The folders of plugins: what is read, and a manifest or a path that is refused."""

from __future__ import annotations

import pytest

from lionagi.plugins.discovery import discover_plugins

from ._bundles import manifest, write


def test_a_bundle_is_read_and_a_folder_without_a_manifest_is_not(write_plugin, plugin_home):
    write(write_plugin)
    (plugin_home / ".lionagi/plugins/wip").mkdir()
    (plugin,) = discover_plugins()
    assert (plugin.manifest.name, plugin.error) == ("p", None)
    assert plugin.declared_files == ("tools/t.py", "agents/a.md", "playbooks/a.playbook.yaml")


@pytest.mark.parametrize(
    ("text", "told"),
    [
        ("name = 123\nversion = '1.0'\nlionagi = '>=0.0'\n", "valid string"),
        (manifest(lists='agents = ["../../../../etc/passwd"]'), "traversal"),
        (manifest(lists='packs = ["/etc/passwd"]'), "not absolute"),
        (manifest(lists='packs = [" "]'), "is empty"),
        (manifest(lists='agents = ["agents/a:b.md"]'), "must not contain ':'"),
        # It would be advertised as `p/research.v2`, a name that no agent can be loaded by.
        (manifest(lists='agents = ["agents/research.v2.md"]'), "research.v2"),
        (manifest(lists='packs = ["link.yaml"]'), "outside the plugin bundle"),
    ],
)
def test_a_bundle_that_is_refused_says_why_and_the_others_are_read(
    write_plugin, plugin_home, text, told
):
    bundle = write_plugin("bad", text, files={"agents/a:b.md": "x", "agents/research.v2.md": "x"})
    (plugin_home / "outside.yaml").write_text("secret: data\n")
    (bundle / "link.yaml").symlink_to(plugin_home / "outside.yaml")
    write(write_plugin, "good")

    bad, good = discover_plugins()
    assert bad.manifest is None
    assert told in bad.error
    assert (good.manifest.name, good.error) == ("good", None)
