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
    assert plugin.declared_files == ("tools/t.py",)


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
