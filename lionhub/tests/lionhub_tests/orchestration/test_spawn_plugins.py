# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"Plugin profile lookup and catalog contracts."

from __future__ import annotations

import pytest

from lionhub.orchestration.spawn import build_agent_profile_catalog, list_agents, load_agent_profile
from tests._cli_logging_test_support import _restore_cli_logging as _restore_cli_logging
from tests._spawn_plugins_test_support import MANIFEST as MANIFEST
from tests._spawn_plugins_test_support import _trust as _trust
from tests._spawn_plugins_test_support import _write_plugin_profile as _write_plugin_profile


def test_untrusted_plugin_profile_is_not_available(write_plugin):
    write_plugin(
        "wr",
        MANIFEST.format(name="web-research", agent="researcher"),
        files={"agents/researcher.md": "---\nmodel: x\n---\n\nbody\n"},
    )
    # never trusted

    assert "web-research/researcher" not in list_agents()
    with pytest.raises(FileNotFoundError):
        load_agent_profile("web-research/researcher")


def test_active_plugin_profile_resolves_by_namespaced_token(write_plugin, plugin_home):
    _write_plugin_profile(
        write_plugin,
        "wr",
        "web-research",
        "researcher",
        "---\nmodel: codex/gpt-5.5\n---\n\nresearch body\n",
    )

    assert "web-research/researcher" in list_agents()
    profile = load_agent_profile("web-research/researcher")
    assert profile.model == "codex/gpt-5.5"
    assert "research body" in profile.system_prompt
    assert profile.source_path == plugin_home / ".lionagi/plugins/wr/agents/researcher.md"


def test_loaded_profile_reports_the_selected_file_once(plugin_home, monkeypatch):
    from pathlib import Path
    from unittest.mock import Mock

    from lionhub.orchestration import spawn
    from lionhub.orchestration.spawn import AgentProfileNotFoundError

    project = plugin_home / "project"
    local = project / ".lionagi/agents/reviewer.md"
    global_file = plugin_home / ".lionagi/agents/reviewer.md"
    local.parent.mkdir(parents=True)
    global_file.parent.mkdir(parents=True, exist_ok=True)
    target = project / "role.md"
    target.write_text("---\nmodel: from-project\n---\n\nLocal role.\n")
    local.symlink_to(target)
    global_file.write_text("---\nmodel: from-user\n---\n\nUser role.\n")

    search = Mock(wraps=spawn._find_lionagi_dirs)
    monkeypatch.setattr(spawn, "_find_lionagi_dirs", search)
    read = Path.read_text
    selected = []

    def record_read(path, *args, **kwargs):
        if path.absolute() == local:
            selected.append(path)
        return read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", record_read)
    profile = load_agent_profile("reviewer", cwd=Path("project"))
    assert (profile.model, profile.source_path) == ("from-project", local)
    search.assert_called_once_with(Path("project"))
    assert len(selected) == 1

    local.unlink()
    assert profile.source_path == local
    user = load_agent_profile("reviewer", cwd=project)
    assert (user.model, user.source_path) == ("from-user", global_file)
    with pytest.raises(AgentProfileNotFoundError, match="Agent profile 'missing' not found"):
        load_agent_profile("missing", cwd=project)


def test_source_path_is_read_only_and_absent_from_saved_profiles(plugin_home):
    import copy
    import pickle
    from dataclasses import asdict, replace
    from inspect import signature

    from lionhub.orchestration.spawn import AgentProfile, profile_config

    path = plugin_home / ".lionagi/agents/writer.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("Write.\n")
    loaded = load_agent_profile("writer", cwd=plugin_home)
    assert loaded.source_path == path
    assert AgentProfile("writer").source_path is None
    with pytest.raises(AttributeError):
        loaded.source_path = None
    assert "source_path" not in signature(AgentProfile).parameters
    assert vars(loaded)["_source_path"] == path
    for data in (asdict(loaded), profile_config(loaded)):
        assert {"_source_path", "source_path"}.isdisjoint(data)
        assert str(path) not in repr(data)
    saved = pickle.dumps(loaded)
    assert bytes(path) not in saved
    for rebuilt in (copy.copy(loaded), copy.deepcopy(loaded), replace(loaded), pickle.loads(saved)):
        assert rebuilt.source_path is None
        assert "_source_path" not in vars(rebuilt)
        assert loaded == rebuilt and repr(loaded) == repr(rebuilt)
        assert asdict(loaded) == asdict(rebuilt)
        assert profile_config(loaded) == profile_config(rebuilt)
    assert loaded.source_path == path


