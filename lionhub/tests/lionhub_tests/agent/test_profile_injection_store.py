# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""A profile names the khive store its injection uses with ``khive_injection.mcp_config``.

The named store is the one recalled from, never the default, and a named store that cannot
be reached stops the agent before it starts. The MCP pool is mocked, so no khive server runs."""

from __future__ import annotations

import json
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from lionagi.session.branch import Branch
from lionhub.agent.factory import create_agent, register_profile_injection
from lionhub.agent.spec import AgentSpec
from lionhub.tools.khive_injection import KhiveInjectionProvider

NAMED_NOTE = "note from the named store"
DEFAULT_NOTE = "note from the default store"


@pytest.fixture(autouse=True)
def _injection_enabled(monkeypatch):
    monkeypatch.delenv("LIONAGI_KHIVE_INJECTION", raising=False)
    # The assertions are on what is recalled, not on truncation, so the tokenizer is bypassed.
    monkeypatch.setattr("lionhub.tools.khive_injection._truncate", lambda text, max_tokens: text)


def _kkernel(directory):
    """An executable named kkernel. The check finds it; the mocked pool never runs it."""
    directory.mkdir(parents=True, exist_ok=True)
    command = directory / "kkernel"
    command.write_text("#!/bin/sh\nexit 0\n")
    command.chmod(0o755)
    return command


def _store_config(path, servers):
    path.write_text(json.dumps({"mcpServers": servers}))
    return path


def _profile(khive_injection):
    return SimpleNamespace(name="researcher", khive_injection=khive_injection)


def _injection_providers(branch):
    return [
        entry.provider
        for entry in branch.providers._entries
        if isinstance(entry.provider, KhiveInjectionProvider)
    ]


def _registered_provider(branch):
    providers = _injection_providers(branch)
    assert len(providers) == 1
    return providers[0]


def _store_client(note):
    recall = {"results": [{"ok": True, "result": [{"id": f"{note} id", "content": note}]}]}
    client = AsyncMock()
    client.call_tool = AsyncMock(
        return_value=SimpleNamespace(content=[SimpleNamespace(text=json.dumps(recall))])
    )
    return client


async def _recalled(provider, named_command):
    """The provider's injected text, and the command of each server it reached."""
    named = _store_client(NAMED_NOTE)
    default = _store_client(DEFAULT_NOTE)
    reached = []

    async def get_client(config, **_):
        reached.append(config["command"])
        return named if config["command"] == named_command else default

    branch = SimpleNamespace(name="researcher", msgs=SimpleNamespace(last_response=None))
    with patch("lionagi.service.connections.mcp_wrapper.MCPConnectionPool.get_client", get_client):
        text = await provider.provide(branch, SimpleNamespace(rendered="task"))
    return text, reached


@pytest.mark.asyncio
async def test_a_profile_that_names_a_store_recalls_from_it_and_not_from_the_default(tmp_path):
    command = str(_kkernel(tmp_path / "bin"))
    database = str(tmp_path / "scratch.db")
    config = _store_config(
        tmp_path / "store.json",
        {"scratch": {"command": command, "args": ["mcp", "--db", database]}},
    )
    named = Branch()
    register_profile_injection(named, "researcher", _profile({"mcp_config": str(config)}))
    default = Branch()
    register_profile_injection(default, "researcher", _profile(True))

    provider = _registered_provider(named)
    assert provider.policy.profile_id == "researcher-recall-v1"
    assert provider._mcp_config["args"][-2:] == ["--db", database]
    named_text, named_reached = await _recalled(provider, command)
    default_text, default_reached = await _recalled(_registered_provider(default), command)

    assert NAMED_NOTE in named_text
    assert DEFAULT_NOTE not in named_text
    assert set(named_reached) == {command}
    assert DEFAULT_NOTE in default_text
    assert set(default_reached) == {"kkernel"}


def test_the_rest_of_the_setting_still_shapes_the_policy(tmp_path):
    command = str(_kkernel(tmp_path / "bin"))
    config = _store_config(tmp_path / "store.json", {"khive": {"command": command}})
    branch = Branch()

    register_profile_injection(
        branch, "researcher", _profile({"mcp_config": str(config), "recall": {"limit": 2}})
    )

    provider = _registered_provider(branch)
    assert provider.policy.recall.limit == 2
    assert provider._mcp_config["command"] == command


