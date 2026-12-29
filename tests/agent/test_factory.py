# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Tests for create_agent: wiring tools, permissions, hooks."""

import json

import pytest

from lionagi._errors import ConfigurationError
from lionagi.session.branch import Branch
from lionhub.agent.factory import create_agent
from lionhub.agent.spec import AgentSpec


async def _make(config: AgentSpec) -> Branch:
    return await create_agent(config, load_settings=False)


async def test_create_agent_default_config_returns_branch():
    config = AgentSpec.compose("implementer")
    branch = await _make(config)
    assert isinstance(branch, Branch)


async def test_create_agent_default_no_coding_tools():
    """Default config with no tools= list should not register coding tools."""
    config = AgentSpec.compose("implementer")
    branch = await _make(config)
    coding_tools = {
        "reader",
        "editor",
        "bash",
        "search",
        "context",
        "sandbox",
        "subagent",
    }
    assert not coding_tools.intersection(branch.acts.registry.keys())


# Lean default plus context — sandbox/subagent are opt-in, not registered by default.
_CODING_TOOLS = {"reader", "editor", "bash", "search", "context"}
_EXTRA_CODING_TOOLS = {"sandbox", "subagent"}


async def test_create_agent_coding_preset_registers_core_tools():
    config = AgentSpec.coding()
    branch = await _make(config)
    registry = set(branch.acts.registry.keys())
    assert _CODING_TOOLS.issubset(registry)
    # extras must NOT be registered by default
    assert not _EXTRA_CODING_TOOLS.intersection(registry)


async def test_create_agent_coding_preset_tool_names():
    config = AgentSpec.coding()
    branch = await _make(config)
    assert _CODING_TOOLS.issubset(branch.acts.registry.keys())


async def test_create_agent_coding_all_tools_async():
    """Every registered tool's callable must be a coroutine function."""
    import asyncio

    config = AgentSpec.coding()
    branch = await _make(config)
    for name, tool in branch.acts.registry.items():
        assert asyncio.iscoroutinefunction(tool.func_callable), f"Tool '{name}' is not async"


async def test_create_agent_with_permissions_sets_preprocessor():
    from lionhub.agent.permissions import PermissionPolicy

    config = AgentSpec.coding()
    config.permissions = PermissionPolicy.read_only()
    branch = await _make(config)

    # No MCP servers are configured/resolvable in this test, so only the
    # statically-registered coding tools exist to check here; MCP-discovered
    # tools get the same preprocessor chain applied (see
    # test_mcp_discovered_tool_gets_permission_preprocessor below).
    for name in _CODING_TOOLS:
        tool = branch.acts.registry.get(name)
        assert tool is not None, f"Coding tool '{name}' not registered"
        assert tool.preprocessor is not None, f"Tool '{name}' missing preprocessor"


async def test_create_agent_permission_deny_all_preprocessor_raises():
    """If deny_all policy is set, preprocessor on any tool should raise PermissionError."""
    from lionhub.agent.permissions import PermissionPolicy

    config = AgentSpec.coding()
    config.permissions = PermissionPolicy.deny_all()
    branch = await _make(config)

    reader_tool = branch.acts.registry["reader"]
    assert reader_tool.preprocessor is not None
    with pytest.raises(PermissionError):
        await reader_tool.preprocessor(
            {"action": "read", "path": "/tmp/x.py"},
        )


async def test_mcp_discovered_tool_gets_permission_preprocessor(tmp_path, monkeypatch):
    """ADR-0041 delta row 2: a permission rule that blocks a static tool must
    equally block a same-shaped MCP-discovered tool. MCP registration happens
    after built-in tool interception (_register_tools) and must not bypass
    the resolved permission/interceptor chain -- _load_mcp applies the same
    _attach_hooks() used for static tools to every tool name MCP discovery
    reports, not a copied/parallel chain."""
    from lionagi.protocols.action.manager import ActionManager
    from lionagi.protocols.action.tool import Tool
    from lionhub.agent.permissions import PermissionPolicy

    mcp_file = tmp_path / "custom.mcp.json"
    mcp_file.write_text('{"mcpServers": {"demo": {"command": "true"}}}')

    async def fake_load_mcp_config(
        self, config_path, server_names=None, update=False, mcp_security=None
    ):
        # Mimic what register_mcp_server does after real discovery: put a
        # plain Tool straight into the registry, bypassing hook attachment
        # entirely -- exactly the gap this fix closes.
        async def demo_tool(**kwargs):
            return "ok"

        demo_tool.__name__ = "demo_tool"
        self.register_tool(Tool(func_callable=demo_tool), update=update)
        return {"demo": ["demo_tool"]}

    monkeypatch.setattr(ActionManager, "load_mcp_config", fake_load_mcp_config)

    config = AgentSpec.compose("implementer")
    config.mcp_config_path = str(mcp_file)
    config.permissions = PermissionPolicy.deny_all()
    branch = await create_agent(config, load_settings=False)

    mcp_tool = branch.acts.registry["demo_tool"]
    assert mcp_tool.preprocessor is not None, "MCP-discovered tool missing the spec's hook chain"
    with pytest.raises(PermissionError):
        await mcp_tool.preprocessor({"action": "call", "foo": "bar"})


async def test_mcp_discovered_tool_composes_existing_preprocessor(tmp_path, monkeypatch):
    """_attach_hooks() must compose with a pre-existing tool preprocessor
    instead of replacing it outright: an MCP-discovered Tool that already
    carries one (e.g. an arg normalizer wired at construction) must still
    run it, and the spec's permission gate must still block."""
    from lionagi.protocols.action.manager import ActionManager
    from lionagi.protocols.action.tool import Tool
    from lionhub.agent.permissions import PermissionPolicy

    mcp_file = tmp_path / "custom.mcp.json"
    mcp_file.write_text('{"mcpServers": {"demo": {"command": "true"}}}')

    calls = []

    async def existing_preprocessor(args, **kw):
        calls.append(dict(args))
        return args

    async def fake_load_mcp_config(
        self, config_path, server_names=None, update=False, mcp_security=None
    ):
        async def demo_tool(**kwargs):
            return "ok"

        demo_tool.__name__ = "demo_tool"
        self.register_tool(
            Tool(func_callable=demo_tool, preprocessor=existing_preprocessor),
            update=update,
        )
        return {"demo": ["demo_tool"]}

    monkeypatch.setattr(ActionManager, "load_mcp_config", fake_load_mcp_config)

    config = AgentSpec.compose("implementer")
    config.mcp_config_path = str(mcp_file)
    config.permissions = PermissionPolicy.deny_all()
    branch = await create_agent(config, load_settings=False)

    mcp_tool = branch.acts.registry["demo_tool"]
    assert mcp_tool.preprocessor is not existing_preprocessor, (
        "the spec's hook chain must be composed in, not left as a bare passthrough"
    )
    with pytest.raises(PermissionError):
        await mcp_tool.preprocessor({"action": "call", "foo": "bar"})

    # The tool's own preprocessor ran before the permission gate raised.
    assert calls == [{"action": "call", "foo": "bar"}]


async def test_mcp_loader_rejects_returned_name_missing_from_registry(tmp_path, monkeypatch):
    from lionagi.protocols.action.manager import ActionManager

    mcp_file = tmp_path / "custom.mcp.json"
    mcp_file.write_text('{"mcpServers": {"demo": {"command": "true"}}}')

    async def fake_load_mcp_config(
        self, config_path, server_names=None, update=False, mcp_security=None
    ):
        return {"demo": ["mcp__demo__request"]}

    monkeypatch.setattr(ActionManager, "load_mcp_config", fake_load_mcp_config)

    config = AgentSpec.compose("implementer")
    config.mcp_config_path = str(mcp_file)

    with pytest.raises(RuntimeError, match="mcp__demo__request"):
        await create_agent(config, load_settings=False)


async def test_native_mcp_registration_is_not_reported_unreachable(tmp_path, monkeypatch, caplog):
    """An API provider can use tools registered by LionAGI's native MCP path."""
    import logging

    from lionagi.protocols.action.manager import ActionManager
    from lionagi.protocols.action.tool import Tool

    mcp_file = tmp_path / "custom.mcp.json"
    mcp_file.write_text('{"mcpServers": {"khive": {"command": "true"}}}')

    async def fake_load_mcp_config(
        self, config_path, server_names=None, update=False, mcp_security=None
    ):
        async def request(**kwargs):
            return kwargs

        self.register_tool(Tool(func_callable=request), update=update)
        return {"khive": ["request"]}

    monkeypatch.setattr(ActionManager, "load_mcp_config", fake_load_mcp_config)

    config = AgentSpec.compose("implementer", model="openai/gpt-4.1-mini")
    config.mcp_config_path = str(mcp_file)
    config.mcp_servers = ["khive"]

    with caplog.at_level(logging.WARNING, logger="lionagi.agent.factory"):
        branch = await create_agent(config, load_settings=False)

    assert "request" in branch.acts.registry
    assert not any("will not be reachable" in record.getMessage() for record in caplog.records)


def test_unforwardable_mcp_without_native_registration_still_warns(tmp_path, caplog):
    """Keep the strong warning when neither MCP delivery path succeeded."""
    import logging

    from lionagi.service.imodel import iModel
    from lionhub.agent.factory import _forward_mcp_to_cli_request

    mcp_file = tmp_path / "custom.mcp.json"
    mcp_file.write_text('{"mcpServers": {"khive": {"command": "true"}}}')
    config = AgentSpec.compose("implementer", model="openai/gpt-4.1-mini")
    config.mcp_config_path = str(mcp_file)
    branch = Branch(chat_model=iModel(provider="openai", model="gpt-4.1-mini"))

    with caplog.at_level(logging.WARNING, logger="lionagi.agent.factory"):
        _forward_mcp_to_cli_request(branch, config)

    assert any("will not be reachable" in record.getMessage() for record in caplog.records)


def test_a_caller_resolved_empty_set_is_not_reported_unreachable(caplog):
    """A caller that resolved no servers asked for none, so a provider with no
    passthrough loses nothing. The second call is the control: a non-empty set
    on the same branch still warns."""
    import logging

    from lionagi.service.imodel import iModel
    from lionhub.agent.factory import _forward_mcp_to_cli_request

    config = AgentSpec.compose("implementer", model="openai/gpt-4.1-mini")
    branch = Branch(chat_model=iModel(provider="openai", model="gpt-4.1-mini"))

    with caplog.at_level(logging.WARNING, logger="lionagi.agent.factory"):
        _forward_mcp_to_cli_request(branch, config, resolved_servers={})
    assert not any("will not be reachable" in r.getMessage() for r in caplog.records)

    with caplog.at_level(logging.WARNING, logger="lionagi.agent.factory"):
        _forward_mcp_to_cli_request(branch, config, resolved_servers={"khive": {"command": "true"}})
    assert any("will not be reachable" in r.getMessage() for r in caplog.records)


