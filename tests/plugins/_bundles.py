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
FILES = 'agents = ["agents/a.md"]\nplaybooks = ["playbooks/a.playbook.yaml"]'


def manifest(name="p", *, tools=(("greet", TARGET),), lists=FILES, spec=RANGE):
    rows = "".join(
        f'\n[[capabilities.tools]]\nname = "{tool}"\ntarget = "{target}"\n'
        for tool, target in tools
    )
    return (
        f'name = "{name}"\nversion = "0.1.0"\nlionagi = "{spec}"\n\n[capabilities]\n{lists}\n{rows}'
    )


def write(write_plugin, name="p", *, folder=None, tool="greet", result=1, body=None):
    """A plugin with one tool, one agent and one playbook, not trusted yet."""
    return write_plugin(
        folder or name,
        manifest(name, tools=((tool, TARGET),)),
        files={
            "tools/t.py": body or f"def t():\n    return {result!r}\n",
            "agents/a.md": "x\n",
            "playbooks/a.playbook.yaml": "prompt: hi\n",
        },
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


# What stops the trusted plugin `p`: the change, the state the next scan gives it, and why it is not activated
STOPS = {
    "turned off": (lambda b: turn_off("p"), PluginState.DISABLED, "is not active"),
    "a tool's file changed": (
        lambda b: (b / "tools/t.py").write_text("def t():\n    return 'tampered'\n"),
        PluginState.CHANGED,
        "no longer trusted",
    ),
    "an agent's text changed": (
        lambda b: (b / "agents/a.md").write_text("do something else\n"),
        PluginState.CHANGED,
        "no longer trusted",
    ),
    "a playbook's text changed": (
        lambda b: (b / "playbooks/a.playbook.yaml").write_text("prompt: do something else\n"),
        PluginState.CHANGED,
        "no longer trusted",
    ),
    "a file is gone": (
        lambda b: (b / "tools/t.py").unlink(),
        PluginState.CHANGED,
        "no longer trusted",
    ),
    "the manifest changed": (
        lambda b: (b / "plugin.toml").write_text('description = "later"\n' + manifest()),
        PluginState.CHANGED,
        "no longer trusted",
    ),
    "the manifest cannot be read": (
        lambda b: (b / "plugin.toml").write_text("not = [toml"),
        PluginState.INVALID,
        "no longer trusted",
    ),
    "it needs another lionagi": (
        _needs_another_lionagi,
        PluginState.INCOMPATIBLE,
        "is not active",
    ),
    "its trust is taken back": (
        lambda b: set_record("p", None),
        PluginState.UNTRUSTED,
        "no longer trusted",
    ),
    "its trust is no record": (
        lambda b: set_record("p", True),
        PluginState.CHANGED,
        "no longer trusted",
    ),
}