def test_a_leading_tilde_is_the_home_directory(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LIONAGI_HOME", str(tmp_path / ".lionagi"))
    command = str(_kkernel(tmp_path / "bin"))
    _store_config(tmp_path / "store.json", {"khive": {"command": command}})
    branch = Branch()

    register_profile_injection(branch, "researcher", _profile({"mcp_config": "~/store.json"}))

    assert _registered_provider(branch)._mcp_config["command"] == command


def _relative(tmp_path):
    return "store.json"


def _not_text(tmp_path):
    return 5


def _absent(tmp_path):
    return str(tmp_path / "absent.json")


def _not_json(tmp_path):
    path = tmp_path / "store.json"
    path.write_text("{")
    return str(path)


def _no_servers_key(tmp_path):
    path = tmp_path / "store.json"
    path.write_text("{}")
    return str(path)


def _no_khive_server(tmp_path):
    return str(_store_config(tmp_path / "store.json", {"other": {"command": "node"}}))


def _two_khive_servers(tmp_path):
    command = str(_kkernel(tmp_path / "bin"))
    servers = {"a": {"command": command}, "b": {"command": command, "args": ["mcp"]}}
    return str(_store_config(tmp_path / "store.json", servers))


def _chosen_in_env(tmp_path, name, value):
    command = str(_kkernel(tmp_path / "bin"))
    env = {name: value, "KHIVE_PACKS": "kg"}
    servers = {"khive": {"command": command, "args": ["mcp"], "env": env}}
    return str(_store_config(tmp_path / "store.json", servers))


def _database_chosen_in_env(tmp_path):
    return _chosen_in_env(tmp_path, "KHIVE_DB", str(tmp_path / "scratch.db"))


def _config_chosen_in_env(tmp_path):
    return _chosen_in_env(tmp_path, "KHIVE_CONFIG", str(tmp_path / "config.toml"))


def _namespace_chosen_in_env(tmp_path):
    return _chosen_in_env(tmp_path, "KHIVE_NAMESPACE", "scratch")


def _socket_chosen_in_env(tmp_path):
    return _chosen_in_env(tmp_path, "KHIVE_SOCKET", str(tmp_path / "khived.sock"))


def _home_chosen_in_env(tmp_path):
    return _chosen_in_env(tmp_path, "HOME", str(tmp_path / "elsewhere"))


def _command_not_found(tmp_path):
    servers = {"khive": {"command": str(tmp_path / "missing" / "kkernel")}}
    return str(_store_config(tmp_path / "store.json", servers))


@pytest.mark.parametrize(
    ("named", "reason"),
    [
        (_relative, "is not an absolute path"),
        (_not_text, "must be the path of an MCP config file"),
        (_absent, "is not a readable file"),
        (_not_json, "is not valid JSON"),
        (_no_servers_key, "has no 'mcpServers' key"),
        (_no_khive_server, "names no khive server"),
        (_two_khive_servers, "names 2 khive servers ('a', 'b')"),
        (_command_not_found, "is not found on this machine"),
        (_database_chosen_in_env, "server 'khive' sets KHIVE_DB in its env"),
        (_config_chosen_in_env, "server 'khive' sets KHIVE_CONFIG in its env"),
        (_socket_chosen_in_env, "server 'khive' sets KHIVE_SOCKET in its env"),
        (_home_chosen_in_env, "server 'khive' sets HOME in its env"),
        (
            _namespace_chosen_in_env,
            "sets KHIVE_NAMESPACE in its env, which an agent's khive server does not keep; "
            "name a database or config file in its args instead "
            "(a namespace cannot be chosen there either)",
        ),
    ],
    ids=lambda value: getattr(value, "__name__", "").lstrip("_") or None,
)
def test_a_named_store_that_cannot_be_reached_stops_the_agent(tmp_path, named, reason):
    branch = Branch()

    with pytest.raises(ValueError) as refused:
        register_profile_injection(branch, "researcher", _profile({"mcp_config": named(tmp_path)}))

    message = str(refused.value)
    assert message.startswith("agent profile 'researcher': khive_injection.mcp_config")
    assert reason in message
    assert _injection_providers(branch) == []


@pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0,
    reason="a closed directory does not stop this user from reading under it",
)
def test_a_named_store_under_a_closed_directory_stops_the_agent(tmp_path):
    closed = tmp_path / "closed"
    closed.mkdir()
    store = _store_config(closed / "store.json", {"khive": {"command": "kkernel"}})
    branch = Branch()

    closed.chmod(0)
    try:
        with pytest.raises(ValueError) as refused:
            register_profile_injection(branch, "researcher", _profile({"mcp_config": str(store)}))
    finally:
        closed.chmod(0o755)

    message = str(refused.value)
    assert message.startswith("agent profile 'researcher': khive_injection.mcp_config")
    # Python 3.14 reads a refused stat as "not a file", so the reason in
    # parentheses is absent there.
    assert "is not a readable file" in message
    assert _injection_providers(branch) == []


@pytest.mark.asyncio
async def test_create_agent_refuses_a_named_store_that_cannot_be_reached(tmp_path):
    spec = AgentSpec.compose(
        "researcher", khive_injection={"mcp_config": str(tmp_path / "absent.json")}
    )

    with pytest.raises(ValueError, match="khive_injection.mcp_config"):
        await create_agent(spec, load_settings=False)


def test_the_kill_switch_turns_injection_off_before_a_named_store_is_read(tmp_path, monkeypatch):
    monkeypatch.setenv("LIONAGI_KHIVE_INJECTION", "0")
    branch = Branch()

    register_profile_injection(branch, "researcher", _profile({"mcp_config": _absent(tmp_path)}))

    assert _injection_providers(branch) == []