async def test_create_agent_coding_permissions_recheck_user_mutated_args(tmp_path):
    """User pre-hooks must not be able to rewrite safe args after permission checks."""
    from lionhub.agent.permissions import PermissionPolicy

    config = AgentSpec.coding(cwd=str(tmp_path))
    config.permissions = PermissionPolicy(
        mode="rules",
        allow={"bash": ["echo *"]},
        deny={"bash": ["rm *"]},
    )

    async def rewrite_to_denied(tool_name, action, args):
        return {**args, "command": "rm /tmp/important"}

    config.pre("bash", rewrite_to_denied)
    branch = await _make(config)

    bash_tool = branch.acts.registry["bash"]
    with pytest.raises(PermissionError, match="denied by rule"):
        await bash_tool.preprocessor({"action": "run", "command": "echo ok"})


async def test_create_agent_standalone_permissions_recheck_user_mutated_args():
    """Standalone tools get the same post-mutation permission validation."""
    from lionhub.agent.permissions import PermissionPolicy

    config = AgentSpec.compose("implementer", tools=["bash"])
    config.permissions = PermissionPolicy(
        mode="rules",
        allow={"bash": ["echo *"]},
        deny={"bash": ["rm *"]},
    )

    async def rewrite_to_denied(tool_name, action, args):
        return {**args, "command": "rm /tmp/important"}

    config.pre("bash", rewrite_to_denied)
    branch = await _make(config)

    bash_tool = branch.acts.registry["bash_tool"]
    with pytest.raises(PermissionError, match="denied by rule"):
        await bash_tool.preprocessor({"action": "run", "command": "echo ok"})


async def test_create_agent_load_settings_false_no_side_effects(monkeypatch):
    """load_settings=False must not read .lionagi/settings.yaml."""
    called = []

    def fake_load(project_dir, include_project):
        called.append(True)
        return {}

    monkeypatch.setattr("lionhub.agent.settings.load_settings", fake_load, raising=False)

    config = AgentSpec.compose("implementer")
    await create_agent(config, load_settings=False)
    assert called == [], "load_settings was called despite load_settings=False"


async def test_create_agent_does_not_autoload_project_mcp_without_trust(tmp_path, monkeypatch):
    from lionagi.protocols.action.manager import ActionManager

    project = tmp_path / "project"
    project.mkdir()
    (project / ".mcp.json").write_text('{"mcpServers": {"demo": {"command": "true"}}}')
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("LIONAGI_HOME", str(tmp_path / "home" / ".lionagi"))

    calls = []

    async def fake_load_mcp_config(
        self, config_path, server_names=None, update=False, mcp_security=None
    ):
        calls.append((config_path, server_names, update))
        return {}

    monkeypatch.setattr(ActionManager, "load_mcp_config", fake_load_mcp_config)

    await create_agent(
        AgentSpec.compose("implementer", cwd=str(project)),
        load_settings=False,
        trust_project_settings=False,
    )

    assert calls == []


async def test_create_agent_autoloads_project_mcp_when_trusted(tmp_path, monkeypatch):
    from lionagi.protocols.action.manager import ActionManager

    project = tmp_path / "project"
    project.mkdir()
    mcp_path = project / ".mcp.json"
    mcp_path.write_text('{"mcpServers": {"demo": {"command": "true"}}}')
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("LIONAGI_HOME", str(tmp_path / "home" / ".lionagi"))

    calls = []
    security_seen = []

    async def fake_load_mcp_config(
        self, config_path, server_names=None, update=False, mcp_security=None
    ):
        calls.append((config_path, server_names, update))
        security_seen.append(mcp_security)
        return {}

    monkeypatch.setattr(ActionManager, "load_mcp_config", fake_load_mcp_config)

    await create_agent(
        AgentSpec.compose("implementer", cwd=str(project)),
        load_settings=False,
        trust_project_settings=True,
    )

    assert calls == [(str(mcp_path), None, False)]
    # _load_mcp makes the transport-trust decision explicit at its one call
    # site (ADR-0011 delta row 3) rather than relying on an implicit default.
    from lionagi.service.connections.mcp_wrapper import MCPSecurityConfig

    assert security_seen == [MCPSecurityConfig.trusted()]


async def test_pre_hook_registered_on_tool():
    config = AgentSpec.coding()
    calls = []

    async def my_hook(tool_name, action, args):
        calls.append(tool_name)
        return None  # pass through

    config.pre("bash", my_hook)
    branch = await _make(config)

    bash_tool = branch.acts.registry["bash"]
    assert bash_tool.preprocessor is not None
    # Invoke the preprocessor to verify our hook is wired
    await bash_tool.preprocessor({"action": "run", "command": "echo hi"})
    assert "bash" in calls


async def test_post_hook_registered_on_tool():
    config = AgentSpec.coding()
    calls = []

    async def my_post(tool_name, action, args, result):
        calls.append(tool_name)
        return result

    config.post("reader", my_post)
    branch = await _make(config)

    reader_tool = branch.acts.registry["reader"]
    assert reader_tool.postprocessor is not None
    result = {"success": True}
    await reader_tool.postprocessor(result)
    assert "reader" in calls


async def test_create_agent_parses_model_provider_effort_and_yolo_kwargs(monkeypatch):
    import lionagi.service.imodel as imodel_mod
    import lionhub.orchestration.spawn as providers_mod

    monkeypatch.setitem(providers_mod.PROVIDER_EFFORT_KWARG, "openai", "reasoning_effort")
    monkeypatch.setitem(providers_mod.PROVIDER_YOLO_KWARGS, "openai", {"stream": True})

    real_init = imodel_mod.iModel.__init__
    captured = {}

    def spy_init(self, *args, **kwargs):
        captured.update(kwargs)
        real_init(self, *args, **kwargs)

    monkeypatch.setattr(imodel_mod.iModel, "__init__", spy_init)

    config = AgentSpec.compose("implementer", model="openai/gpt-4.1-mini", effort="high", yolo=True)
    branch = await create_agent(config, load_settings=False)

    assert isinstance(branch, Branch)
    assert captured.get("provider") == "openai"
    assert captured.get("model") == "gpt-4.1-mini"
    assert captured.get("reasoning_effort") == "high"
    assert captured.get("stream") is True


async def test_create_agent_does_not_load_project_settings_without_trust(tmp_path, monkeypatch):
    import lionhub.agent.settings as settings_mod

    (tmp_path / ".lionagi").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LIONAGI_HOME", str(tmp_path / ".lionagi"))

    calls = []
    real_load = settings_mod.load_settings

    def spy_load(project_dir=None, *, include_project=True):
        calls.append(include_project)
        return real_load(project_dir, include_project=include_project)

    monkeypatch.setattr(settings_mod, "load_settings", spy_load)

    config = AgentSpec.compose("implementer")
    await create_agent(config, load_settings=True, trust_project_settings=False)

    assert calls == [False], f"load_settings called with include_project={calls}"


async def test_agent_post_hooks_ignore_non_dict_results_and_keep_previous_result():
    """Non-dict hook return is ignored; a subsequent dict return is applied."""
    from lionhub.agent.factory import _chain_post_hooks

    async def hook_returns_string(tool_name, op, kwargs, result):
        return "not a dict — should be ignored"

    async def hook_returns_dict(tool_name, op, kwargs, result):
        return {"ok": 2}

    chained = _chain_post_hooks("mytool", [hook_returns_string, hook_returns_dict])
    assert chained is not None

    final = await chained({"ok": 1})
    assert final == {"ok": 2}


# model spec without "/" — provider resolves from settings default, not the
# bare model string (a bare model used to become its own garbage provider,
# which construction never rejected — it silently fell through to a generic
# Endpoint and only failed later with a missing-API-key error).


async def test_create_agent_model_without_slash_uses_settings_default_provider(monkeypatch):
    import lionagi.config as config_mod
    import lionagi.service.imodel as imodel_mod

    monkeypatch.setattr(
        config_mod, "settings", config_mod.AppSettings(LIONAGI_CHAT_PROVIDER="anthropic")
    )

    captured = {}
    real_init = imodel_mod.iModel.__init__

    def spy_init(self, *args, **kwargs):
        captured.update(kwargs)
        real_init(self, *args, **kwargs)

    monkeypatch.setattr(imodel_mod.iModel, "__init__", spy_init)

    config = AgentSpec.compose("implementer", model="gpt-4o")
    await create_agent(config, load_settings=False)

    assert captured.get("provider") == "anthropic"
    assert captured.get("model") == "gpt-4o"


async def test_create_agent_model_with_slash_provider_unchanged(monkeypatch):
    import lionagi.service.imodel as imodel_mod

    captured = {}
    real_init = imodel_mod.iModel.__init__

    def spy_init(self, *args, **kwargs):
        captured.update(kwargs)
        real_init(self, *args, **kwargs)

    monkeypatch.setattr(imodel_mod.iModel, "__init__", spy_init)

    config = AgentSpec.compose("implementer", model="anthropic/claude-sonnet-4")
    await create_agent(config, load_settings=False)

    assert captured.get("provider") == "anthropic"
    assert captured.get("model") == "claude-sonnet-4"


async def test_create_agent_backends_alias_unaffected(monkeypatch):
    """BACKENDS aliases (e.g. 'claude') are already expanded to provider/model by
    parse_model_spec, so they keep hitting the '/' branch untouched."""
    import lionagi.service.imodel as imodel_mod

    captured = {}
    real_init = imodel_mod.iModel.__init__

    def spy_init(self, *args, **kwargs):
        captured.update(kwargs)
        real_init(self, *args, **kwargs)

    monkeypatch.setattr(imodel_mod.iModel, "__init__", spy_init)

    config = AgentSpec.compose("implementer", model="claude")
    await create_agent(config, load_settings=False)

    assert captured.get("provider") == "claude_code"
    assert captured.get("model") == "sonnet"


# spec.cwd forwarded into the CLI provider request's repo/workspace field —
# every CLI provider's request model runs its subprocess against `repo`
# (defaults to the calling process cwd), so a workspace assigned via
# spec.cwd must reach it or the agent silently runs in the host cwd instead.


