# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""A plugin as these tests write it, trust it and change it."""

from __future__ import annotations

from lionagi.plugins._user_settings import locked_user_settings
from lionagi.plugins.discovery import discover_plugins
from lionagi.plugins.registry import PluginState
from lionagi.plugins.trust import trust_plugin

TARGET = "tools/t.py:t"
RANGE = ">=0.0,<100.0"


def manifest(name="p", *, tools=(("greet", TARGET),), spec=RANGE):
    rows = "".join(
        f'\n[[capabilities.tools]]\nname = "{tool}"\ntarget = "{target}"\n'
        for tool, target in tools
    )
    return f'name = "{name}"\nversion = "0.1.0"\nlionagi = "{spec}"\n\n[capabilities]\n{rows}'


def write(write_plugin, name="p", *, folder=None, tool="greet", result=1, body=None):
    """A plugin with one tool, not trusted yet."""
    return write_plugin(
        folder or name,
        manifest(name, tools=((tool, TARGET),)),
        files={"tools/t.py": body or f"def t():\n    return {result!r}\n"},
    )


def trust(bundle):
    trust_plugin(next(d for d in discover_plugins() if d.dir_name == bundle.name))
    return bundle


def turn_off(name):
    with locked_user_settings() as settings:
        settings.setdefault("plugins", {})[name] = {"enabled": False}


def set_record(name, record):
    """Puts something else where the trust of a plugin is recorded; None takes the record away."""
    with locked_user_settings() as settings:
        trusted = settings.setdefault("trusted_plugins", {})
        trusted.pop(name, None)
        if record is not None:
            trusted[name] = record


def _needs_another_lionagi(bundle):
    (bundle / "plugin.toml").write_text(manifest(spec=">=999.0"))
    trust(bundle)  # so that nothing but the range stops it


# What stops the trusted plugin `p`, and the state it has then. What is written in the settings is seen at once.
SETTINGS = {
    "turned off": (lambda b: turn_off("p"), PluginState.DISABLED),
    "it needs another lionagi": (_needs_another_lionagi, PluginState.INCOMPATIBLE),
    "its trust is taken back": (lambda b: set_record("p", None), PluginState.UNTRUSTED),
    "its trust is no record": (lambda b: set_record("p", True), PluginState.CHANGED),
}
# What is changed in its directory is seen when the plugins are looked for again.
FILES = {
    "a tool's file changed": (
        lambda b: (b / "tools/t.py").write_text("def t():\n    return 'tampered'\n"),
        PluginState.CHANGED,
    ),
    "a file is gone": (lambda b: (b / "tools/t.py").unlink(), PluginState.CHANGED),
    "the manifest changed": (
        lambda b: (b / "plugin.toml").write_text('description = "later"\n' + manifest()),
        PluginState.CHANGED,
    ),
    "the manifest cannot be read": (
        lambda b: (b / "plugin.toml").write_text("not = [toml"),
        PluginState.INVALID,
    ),
}