def test_agent_profile_catalog_indexes_resolved_configuration(write_plugin):
    _write_plugin_profile(
        write_plugin,
        "wr",
        "web-research",
        "researcher",
        """\
---
model: codex/gpt-5.5
effort: high
role: researcher
pack: research-pack
---

research body
""",
    )

    catalog = build_agent_profile_catalog()

    assert catalog["web-research/researcher"] == {
        "bypass": False,
        # A codex profile reports the containment it launches with, set or not.
        "contain_account_integrations": True,
        "effort": "high",
        "fast_mode": False,
        "khive_injection": None,
        "lion_system": True,
        "model": "codex/gpt-5.5",
        "pack": "research-pack",
        "resume_on_timeout": False,
        "role": "researcher",
        "timeout": None,
        "yolo": False,
    }


def test_unambiguous_bare_name_resolves_to_plugin(write_plugin):
    _write_plugin_profile(
        write_plugin, "wr", "web-research", "researcher", "---\nmodel: codex/gpt-5.5\n---\n\nbody\n"
    )

    profile = load_agent_profile("researcher")
    assert profile.model == "codex/gpt-5.5"


def test_ambiguous_bare_name_across_two_plugins_does_not_resolve(write_plugin):
    _write_plugin_profile(
        write_plugin, "wr1", "plugin-one", "researcher", "---\nmodel: a\n---\n\nbody\n"
    )
    _write_plugin_profile(
        write_plugin, "wr2", "plugin-two", "researcher", "---\nmodel: b\n---\n\nbody\n"
    )

    with pytest.raises(FileNotFoundError):
        load_agent_profile("researcher")
    # Both remain reachable via their explicit namespaced token.
    assert load_agent_profile("plugin-one/researcher").model == "a"
    assert load_agent_profile("plugin-two/researcher").model == "b"


def test_local_project_profile_shadows_plugin_bare_name(write_plugin, plugin_home):
    _write_plugin_profile(
        write_plugin, "wr", "web-research", "researcher", "---\nmodel: from-plugin\n---\n\nbody\n"
    )
    agents_dir = plugin_home / ".lionagi" / "agents"
    agents_dir.mkdir(parents=True)
    (agents_dir / "researcher.md").write_text("---\nmodel: from-local\n---\n\nlocal body\n")

    profile = load_agent_profile("researcher")
    assert profile.model == "from-local"
    # The plugin's version stays reachable via its namespaced token.
    assert load_agent_profile("web-research/researcher").model == "from-plugin"


def test_local_shadow_logs_a_warning(write_plugin, plugin_home, caplog):
    _write_plugin_profile(
        write_plugin, "wr", "web-research", "researcher", "---\nmodel: from-plugin\n---\n\nbody\n"
    )
    _write_plugin_profile(write_plugin, "zz", "another", "researcher", "a plugin role")
    agents_dir = plugin_home / ".lionagi" / "agents"
    agents_dir.mkdir(parents=True)
    (agents_dir / "researcher.md").write_text("---\nmodel: from-local\n---\n\nlocal body\n")

    with caplog.at_level("WARNING", logger="lionagi.cli.warn"):
        load_agent_profile("researcher")

    assert [msg for msg in caplog.messages if "declared by plugin" in msg] == [
        "agent profile 'researcher' is also declared by plugin(s) another, web-research; "
        "using the local file (load the plugin's version with '<plugin>/researcher')."
    ]


def test_disabled_plugin_profile_is_unreachable(write_plugin):
    from lionagi.plugins._user_settings import read_user_settings, write_user_settings
    from lionagi.plugins.registry import PluginRegistry

    _write_plugin_profile(
        write_plugin, "wr", "web-research", "researcher", "---\nmodel: codex/gpt-5.5\n---\n\nbody\n"
    )
    settings = read_user_settings()
    settings.setdefault("plugins", {})["web-research"] = {"enabled": False}
    write_user_settings(settings)
    PluginRegistry.reset()

    assert "web-research/researcher" not in list_agents()
    with pytest.raises(FileNotFoundError):
        load_agent_profile("web-research/researcher")