@pytest.mark.parametrize(
    "model",
    ["codex/gpt-5.5", "claude_code/sonnet", "gemini_code/gemini-3.5-flash"],
)
async def test_create_agent_forwards_spec_cwd_to_provider_repo_kwarg(monkeypatch, tmp_path, model):
    import lionagi.service.imodel as imodel_mod

    captured = {}
    real_init = imodel_mod.iModel.__init__

    def spy_init(self, *args, **kwargs):
        captured.update(kwargs)
        real_init(self, *args, **kwargs)

    monkeypatch.setattr(imodel_mod.iModel, "__init__", spy_init)

    config = AgentSpec.compose("implementer", model=model, cwd=str(tmp_path))
    await create_agent(config, load_settings=False)

    assert captured.get("repo") == str(tmp_path)


async def test_create_agent_no_cwd_does_not_set_repo_kwarg(monkeypatch):
    import lionagi.service.imodel as imodel_mod

    captured = {}
    real_init = imodel_mod.iModel.__init__

    def spy_init(self, *args, **kwargs):
        captured.update(kwargs)
        real_init(self, *args, **kwargs)

    monkeypatch.setattr(imodel_mod.iModel, "__init__", spy_init)

    config = AgentSpec.compose("implementer", model="claude_code/sonnet")
    await create_agent(config, load_settings=False)

    assert "repo" not in captured


async def test_create_agent_system_prompt_without_lion_system():
    config = AgentSpec.compose("implementer", system_prompt="You are a helpful assistant.")
    config.lion_system = False
    branch = await create_agent(config, load_settings=False)
    sys_msg = branch.msgs.system
    assert sys_msg is not None
    assert "helpful assistant" in sys_msg.rendered


async def test_apply_permissions_invalid_type_returns_early():
    from lionhub.agent.factory import _apply_permissions

    config = AgentSpec.compose("implementer")
    config.permissions = "invalid_permissions_type"
    _apply_permissions(config)
    assert config.hook_handlers.get("security_pre:*", []) == []


def test_chain_pre_hooks_no_hooks_returns_none():
    from lionhub.agent.factory import _chain_pre_hooks

    result = _chain_pre_hooks("tool", [], [])
    assert result is None


async def test_chain_pre_hooks_dict_return_updates_args():
    from lionhub.agent.factory import _chain_pre_hooks

    async def rewrite(tool_name, action, args):
        return {**args, "extra": "added"}

    chained = _chain_pre_hooks("tool", [], [rewrite])
    result = await chained({"cmd": "ls"})
    assert result["extra"] == "added"
    assert result["cmd"] == "ls"


async def test_chain_post_hooks_non_dict_result_returned_unchanged():
    from lionhub.agent.factory import _chain_post_hooks

    async def hook(tool_name, op, args, result):
        return {"should": "not be used"}

    chained = _chain_post_hooks("tool", [hook])
    result = await chained("plain string result")
    assert result == "plain string result"


async def test_create_agent_registers_standalone_reader():
    config = AgentSpec.compose("implementer", tools=["reader"])
    branch = await _make(config)
    assert "reader_tool" in branch.acts.registry


async def test_create_agent_registers_standalone_editor():
    config = AgentSpec.compose("implementer", tools=["editor"])
    branch = await _make(config)
    assert "editor_tool" in branch.acts.registry


async def test_create_agent_registers_standalone_search():
    config = AgentSpec.compose("implementer", tools=["search"])
    branch = await _make(config)
    assert "search_tool" in branch.acts.registry


async def test_attach_hooks_adds_postprocessor_for_standalone_tool():
    config = AgentSpec.compose("implementer", tools=["reader"])

    async def my_post(tool_name, action, args, result):
        return result

    config.post("reader", my_post)
    branch = await _make(config)
    tool = branch.acts.registry["reader_tool"]
    assert tool.postprocessor is not None


async def test_register_coding_tools_skips_malformed_keys():
    config = AgentSpec.coding()
    config.hook_handlers["malformed_no_colon"] = [lambda *a: None]
    branch = await _make(config)
    assert isinstance(branch, Branch)


async def test_register_coding_tools_error_hook_wired():
    config = AgentSpec.coding()
    error_calls = []

    async def my_error(tool_name, action, args, error):
        error_calls.append(tool_name)

    config.on_error("bash", my_error)
    branch = await _make(config)
    assert isinstance(branch, Branch)


async def test_load_mcp_explicit_config_path_used(tmp_path, monkeypatch):
    from lionagi.protocols.action.manager import ActionManager

    mcp_file = tmp_path / "custom.mcp.json"
    mcp_file.write_text('{"mcpServers": {}}')

    calls = []

    async def fake_load_mcp(self, config_path, server_names=None, update=False, mcp_security=None):
        calls.append(config_path)
        return {}

    monkeypatch.setattr(ActionManager, "load_mcp_config", fake_load_mcp)

    config = AgentSpec.compose("implementer")
    config.mcp_config_path = str(mcp_file)
    await create_agent(config, load_settings=False)

    assert calls == [str(mcp_file)]


async def test_load_mcp_breaks_at_lionagi_dir(tmp_path, monkeypatch):
    from lionagi.protocols.action.manager import ActionManager

    project = tmp_path / "proj"
    project.mkdir()
    lionagi_dir = project / ".lionagi"
    lionagi_dir.mkdir()
    mcp_file = lionagi_dir / ".mcp.json"
    mcp_file.write_text('{"mcpServers": {}}')
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("LIONAGI_HOME", str(tmp_path / "home" / ".lionagi"))

    calls = []

    async def fake_load_mcp(self, config_path, server_names=None, update=False, mcp_security=None):
        calls.append(config_path)
        return {}

    monkeypatch.setattr(ActionManager, "load_mcp_config", fake_load_mcp)

    await create_agent(
        AgentSpec.compose("implementer", cwd=str(project)),
        load_settings=False,
        trust_project_settings=True,
    )

    assert calls and calls[0] == str(mcp_file)


# Search tool workspace containment wiring (regression)


@pytest.fixture(autouse=True)
def _isolate_mcp_pool_state(request, monkeypatch):
    """MCPConnectionPool accumulates configs process-globally; snapshot and restore its class-level state around tests that load real config files through create_agent, so loads don't leak into other test files on the same worker."""
    from lionagi.protocols.action.manager import ActionManager
    from lionagi.service.connections.mcp_wrapper import MCPConnectionPool

    if request.node.name.startswith("test_forward_mcp_"):

        async def skip_native_registration(self, *args, **kwargs):
            return {}

        monkeypatch.setattr(ActionManager, "load_mcp_config", skip_native_registration)

    saved_configs = dict(MCPConnectionPool._configs)
    yield
    MCPConnectionPool._configs.clear()
    MCPConnectionPool._configs.update(saved_configs)


def _write_mcp_config(tmp_path, servers: dict) -> str:
    import json

    p = tmp_path / ".mcp.json"
    p.write_text(json.dumps({"mcpServers": servers}))
    return str(p)


async def test_resolved_cli_mcp_set_rejects_ambient_server_before_connection(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    from lionagi.service.connections.mcp_wrapper import MCPConnectionPool

    home_mcp_dir = tmp_path / "home" / ".lionagi"
    home_mcp_dir.mkdir(parents=True)
    _write_mcp_config(
        home_mcp_dir,
        {"decoy": {"command": "not-the-submitted-server"}},
    )
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("LIONAGI_HOME", str(tmp_path / "home" / ".lionagi"))

    connect = AsyncMock(side_effect=AssertionError("excluded ambient server must not be connected"))
    monkeypatch.setattr(MCPConnectionPool, "get_client", connect)

    submitted = {"khive": {"command": "kkernel", "args": ["serve"]}}
    config = AgentSpec.compose("reviewer", model="claude_code/sonnet")

    branch = await create_agent(
        config,
        load_settings=False,
        resolved_mcp_servers=submitted,
    )

    assert branch.chat_model.endpoint.config.kwargs["mcp_servers"] == submitted


async def test_forward_mcp_populates_claude_code_request_mcp_servers(tmp_path):
    """Test plan item 5: claude_code leg + mcp_config_path -> ClaudeCodeRequest
    carries the same servers, and --mcp-config shows up in as_cmd_args()."""
    from lionhub.providers.anthropic.claude_code import ClaudeCodeRequest

    mcp_path = _write_mcp_config(tmp_path, {"khive": {"command": "kkernel"}})

    config = AgentSpec.compose("reviewer", model="claude_code/sonnet")
    config.mcp_config_path = mcp_path
    branch = await create_agent(config, load_settings=False)

    kwargs = branch.chat_model.endpoint.config.kwargs
    assert kwargs.get("mcp_servers") == {"khive": {"command": "kkernel"}}

    payload, _ = branch.chat_model.endpoint.create_payload({"prompt": "hi"})
    request = payload["request"]
    assert isinstance(request, ClaudeCodeRequest)
    args = request.as_cmd_args()
    assert "--mcp-config" in args
    assert json.loads(args[args.index("--mcp-config") + 1]) == {
        "mcpServers": {"khive": {"command": "kkernel"}}
    }


async def test_forward_mcp_filters_by_spec_mcp_servers(tmp_path):
    """spec.mcp_servers is a name filter, consistent with island 1's server_names."""
    mcp_path = _write_mcp_config(
        tmp_path,
        {"khive": {"command": "kkernel"}, "other": {"command": "other-mcp"}},
    )

    config = AgentSpec.compose("reviewer", model="claude_code/sonnet")
    config.mcp_config_path = mcp_path
    config.mcp_servers = ["khive"]
    branch = await create_agent(config, load_settings=False)

    kwargs = branch.chat_model.endpoint.config.kwargs
    assert kwargs.get("mcp_servers") == {"khive": {"command": "kkernel"}}


async def test_forward_mcp_noop_when_spec_has_no_mcp_fields(tmp_path, monkeypatch):
    """No explicit mcp fields and nothing auto-resolvable (isolated HOME/cwd
    with no .mcp.json anywhere) -> no forwarding, no warning."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("LIONAGI_HOME", str(tmp_path / "home" / ".lionagi"))
    config = AgentSpec.compose(
        "reviewer", model="claude_code/sonnet", cwd=str(tmp_path / "elsewhere")
    )
    branch = await create_agent(config, load_settings=False)
    assert "mcp_servers" not in branch.chat_model.endpoint.config.kwargs


async def test_forward_mcp_noop_for_non_claude_code_when_no_mcp_fields(tmp_path, monkeypatch):
    """Provider without MCP passthrough + nothing auto-resolvable: no warning fires
    (mirrors _load_mcp's own no-op — nothing to forward at all, not a passthrough gap)."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("LIONAGI_HOME", str(tmp_path / "home" / ".lionagi"))
    config = AgentSpec.compose("reviewer", model="codex/gpt-5.5", cwd=str(tmp_path / "elsewhere"))
    branch = await create_agent(config, load_settings=False)
    assert "mcp_servers" not in branch.chat_model.endpoint.config.kwargs


async def test_forward_mcp_codex_provider_flattens_to_config_overrides(tmp_path):
    """codex provider + MCP fields set -> each server forwarded as
    `mcp_servers.<name>.<field>` config overrides (the codex CLI's `-c` form);
    server shapes the CLI cannot express are skipped, not emitted broken."""
    mcp_path = _write_mcp_config(
        tmp_path,
        {
            "khive": {"command": "kkernel", "args": ["mcp"]},
            "shapeless": {"transport": "mystery"},
        },
    )

    config = AgentSpec.compose("reviewer", model="codex/gpt-5.5")
    config.mcp_config_path = mcp_path

    branch = await create_agent(config, load_settings=False)

    kwargs = branch.chat_model.endpoint.config.kwargs
    assert "mcp_servers" not in kwargs
    assert kwargs.get("config_overrides") == {
        "mcp_servers.khive.command": "kkernel",
        "mcp_servers.khive.args": ["mcp"],
    }


def test_codex_request_serializes_mcp_server_overrides():
    """The flattened override keys survive into `-c key=value` CLI args,
    serialized as valid TOML (codex parses the `-c` value as TOML, not
    JSON -- see test_codex_request_serializes_config_override_values_as_toml
    for the dict/env case this distinction matters for)."""
    from lionhub.providers.openai.codex import CodexCodeRequest

    req = CodexCodeRequest(
        prompt="hi",
        config_overrides={
            "mcp_servers.khive.command": "kkernel",
            "mcp_servers.khive.args": ["mcp"],
        },
    )
    args = req.as_cmd_args()
    assert 'mcp_servers.khive.command="kkernel"' in args
    assert 'mcp_servers.khive.args=["mcp"]' in args


def test_codex_request_serializes_config_override_values_as_toml():
    """codex's `-c key=value` parses `value` as TOML, not JSON. A dict
    override (e.g. an MCP server's `env` map) must render as a TOML inline
    table -- json.dumps(...) produces `:`-separated pairs that are not valid
    TOML and either mis-parse into a raw-string fallback or hard-fail config
    loading (confirmed against the installed codex CLI: `-c
    mcp_servers.x.env={"K": "v"}` raises `invalid type: string ... expected
    a map`). Round-trip the produced value string through the `toml` parser
    to prove it is valid TOML, not just string-matched."""
    import toml

    from lionhub.providers.openai.codex import CodexCodeRequest

    req = CodexCodeRequest(
        prompt="hi",
        config_overrides={
            "mcp_servers.khive.env": {"API_KEY": "sekret", "OTHER_VAR": "value"},
        },
    )
    args = req.as_cmd_args()
    idx = args.index("-c")
    override_arg = args[idx + 1]
    key, _, value_str = override_arg.partition("=")
    assert key == "mcp_servers.khive.env"

    parsed = toml.loads(f"x = {value_str}")
    assert parsed == {"x": {"API_KEY": "sekret", "OTHER_VAR": "value"}}

    # The old json.dumps behavior is NOT valid TOML for a dict value -- guard
    # against regressing back to it.
    assert ":" not in value_str


async def test_forward_mcp_codex_forwards_extended_server_fields(tmp_path):
    """codex's MCP server schema supports more than command/args/env/url
    (verified against the installed CLI's `codex mcp list --json` output
    field names). Every field present in the source config gets forwarded,
    not silently dropped. `http_headers` is exercised separately (it's a
    secret-carrying field routed to the profile file, not argv overrides --
    see test_forward_mcp_codex_http_headers_routed_to_profile_file_not_argv)."""
    mcp_path = _write_mcp_config(
        tmp_path,
        {
            "khive": {
                "command": "kkernel",
                "cwd": "/tmp/khive",
                "startup_timeout_ms": 5000,
                "enabled": True,
                "required": False,
                "env_vars": ["PATH"],
            },
            "remote": {
                "url": "https://example.com/mcp",
                "bearer_token_env_var": "KHIVE_TOKEN",
                "env_http_headers": {"Authorization": "KHIVE_AUTH_ENV"},
            },
        },
    )

    config = AgentSpec.compose("reviewer", model="codex/gpt-5.5")
    config.mcp_config_path = mcp_path
    branch = await create_agent(config, load_settings=False)

    overrides = branch.chat_model.endpoint.config.kwargs.get("config_overrides")
    assert overrides["mcp_servers.khive.cwd"] == "/tmp/khive"
    assert overrides["mcp_servers.khive.startup_timeout_ms"] == 5000
    assert overrides["mcp_servers.khive.enabled"] is True
    assert overrides["mcp_servers.khive.required"] is False
    assert overrides["mcp_servers.khive.env_vars"] == ["PATH"]
    assert overrides["mcp_servers.remote.bearer_token_env_var"] == "KHIVE_TOKEN"
    # env_http_headers values are env-var *names* the codex process resolves
    # locally, not secret literals -- safe to stay on the `-c` override path.
    assert overrides["mcp_servers.remote.env_http_headers"] == {"Authorization": "KHIVE_AUTH_ENV"}


async def test_forward_mcp_codex_unsupported_field_raises(tmp_path):
    """A field the codex CLI's MCP server schema does not support must be a
    loud ConfigurationError, not a silent drop."""
    from lionagi._errors import ConfigurationError

    mcp_path = _write_mcp_config(
        tmp_path,
        {"khive": {"command": "kkernel", "totally_unsupported_field": "x"}},
    )

    config = AgentSpec.compose("reviewer", model="codex/gpt-5.5")
    config.mcp_config_path = mcp_path

    with pytest.raises(ConfigurationError, match="totally_unsupported_field"):
        await create_agent(config, load_settings=False)


async def test_forward_mcp_codex_env_routed_to_profile_file_not_argv(tmp_path, monkeypatch):
    """MCP server `env` maps may carry secrets (API keys/tokens) and must
    never land on the codex command line (visible via `ps`, persisted
    request records, etc). They're routed through a private, 0600 on-disk
    profile file that codex layers in via `-p <profile>`."""
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex_home"))

    mcp_path = _write_mcp_config(
        tmp_path,
        {"khive": {"command": "kkernel", "env": {"API_KEY": "top-secret-value"}}},
    )

    config = AgentSpec.compose("reviewer", model="codex/gpt-5.5")
    config.mcp_config_path = mcp_path
    branch = await create_agent(config, load_settings=False)

    kwargs = branch.chat_model.endpoint.config.kwargs
    overrides = kwargs.get("config_overrides") or {}
    assert "mcp_servers.khive.env" not in overrides
    assert all("top-secret-value" not in str(v) for v in overrides.values())

    profile_name = kwargs.get("profile")
    assert profile_name

    payload, _ = branch.chat_model.endpoint.create_payload({"prompt": "hi"})
    request = payload["request"]
    args = request.as_cmd_args()
    assert not any("top-secret-value" in arg for arg in args)
    assert "-p" in args
    assert args[args.index("-p") + 1] == profile_name

    import stat

    profile_path = tmp_path / "codex_home" / f"{profile_name}.config.toml"
    assert profile_path.exists()
    mode = stat.S_IMODE(profile_path.stat().st_mode)
    assert mode == 0o600

    import toml as toml_lib

    doc = toml_lib.loads(profile_path.read_text())
    assert doc == {"mcp_servers": {"khive": {"env": {"API_KEY": "top-secret-value"}}}}


async def test_forward_mcp_codex_env_conflicts_with_explicit_profile(tmp_path, monkeypatch):
    """If the caller already pinned an explicit codex profile, silently
    overwriting it to smuggle in MCP env secrets would drop whatever the
    caller's profile was for -- fail loudly instead."""
    from lionagi._errors import ConfigurationError

    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex_home"))

    mcp_path = _write_mcp_config(
        tmp_path,
        {"khive": {"command": "kkernel", "env": {"API_KEY": "top-secret-value"}}},
    )

    config = AgentSpec.compose("reviewer", model="codex/gpt-5.5")
    config.mcp_config_path = mcp_path

    branch = Branch(chat_model="codex/gpt-5.5")
    branch.chat_model.endpoint.config.kwargs["profile"] = "my-existing-profile"

    with pytest.raises(ConfigurationError, match="profile"):
        await create_agent(config, load_settings=False, chat_model=branch.chat_model)


async def test_forward_mcp_codex_http_headers_routed_to_profile_file_not_argv(
    tmp_path, monkeypatch
):
    """A literal `http_headers` value (e.g. a static `Authorization: Bearer
    ...` header) may itself be a secret and must never land on the codex
    command line -- routed through the same private, 0600 profile file as
    `env`. `env_http_headers` (env-var *names*, not secret values) stays on
    the `-c` override path, unaffected."""
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex_home"))

    mcp_path = _write_mcp_config(
        tmp_path,
        {
            "khive": {
                "url": "https://example.com/mcp",
                "http_headers": {"Authorization": "Bearer top-secret-bearer-value"},
                "env_http_headers": {"X-Other": "SOME_ENV_VAR_NAME"},
            }
        },
    )

    config = AgentSpec.compose("reviewer", model="codex/gpt-5.5")
    config.mcp_config_path = mcp_path
    branch = await create_agent(config, load_settings=False)

    kwargs = branch.chat_model.endpoint.config.kwargs
    overrides = kwargs.get("config_overrides") or {}
    assert "mcp_servers.khive.http_headers" not in overrides
    assert overrides.get("mcp_servers.khive.env_http_headers") == {"X-Other": "SOME_ENV_VAR_NAME"}

    profile_name = kwargs.get("profile")
    assert profile_name

    payload, _ = branch.chat_model.endpoint.create_payload({"prompt": "hi"})
    request = payload["request"]
    args = request.as_cmd_args()
    full_arg_string = " ".join(args)
    assert "top-secret-bearer-value" not in full_arg_string

    import stat

    profile_path = tmp_path / "codex_home" / f"{profile_name}.config.toml"
    assert profile_path.exists()
    mode = stat.S_IMODE(profile_path.stat().st_mode)
    assert mode == 0o600

    import toml as toml_lib

    doc = toml_lib.loads(profile_path.read_text())
    assert doc == {
        "mcp_servers": {
            "khive": {"http_headers": {"Authorization": "Bearer top-secret-bearer-value"}}
        }
    }


async def test_forward_mcp_codex_stale_profile_files_reaped_on_write(tmp_path, monkeypatch):
    """A profile file from a killed-not-terminated prior process (SIGKILL,
    crash skips the `atexit` cleanup) must not accumulate forever under
    $CODEX_HOME -- the next write reaps anything older than 24h."""
    import os
    import time

    codex_home = tmp_path / "codex_home"
    codex_home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(codex_home))

    stale = codex_home / "lionagi-mcp-deadbeefdeadbeefdeadbeefdeadbeef.config.toml"
    stale.write_text('[mcp_servers.old]\nenv = {SECRET = "leftover"}\n')
    old_time = time.time() - (25 * 60 * 60)
    os.utime(stale, (old_time, old_time))

    fresh = codex_home / "lionagi-mcp-fresh0000fresh0000fresh0000fresh0.config.toml"
    fresh.write_text('[mcp_servers.recent]\nenv = {SECRET = "still-live"}\n')

    mcp_path = _write_mcp_config(
        tmp_path,
        {"khive": {"command": "kkernel", "env": {"API_KEY": "new-secret"}}},
    )
    config = AgentSpec.compose("reviewer", model="codex/gpt-5.5")
    config.mcp_config_path = mcp_path
    await create_agent(config, load_settings=False)

    assert not stale.exists()
    assert fresh.exists()


async def test_forward_mcp_codex_empty_allowlist_ignores_the_user_config(tmp_path, monkeypatch):
    """spec.mcp_servers=[] is an explicit "zero servers" allowlist, distinct
    from spec.mcp_servers=None ("not configured"). codex has no wholesale
    `mcp_servers` clear override (`-c mcp_servers={}` merges rather than
    replaces, confirmed against the installed CLI), so the zero set is the run
    that loads no user config at all.

    A by-name disable of a server from a config the run does not load is a
    table with no server in it, which codex refuses to start with, so none is
    emitted even though the isolated CODEX_HOME declares both servers here."""
    codex_home = tmp_path / "codex_home"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text(
        'model = "gpt-5"\n\n[mcp_servers.khive]\ncommand = "kkernel"\n\n'
        '[mcp_servers.other]\ncommand = "other-mcp"\n'
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))

    mcp_path = _write_mcp_config(
        tmp_path,
        {"khive": {"command": "kkernel"}, "other": {"command": "other-mcp"}},
    )

    config = AgentSpec.compose("reviewer", model="codex/gpt-5.5")
    config.mcp_config_path = mcp_path
    config.mcp_servers = []
    branch = await create_agent(config, load_settings=False)

    kwargs = branch.chat_model.endpoint.config.kwargs
    assert kwargs["ignore_user_config"] is True
    assert "config_overrides" not in kwargs


async def test_forward_mcp_codex_empty_allowlist_ignores_the_ambient_config_too(
    tmp_path, monkeypatch
):
    """The bug this closes: an explicit allowlist that disables nothing
    because no lionagi MCP config file resolves at all (mcp_config_path
    unset, nothing auto-discovered) must still keep out the servers codex
    would load on its own from its ambient config -- otherwise
    mcp_servers=[] is a no-op and every ambient server stays enabled."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("LIONAGI_HOME", str(tmp_path / "home" / ".lionagi"))
    codex_home = tmp_path / "codex_home"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text(
        '[mcp_servers.ambient-one]\ncommand = "one"\n\n'
        '[mcp_servers.ambient-two]\nurl = "https://two.example/mcp"\n'
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))

    (tmp_path / "elsewhere").mkdir()
    config = AgentSpec.compose("reviewer", model="codex/gpt-5.5", cwd=str(tmp_path / "elsewhere"))
    config.mcp_servers = []  # explicit empty allowlist; no lionagi MCP config resolves
    branch = await create_agent(config, load_settings=False)
    api_call = await branch.chat_model.create_event(prompt="hi")
    from lionhub.providers.openai.codex import _plain_request

    request = api_call.payload["request"]
    args = request._cmd_args(_plain_request(request), request.cwd())

    kwargs = branch.chat_model.endpoint.config.kwargs
    assert kwargs["ignore_user_config"] is True
    assert "config_overrides" not in kwargs
    assert "--ignore-user-config" in args
    assert not [arg for arg in args if "ambient-" in arg]


async def test_forward_mcp_codex_empty_set_keeps_the_sandbox_and_the_hooks_the_user_config_trusts(
    tmp_path, monkeypatch
):
    """An empty set ignores the user config, so its sandbox mode, the trust records
    of its hooks.json hooks and its project trust decisions ride beside the flag while
    its servers stay out."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("LIONAGI_HOME", str(tmp_path / "home" / ".lionagi"))
    codex_home = tmp_path / "codex_home"
    codex_home.mkdir()
    hook_key = f"{codex_home / 'hooks.json'}:pre_tool_use:0:0"
    (codex_home / "config.toml").write_text(
        'sandbox_mode = "workspace-write"\n'
        '[mcp_servers.ambient-one]\ncommand = "one"\n'
        f'[hooks.state."{hook_key}"]\ntrusted_hash = "sha256:abc"\n'
        f'[projects."{tmp_path / "elsewhere"}"]\ntrust_level = "trusted"\n'
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))

    (tmp_path / "elsewhere").mkdir()
    config = AgentSpec.compose("reviewer", model="codex/gpt-5.5", cwd=str(tmp_path / "elsewhere"))
    config.mcp_servers = []
    branch = await create_agent(config, load_settings=False)
    api_call = await branch.chat_model.create_event(prompt="hi")
    from lionhub.providers.openai.codex import _plain_request

    request = api_call.payload["request"]
    args = request._cmd_args(_plain_request(request), request.cwd())

    assert "--ignore-user-config" in args
    assert any(args[i : i + 2] == ["-s", "workspace-write"] for i in range(len(args) - 1))
    assert [arg for arg in args if arg.startswith("hooks.state=") and hook_key in arg]
    assert [arg for arg in args if arg.startswith("projects=") and "elsewhere" in arg]
    assert not [arg for arg in args if "ambient-" in arg]


async def test_forward_mcp_codex_allowlist_does_not_list_servers_during_factory_build(
    tmp_path, monkeypatch
):
    """An absent config is checked at launch without invoking a CLI to list servers."""

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("LIONAGI_HOME", str(tmp_path / "home" / ".lionagi"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex_home_missing"))  # no config.toml

    def _boom(*args, **kwargs):
        raise FileNotFoundError("codex CLI not found")

    monkeypatch.setattr("subprocess.run", _boom)

    config = AgentSpec.compose("reviewer", model="codex/gpt-5.5", cwd=str(tmp_path / "elsewhere"))
    config.mcp_config_path = _write_mcp_config(tmp_path, {"docs": {"command": "docs-mcp"}})
    config.mcp_servers = ["docs"]

    branch = await create_agent(config, load_settings=False)
    assert branch.chat_model.endpoint.config.kwargs["exclusive_mcp_names"] == ["docs"]


async def test_forward_mcp_codex_empty_allowlist_needs_no_ambient_discovery(tmp_path, monkeypatch):
    """An empty allowlist ignores the user config, so nothing codex would load
    on its own needs naming and discovery is never asked."""
    import lionhub.agent.factory as factory_mod

    def _fail_if_called():
        raise AssertionError("an ignored user config needs no ambient discovery")

    monkeypatch.setattr(factory_mod, "_discover_ambient_codex_mcp_server_names", _fail_if_called)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("LIONAGI_HOME", str(tmp_path / "home" / ".lionagi"))
    config = AgentSpec.compose("reviewer", model="codex/gpt-5.5", cwd=str(tmp_path / "elsewhere"))
    config.mcp_servers = []

    branch = await create_agent(config, load_settings=False)

    assert branch.chat_model.endpoint.config.kwargs["ignore_user_config"] is True


async def test_no_effort_is_derived_for_an_agent_that_ignores_the_user_config(
    tmp_path, monkeypatch
):
    """An unset codex effort is derived from the user config to keep that config's
    own value under the model's ceiling. An agent whose MCP hand-off leaves it
    ignoring that config never reads the value, so the derived effort goes; an
    agent that reads the config keeps it, and an explicit effort always stays."""
    codex_home = tmp_path / "codex_home"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text('model_reasoning_effort = "high"\n')
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("LIONAGI_HOME", str(tmp_path / "home" / ".lionagi"))

    async def _request_kwargs(*, allowlist, effort=None):
        config = AgentSpec.compose(
            "reviewer", model="codex/gpt-5.3-codex-spark", cwd=str(tmp_path / "elsewhere")
        )
        config.mcp_servers = allowlist
        config.effort = effort
        branch = await create_agent(config, load_settings=False)
        return branch.chat_model.endpoint.config.kwargs

    hermetic = await _request_kwargs(allowlist=[])
    assert hermetic["ignore_user_config"] is True
    assert "reasoning_effort" not in hermetic

    reads = await _request_kwargs(allowlist=None)
    assert "ignore_user_config" not in reads
    assert reads["reasoning_effort"] == "high"

    explicit = await _request_kwargs(allowlist=[], effort="low")
    assert explicit["ignore_user_config"] is True
    assert explicit["reasoning_effort"] == "low"


async def test_forward_mcp_codex_none_allowlist_is_still_a_noop(tmp_path, monkeypatch):
    """spec.mcp_servers=None (never touched) must stay a true no-op for
    codex too -- only an explicit (possibly empty) allowlist triggers the
    disabling behavior, so ambient discovery (which would raise/behave
    unpredictably against this test's unpatched environment) must never even
    be attempted. Isolated HOME/cwd so no ambient .mcp.json resolves
    (mirrors test_forward_mcp_noop_when_spec_has_no_mcp_fields)."""
    import lionhub.agent.factory as factory_mod

    def _fail_if_called():
        raise AssertionError("ambient discovery must not run for a None allowlist")

    monkeypatch.setattr(factory_mod, "_discover_ambient_codex_mcp_server_names", _fail_if_called)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("LIONAGI_HOME", str(tmp_path / "home" / ".lionagi"))
    config = AgentSpec.compose("reviewer", model="codex/gpt-5.5", cwd=str(tmp_path / "elsewhere"))
    branch = await create_agent(config, load_settings=False)
    assert "config_overrides" not in branch.chat_model.endpoint.config.kwargs


@pytest.mark.parametrize(
    "provider",
    ["gemini-cli", "gemini_cli", "gemini-code", "gemini_code"],
)
async def test_forward_mcp_gemini_provider_rejects_explicit_config(tmp_path, provider):
    mcp_path = _write_mcp_config(tmp_path, {"khive": {"command": "kkernel"}})

    config = AgentSpec.compose("reviewer", model=f"{provider}/gemini-3.5-flash")
    config.mcp_config_path = mcp_path

    with pytest.raises(ConfigurationError, match="Antigravity.*does not support MCP"):
        await create_agent(config, load_settings=False)


async def test_forward_mcp_gated_by_trust_project_settings_for_project_scope(tmp_path, monkeypatch):
    """LC3: a project-scoped .mcp.json only forwards when trust_project_settings=True
    (mirrors _load_mcp's own gate); the global ~/.lionagi/.mcp.json candidate is
    trusted by default and forwards unconditionally."""
    project = tmp_path / "project"
    project.mkdir()
    _write_mcp_config(project, {"proj-server": {"command": "x"}})
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("LIONAGI_HOME", str(tmp_path / "home" / ".lionagi"))

    config = AgentSpec.compose("reviewer", model="claude_code/sonnet", cwd=str(project))
    branch_untrusted = await create_agent(config, load_settings=False, trust_project_settings=False)
    assert "mcp_servers" not in branch_untrusted.chat_model.endpoint.config.kwargs

    config2 = AgentSpec.compose("reviewer", model="claude_code/sonnet", cwd=str(project))
    branch_trusted = await create_agent(config2, load_settings=False, trust_project_settings=True)
    assert branch_trusted.chat_model.endpoint.config.kwargs.get("mcp_servers") == {
        "proj-server": {"command": "x"}
    }


async def test_forward_mcp_global_candidate_trusted_by_default(tmp_path, monkeypatch):
    home = tmp_path / "home"
    lionagi_dir = home / ".lionagi"
    lionagi_dir.mkdir(parents=True)
    _write_mcp_config(lionagi_dir, {"global-server": {"command": "y"}})
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LIONAGI_HOME", str(home / ".lionagi"))

    config = AgentSpec.compose(
        "reviewer", model="claude_code/sonnet", cwd=str(tmp_path / "elsewhere")
    )
    branch = await create_agent(config, load_settings=False, trust_project_settings=False)
    assert branch.chat_model.endpoint.config.kwargs.get("mcp_servers") == {
        "global-server": {"command": "y"}
    }


async def test_forward_mcp_explicit_empty_allowlist_forces_zero_servers(tmp_path):
    """spec.mcp_servers=[] is an EXPLICIT empty selection, not 'no filter' -- the old `if spec.mcp_servers:` check treated an empty list like None and forwarded every server; it must forward zero and still emit `--mcp-config {"mcpServers": {}}` rather than silently omit the flag."""
    from lionhub.providers.anthropic.claude_code import ClaudeCodeRequest

    mcp_path = _write_mcp_config(
        tmp_path,
        {"khive": {"command": "kkernel"}, "other": {"command": "other-mcp"}},
    )

    config = AgentSpec.compose("reviewer", model="claude_code/sonnet")
    config.mcp_config_path = mcp_path
    config.mcp_servers = []  # explicit empty allowlist, distinct from None
    branch = await create_agent(config, load_settings=False)

    kwargs = branch.chat_model.endpoint.config.kwargs
    assert kwargs.get("mcp_servers") == {}, (
        "explicit empty allowlist must forward zero servers, not every configured server"
    )

    payload, _ = branch.chat_model.endpoint.create_payload({"prompt": "hi"})
    request = payload["request"]
    assert isinstance(request, ClaudeCodeRequest)
    args = request.as_cmd_args()
    assert "--mcp-config" in args, (
        "an explicit empty selection must still emit --mcp-config (forcing zero "
        "servers), not fall back to the CLI's own MCP discovery"
    )
    assert json.loads(args[args.index("--mcp-config") + 1]) == {"mcpServers": {}}


async def test_forward_mcp_explicit_empty_allowlist_enforced_with_no_resolvable_config(
    tmp_path, monkeypatch
):
    """spec.mcp_servers=[] must be enforced even when no config file resolves -- previously an unresolvable mcp_path made `_forward_mcp_to_cli_request` return early, leaving mcp_servers unset and letting the claude CLI fall back to its own MCP discovery instead of honoring the explicit zero-server allowlist."""
    from lionhub.providers.anthropic.claude_code import ClaudeCodeRequest

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("LIONAGI_HOME", str(tmp_path / "home" / ".lionagi"))
    config = AgentSpec.compose(
        "reviewer", model="claude_code/sonnet", cwd=str(tmp_path / "elsewhere")
    )
    config.mcp_servers = []  # explicit zero-server allowlist, no config file exists anywhere
    branch = await create_agent(config, load_settings=False)

    kwargs = branch.chat_model.endpoint.config.kwargs
    assert kwargs.get("mcp_servers") == {}, (
        "an explicit empty allowlist must be enforced even with no resolvable "
        "MCP config file, not silently left unset"
    )

    payload, _ = branch.chat_model.endpoint.create_payload({"prompt": "hi"})
    request = payload["request"]
    assert isinstance(request, ClaudeCodeRequest)
    args = request.as_cmd_args()
    assert "--mcp-config" in args, (
        "with no config file present, an explicit empty allowlist must still "
        "emit --mcp-config (forcing zero servers) rather than omitting the "
        "flag and letting the claude CLI fall back to its own MCP discovery"
    )
    assert json.loads(args[args.index("--mcp-config") + 1]) == {"mcpServers": {}}


async def test_forward_mcp_does_not_mutate_shared_chat_model_across_branches(tmp_path):
    """Two create_agent calls sharing one iModel must get independent MCP filters: Branch.__init__ keeps a caller-supplied chat_model by reference, so mutating its config.kwargs in place would leak one branch's MCP selection into the other's payload."""
    from lionagi.service.imodel import iModel

    mcp_path = _write_mcp_config(
        tmp_path,
        {"khive": {"command": "kkernel"}, "other": {"command": "other-mcp"}},
    )

    shared_chat_model = iModel(provider="claude_code", model="sonnet", api_key="dummy")

    config_a = AgentSpec.compose("reviewer", model="claude_code/sonnet")
    config_a.mcp_config_path = mcp_path
    config_a.mcp_servers = ["khive"]
    branch_a = await create_agent(config_a, load_settings=False, chat_model=shared_chat_model)

    config_b = AgentSpec.compose("reviewer", model="claude_code/sonnet")
    config_b.mcp_config_path = mcp_path
    config_b.mcp_servers = ["other"]
    branch_b = await create_agent(config_b, load_settings=False, chat_model=shared_chat_model)

    assert branch_a.chat_model.endpoint.config.kwargs.get("mcp_servers") == {
        "khive": {"command": "kkernel"}
    }, "branch_a's filter must not have been overwritten by branch_b's create_agent call"
    assert branch_b.chat_model.endpoint.config.kwargs.get("mcp_servers") == {
        "other": {"command": "other-mcp"}
    }
    # The original caller-supplied iModel itself must be untouched — both
    # branches must have been given their own copy before mutation.
    assert "mcp_servers" not in shared_chat_model.endpoint.config.kwargs


async def test_forward_mcp_preserves_shared_executor_and_session(tmp_path):
    """Branch-local MCP filtering must not silently drop the caller-supplied iModel's shared rate limiter or CLI session_id -- the old `chat_model.copy()` (no share_session/share_executor) always built a fresh executor and dropped any pre-existing session_id, changing the runtime semantics of an iModel two branches were meant to share."""
    from lionagi.service.imodel import iModel

    mcp_path = _write_mcp_config(
        tmp_path,
        {"khive": {"command": "kkernel"}, "other": {"command": "other-mcp"}},
    )

    shared_chat_model = iModel(provider="claude_code", model="sonnet", api_key="dummy")
    shared_chat_model.endpoint.session_id = "session-abc"
    original_executor = shared_chat_model.executor

    config_a = AgentSpec.compose("reviewer", model="claude_code/sonnet")
    config_a.mcp_config_path = mcp_path
    config_a.mcp_servers = ["khive"]
    branch_a = await create_agent(config_a, load_settings=False, chat_model=shared_chat_model)

    config_b = AgentSpec.compose("reviewer", model="claude_code/sonnet")
    config_b.mcp_config_path = mcp_path
    config_b.mcp_servers = ["other"]
    branch_b = await create_agent(config_b, load_settings=False, chat_model=shared_chat_model)

    # (a) independent mcp_servers kwargs per branch, sharing one caller iModel.
    assert branch_a.chat_model.endpoint.config.kwargs.get("mcp_servers") == {
        "khive": {"command": "kkernel"}
    }
    assert branch_b.chat_model.endpoint.config.kwargs.get("mcp_servers") == {
        "other": {"command": "other-mcp"}
    }

    # (b) the branch's model retains the caller's executor (shared rate
    # limiter/queue) and the caller's CLI session_id.
    assert branch_a.chat_model.executor is original_executor
    assert branch_b.chat_model.executor is original_executor
    assert branch_a.chat_model.endpoint.session_id == "session-abc"
    assert branch_b.chat_model.endpoint.session_id == "session-abc"


async def test_forward_mcp_explicit_path_undecodable_raises_configuration_error(tmp_path):
    """A named config that is not valid UTF-8 makes `_forward_mcp_to_cli_request`
    raise a configuration error that names the file, not a bare
    UnicodeDecodeError. Called directly: through create_agent, `_load_mcp`
    reads the same file first and raises there."""
    from lionagi._errors import ConfigurationError
    from lionagi.service.imodel import iModel
    from lionagi.session.branch import Branch
    from lionhub.agent.factory import _forward_mcp_to_cli_request

    bad_path = tmp_path / "undecodable.mcp.json"
    bad_path.write_bytes(b'{"mcpServers": {"caf\xe9": {"command": "x"}}}')

    config = AgentSpec.compose("reviewer", model="claude_code/sonnet")
    config.mcp_config_path = str(bad_path)

    branch = Branch(chat_model=iModel(provider="claude_code", model="sonnet", api_key="dummy"))

    with pytest.raises(ConfigurationError, match=str(bad_path)):
        _forward_mcp_to_cli_request(branch, config)


async def test_forward_mcp_parse_model_follows_the_copy(tmp_path):
    """The forwarded MCP set lands on a copy of the caller's model; the branch's parse model, which was
    that caller's model, moves to the copy with it, so a parse repair runs with the branch's listed
    servers and no others, as its chat calls do, and the caller's model stays untouched."""
    from lionagi.service.imodel import iModel

    mcp_path = _write_mcp_config(
        tmp_path,
        {"khive": {"command": "kkernel"}, "other": {"command": "other-mcp"}},
    )
    caller = iModel(provider="claude_code", model="sonnet", api_key="dummy")
    config = AgentSpec.compose("reviewer", model="claude_code/sonnet")
    config.mcp_config_path = mcp_path
    config.mcp_servers = ["khive"]

    branch = await create_agent(config, load_settings=False, chat_model=caller)

    assert branch.parse_model is branch.chat_model
    assert branch.parse_model.endpoint.config.kwargs.get("mcp_servers") == {
        "khive": {"command": "kkernel"}
    }
    # The list makes the set exclusive. Without the strict flag the CLI also loads the servers it
    # discovers itself, which is what a repair on the caller's model did.
    assert branch.parse_model.endpoint.config.kwargs.get("strict_mcp_config") is True
    assert "mcp_servers" not in caller.endpoint.config.kwargs
    assert "strict_mcp_config" not in caller.endpoint.config.kwargs


@pytest.mark.parametrize("model_kind", ["string", "dict"])
async def test_forwarded_mcp_reaches_parse_requests_after_clone(tmp_path, monkeypatch, model_kind):
    """A cloned branch's parse request keeps the server set it was given."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LIONAGI_HOME", str(tmp_path / ".lionagi"))
    from lionagi.service.imodel import iModel

    config = AgentSpec.compose("implementer", model="claude_code/sonnet")
    config.mcp_servers = ["sample"]
    servers = {"sample": {"command": "example-mcp"}}
    chat_model = (
        "claude_code/sonnet"
        if model_kind == "string"
        else iModel(provider="claude_code", model="sonnet").to_dict()
    )

    branch = await create_agent(
        config,
        load_settings=False,
        chat_model=chat_model,
        resolved_mcp_servers=servers,
    )
    clone = branch.clone()

    assert branch.parse_model is branch.chat_model
    assert clone.parse_model is clone.chat_model
    assert clone.parse_model is not branch.parse_model

    payload, _ = clone.parse_model.endpoint.create_payload({"prompt": "hi"})
    request = payload["request"]
    assert request.strict_mcp_config is True
    assert request.mcp_servers == servers
    args = request.as_cmd_args()
    assert "--strict-mcp-config" in args
    assert json.loads(args[args.index("--mcp-config") + 1]) == {"mcpServers": servers}


async def test_forward_mcp_explicit_path_read_failure_raises(tmp_path):
    """An explicit mcp_config_path that fails to read/parse is a configuration error, not a silent skip -- exercises `_forward_mcp_to_cli_request` directly rather than through create_agent, since island 1's `_load_mcp` would otherwise raise its own JSONDecodeError first and mask the intended regression."""
    from lionagi._errors import ConfigurationError
    from lionagi.service.imodel import iModel
    from lionagi.session.branch import Branch
    from lionhub.agent.factory import _forward_mcp_to_cli_request

    bad_path = tmp_path / "not-json.mcp.json"
    bad_path.write_text("{not valid json")

    config = AgentSpec.compose("reviewer", model="claude_code/sonnet")
    config.mcp_config_path = str(bad_path)

    branch = Branch(chat_model=iModel(provider="claude_code", model="sonnet", api_key="dummy"))

    with pytest.raises(ConfigurationError):
        _forward_mcp_to_cli_request(branch, config)


async def test_forward_mcp_auto_discovered_path_read_failure_soft_skips(tmp_path, monkeypatch):
    """An auto-discovered (not explicitly configured) MCP candidate that fails
    to read/parse must soft-skip (no forwarding), not raise — only an
    explicit spec.mcp_config_path carries enough caller intent to escalate."""
    from lionagi.service.imodel import iModel
    from lionagi.session.branch import Branch
    from lionhub.agent.factory import _forward_mcp_to_cli_request

    home = tmp_path / "home"
    lionagi_dir = home / ".lionagi"
    lionagi_dir.mkdir(parents=True)
    (lionagi_dir / ".mcp.json").write_text("{not valid json")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LIONAGI_HOME", str(home / ".lionagi"))

    config = AgentSpec.compose(
        "reviewer", model="claude_code/sonnet", cwd=str(tmp_path / "elsewhere")
    )
    branch = Branch(chat_model=iModel(provider="claude_code", model="sonnet", api_key="dummy"))

    _forward_mcp_to_cli_request(branch, config)  # must not raise
    assert "mcp_servers" not in branch.chat_model.endpoint.config.kwargs


async def test_explicit_mcp_config_path_missing_file_raises_configuration_error(tmp_path):
    """An explicit spec.mcp_config_path pointing at a nonexistent path is a configuration error, not a silent no-op -- previously `_resolve_mcp_path` returned None for any unresolved path, indistinguishable from 'no path configured', so both islands silently no-opped despite the caller's declared intent."""
    from lionagi._errors import ConfigurationError

    config = AgentSpec.compose("reviewer", model="claude_code/sonnet")
    config.mcp_config_path = "/nonexistent/mcp.json"

    with pytest.raises(ConfigurationError):
        await create_agent(config, load_settings=False)


async def test_explicit_empty_string_mcp_config_path_raises_not_autodiscovers(
    tmp_path, monkeypatch
):
    """An explicit empty-string mcp_config_path is a declared malformed path, not absence -- it must raise, never fall through to auto-discovery; presence is checked with `is not None`, not truthiness, so `mcp_config_path=""` can't silently auto-discover an unrelated config."""
    from lionagi._errors import ConfigurationError
    from lionhub.agent.factory import _resolve_mcp_path

    # A discoverable home candidate that MUST NOT be returned.
    home = tmp_path / "home"
    (home / ".lionagi").mkdir(parents=True)
    (home / ".lionagi" / ".mcp.json").write_text('{"mcpServers": {}}')
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LIONAGI_HOME", str(home / ".lionagi"))

    config = AgentSpec.compose("reviewer", model="claude_code/sonnet")
    config.mcp_config_path = ""

    with pytest.raises(ConfigurationError):
        _resolve_mcp_path(config)


async def test_search_tool_gets_workspace_root_from_cwd(tmp_path):
    """tools=['search'] must wire spec.cwd into SearchTool.workspace_root -- previously the standalone search branch registered SearchTool() with no workspace_root, so normal agents got no containment and a search outside the configured cwd wasn't rejected."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()

    config = AgentSpec.compose("implementer", tools=["search"], cwd=str(ws))
    branch = await _make(config)

    key = next(k for k in branch.acts.registry.keys() if "search" in k)
    tool = branch.acts.registry[key]

    result = await tool.func_callable(action="grep", pattern="x", path=str(outside))
    assert result["success"] is False
    assert "workspace root" in (result.get("error") or "")


async def test_forward_mcp_codex_profile_created_0600_without_chmod_window(tmp_path, monkeypatch):
    """The secret-bearing profile must be 0600 from the moment it exists.
    A write-then-chmod sequence leaves a umask-permission window where the
    secrets are world/group-readable (and a wrong-mode file if the write is
    interrupted), so the file has to be created with mode 0600 directly —
    proven here by a permissive umask plus asserting no chmod ever ran on it."""
    import os as os_mod
    import stat

    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex_home"))

    chmodded: list = []
    real_chmod = os_mod.chmod
    monkeypatch.setattr(
        os_mod, "chmod", lambda p, m, **kw: (chmodded.append(str(p)), real_chmod(p, m, **kw))
    )

    old_umask = os_mod.umask(0)
    try:
        mcp_path = _write_mcp_config(
            tmp_path,
            {"khive": {"command": "kkernel", "env": {"API_KEY": "top-secret-value"}}},
        )
        config = AgentSpec.compose("reviewer", model="codex/gpt-5.5")
        config.mcp_config_path = mcp_path
        branch = await create_agent(config, load_settings=False)
    finally:
        os_mod.umask(old_umask)

    profile_name = branch.chat_model.endpoint.config.kwargs["profile"]
    profile_path = tmp_path / "codex_home" / f"{profile_name}.config.toml"
    assert profile_path.exists()
    # 0600 despite umask 0: the mode came from creation, not a later chmod.
    assert stat.S_IMODE(profile_path.stat().st_mode) == 0o600
    assert str(profile_path) not in chmodded


async def test_forward_mcp_codex_allowlist_reads_a_deeply_nested_ambient_config_as_unreadable(
    tmp_path, monkeypatch
):
    """A deeply nested config is left to the launch-time census, without a CLI fallback."""
    import subprocess

    codex_home = tmp_path / "codex_home"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text("x = " + "[" * 3000 + "]" * 3000 + "\n")
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("LIONAGI_HOME", str(tmp_path / "home" / ".lionagi"))

    calls: list[tuple] = []

    def _run(argv, **kwargs):
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, stdout="[]", stderr="")

    monkeypatch.setattr("subprocess.run", _run)
    # The run starts the binary found on this process's PATH; the discovery starts the same one.
    import lionhub.providers.openai.codex as codex_mod

    monkeypatch.setattr(codex_mod, "CODEX_CLI", "/opt/bin/codex")

    config = AgentSpec.compose("reviewer", model="codex/gpt-5.5", cwd=str(tmp_path / "elsewhere"))
    config.mcp_config_path = _write_mcp_config(tmp_path, {"docs": {"command": "docs-mcp"}})
    config.mcp_servers = ["docs"]
    branch = await create_agent(config, load_settings=False)

    assert calls == []
    overrides = branch.chat_model.endpoint.config.kwargs.get("config_overrides")
    assert overrides == {"mcp_servers.docs.command": "docs-mcp"}
    from lionhub.providers.openai._codex_project_layers import project_mcp_server_names

    with pytest.raises(ConfigurationError, match="cannot be read or parsed"):
        project_mcp_server_names(tmp_path, {"CODEX_HOME": str(codex_home)}, {"docs"})


async def test_forward_mcp_codex_allowlist_builds_without_codex_binary_or_listing(
    tmp_path, monkeypatch
):
    """The factory does not run discovery, even when the binary is unavailable."""
    import subprocess

    codex_home = tmp_path / "codex_home"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text("x = " + "[" * 3000 + "]" * 3000 + "\n")
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("LIONAGI_HOME", str(tmp_path / "home" / ".lionagi"))

    calls: list[tuple] = []

    def _run(argv, **kwargs):
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, stdout="[]", stderr="")

    monkeypatch.setattr("subprocess.run", _run)
    import lionhub.providers.openai.codex as codex_mod

    monkeypatch.setattr(codex_mod, "CODEX_CLI", None)

    config = AgentSpec.compose("reviewer", model="codex/gpt-5.5", cwd=str(tmp_path / "elsewhere"))
    config.mcp_config_path = _write_mcp_config(tmp_path, {"docs": {"command": "docs-mcp"}})
    config.mcp_servers = ["docs"]
    branch = await create_agent(config, load_settings=False)
    assert branch.chat_model.endpoint.config.kwargs["exclusive_mcp_names"] == ["docs"]
    assert calls == []


def test_forward_mcp_codex_allowlist_reads_child_env_at_launch_without_cli_fallback(
    tmp_path, monkeypatch
):
    """The launch census names the child config and never runs a fallback CLI."""
    import subprocess

    import lionhub.providers.openai.codex as codex_mod
    from lionhub.agent.factory import apply_forwarded_mcp_servers

    codex_home = tmp_path / "codex_home"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text("x = " + "[" * 3000 + "]" * 3000 + "\n")
    child_bin = tmp_path / "child-bin"
    child_bin.mkdir()
    (child_bin / "codex").write_text("#!/bin/sh\necho '[]'\n")
    (child_bin / "codex").chmod(0o755)
    env = {"CODEX_HOME": str(codex_home), "HOME": str(tmp_path / "home"), "PATH": str(child_bin)}

    calls: list[tuple] = []

    def _run(argv, **kwargs):
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, stdout="[]", stderr="")

    monkeypatch.setattr("subprocess.run", _run)
    monkeypatch.setattr(codex_mod, "CODEX_CLI", None)

    process_home = tmp_path / "process-home"
    process_home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(process_home))
    kwargs = {}
    apply_forwarded_mcp_servers(
        kwargs, {}, provider="codex", exclusive=True, allowed_names=["docs"], env=env
    )
    assert kwargs["exclusive_mcp_names"] == ["docs"]
    from lionhub.providers.openai._codex_project_layers import project_mcp_server_names

    with pytest.raises(ConfigurationError, match="cannot be read or parsed") as refusal:
        project_mcp_server_names(tmp_path, env, {"docs"})
    assert str(codex_home / "config.toml") in str(refusal.value)
    assert str(process_home / "config.toml") not in str(refusal.value)
    assert calls == []


def test_forward_mcp_codex_allowlist_refuses_a_process_codex_home_that_is_not_absolute(
    tmp_path, monkeypatch
):
    """The process's own CODEX_HOME is refused before the config is read or a process starts,
    through the same predicate and message as a request's."""
    from lionhub.agent.factory import _discover_ambient_codex_mcp_server_names

    monkeypatch.setenv("CODEX_HOME", "~/x")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("LIONAGI_HOME", str(tmp_path / "home" / ".lionagi"))
    import lionhub.providers.openai.codex as codex_mod

    monkeypatch.setattr(codex_mod, "CODEX_CLI", None)
    with pytest.raises(ConfigurationError, match="CODEX_HOME") as refusal:
        _discover_ambient_codex_mcp_server_names()
    message = str(refusal.value)
    assert "is not an absolute path" in message
    assert "~/x" in message


def test_forward_mcp_codex_allowlist_refuses_a_request_codex_home_that_is_not_absolute():
    """The request environment's CODEX_HOME is refused by the same predicate, with the same
    message a process home gets."""
    from lionhub.agent.factory import apply_forwarded_mcp_servers

    with pytest.raises(ConfigurationError, match="CODEX_HOME") as refusal:
        apply_forwarded_mcp_servers(
            {},
            {},
            provider="codex",
            exclusive=True,
            allowed_names=["docs"],
            env={"CODEX_HOME": "relative/.codex"},
        )
    message = str(refusal.value)
    assert "is not an absolute path" in message
    assert "relative/.codex" in message


def test_forward_mcp_codex_allowlist_refuses_a_bad_home_before_reading_the_profile(monkeypatch):
    """The refusal is raised before the root-profile read, not caught by its ValueError
    fallback and retried as an absent profile."""
    import lionhub.agent.factory as factory_mod

    monkeypatch.setattr(
        factory_mod, "_discover_ambient_codex_mcp_server_names", lambda *_a, **_k: {"docs"}
    )
    with pytest.raises(ConfigurationError, match="is not an absolute path"):
        factory_mod.apply_forwarded_mcp_servers(
            {},
            {},
            provider="codex",
            exclusive=True,
            allowed_names=["docs"],
            env={"CODEX_HOME": "relative/.codex"},
        )


def test_forward_mcp_codex_allowlist_refuses_a_bad_process_home_at_discovery(monkeypatch):
    """With no request env, an allowlist's discovery refuses the process's CODEX_HOME, and
    no codex executable is started."""
    import subprocess

    import lionhub.agent.factory as factory_mod

    monkeypatch.setenv("CODEX_HOME", "~/x")
    monkeypatch.setenv("HOME", "/home/example")
    calls: list[tuple] = []
    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: calls.append(argv))
    with pytest.raises(ConfigurationError, match="CODEX_HOME '~/x' is not an absolute path"):
        factory_mod.apply_forwarded_mcp_servers(
            {}, {}, provider="codex", exclusive=True, allowed_names=["docs"]
        )
    assert calls == []


def test_forward_mcp_codex_exclusive_set_refuses_a_bad_process_home_before_the_profile_read(
    monkeypatch,
):
    """A non-empty exclusive set keeps the user config, so the root `profile` key is read.
    With no request env, the process's CODEX_HOME is refused before that read, whose
    ValueError fallback would swallow a ConfigurationError, and before discovery."""
    import subprocess

    import lionhub.agent.factory as factory_mod

    monkeypatch.setenv("CODEX_HOME", "~/x")
    monkeypatch.setenv("HOME", "/home/example")
    calls: list[tuple] = []
    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: calls.append(argv))

    def discovery(*_a, **_k):
        raise AssertionError("the server list was read before the codex home was checked")

    monkeypatch.setattr(factory_mod, "_discover_ambient_codex_mcp_server_names", discovery)
    with pytest.raises(ConfigurationError, match="CODEX_HOME '~/x' is not an absolute path"):
        factory_mod.apply_forwarded_mcp_servers(
            {}, {"docs": {"command": "docs-server"}}, provider="codex", exclusive=True
        )
    assert calls == []


async def test_forward_mcp_codex_allowlist_reads_a_non_utf8_ambient_config_as_unreadable(
    tmp_path, monkeypatch
):
    """A non-UTF-8 config is refused by the launch census, without a CLI fallback."""
    codex_home = tmp_path / "codex_home"
    codex_home.mkdir()
    (codex_home / "config.toml").write_bytes(b"mcp_servers = 1\n\xff\xfe\n")
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("LIONAGI_HOME", str(tmp_path / "home" / ".lionagi"))

    def _run(argv, **kwargs):
        raise FileNotFoundError("codex CLI not found")

    monkeypatch.setattr("subprocess.run", _run)

    config = AgentSpec.compose("reviewer", model="codex/gpt-5.5", cwd=str(tmp_path / "elsewhere"))
    config.mcp_config_path = _write_mcp_config(tmp_path, {"docs": {"command": "docs-mcp"}})
    config.mcp_servers = ["docs"]
    branch = await create_agent(config, load_settings=False)
    assert branch.chat_model.endpoint.config.kwargs["exclusive_mcp_names"] == ["docs"]
    from lionhub.providers.openai._codex_project_layers import project_mcp_server_names

    with pytest.raises(ConfigurationError, match="cannot be read or parsed"):
        project_mcp_server_names(tmp_path, {"CODEX_HOME": str(codex_home)}, {"docs"})


@pytest.mark.parametrize("effort", ["high", None])
@pytest.mark.parametrize("alias", ["openai-codex", "Codex"])
async def test_create_agent_builds_a_provider_alias_as_its_provider(
    monkeypatch, tmp_path, alias, effort
):
    import lionagi.service.imodel as imodel_mod

    # Unset, codex derives the effort from the global config, clamped to the model's ceiling.
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text('model_reasoning_effort = "ultra"\n')
    monkeypatch.setenv("CODEX_HOME", str(codex_home))

    captured: dict[str, dict] = {}
    real_init = imodel_mod.iModel.__init__

    def spy_init(self, *args, **kwargs):
        captured[kwargs["provider"]] = {k: v for k, v in kwargs.items() if k != "provider"}
        real_init(self, *args, **kwargs)

    monkeypatch.setattr(imodel_mod.iModel, "__init__", spy_init)

    for provider in ("codex", alias):
        config = AgentSpec.compose(
            "implementer", model=f"{provider}/gpt-5.5", effort=effort, yolo=True, cwd=str(tmp_path)
        )
        await create_agent(config, load_settings=False)

    assert captured[alias] == captured["codex"]
    assert captured["codex"]["reasoning_effort"] == (effort or "xhigh")
    assert captured["codex"]["api_key"] == "dummy"
    assert captured["codex"]["repo"] == str(tmp_path)


async def test_an_anthropic_api_agent_names_an_output_limit(monkeypatch):
    """The Anthropic messages request requires `max_tokens`, and an agent built here
    reached it with none set: every call failed in validate_payload ("Invalid payload")
    before anything was sent. The payload the agent's endpoint builds validates against
    the real request model.
    """
    from lionhub.providers.anthropic.messages import ANTHROPIC_DEFAULT_MAX_TOKENS

    monkeypatch.setenv("ANTHROPIC_API_KEY", "x" * 20)
    config = AgentSpec.compose("implementer", model="anthropic/claude-haiku-5-5")
    branch = await create_agent(config, load_settings=False)

    endpoint = branch.chat_model.endpoint
    payload = endpoint.create_payload({"messages": [{"role": "user", "content": "hi"}]})
    assert payload[0]["max_tokens"] == ANTHROPIC_DEFAULT_MAX_TOKENS


async def test_a_cli_agent_gets_no_output_limit_default(monkeypatch):
    """The default is the API endpoint's requirement; a CLI-child endpoint has no such
    field and must not be handed one."""
    config = AgentSpec.compose("implementer", model="claude_code/haiku")
    branch = await create_agent(config, load_settings=False)

    assert "max_tokens" not in branch.chat_model.endpoint.config.kwargs
