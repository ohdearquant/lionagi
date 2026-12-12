# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""A Claude agent carries the sandbox policy resolved for its agent profile name.

The exemption key is the agent profile the user passed, never the spec's role name.
"""

from __future__ import annotations

import ast
import importlib
import importlib.util
import inspect
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from lionagi._errors import ConfigurationError
from lionhub.agent.factory import create_agent
from lionhub.agent.spec import AgentSpec
from lionhub.providers.model_spec import _CLAUDE_PROVIDER_NAMES
from lionhub.serve.cli.orchestrate._orchestration import _confine_claude_worker

child_sandbox = importlib.import_module("lionhub.agent.child_sandbox")

CLAUDE = sorted(_CLAUDE_PROVIDER_NAMES)[0]
EXEMPT = "~/.npmrc"


@pytest.fixture(autouse=True)
def _exemption_for_one_profile(monkeypatch, tmp_path):
    """A throwaway HOME and a global setting that exempts one path for the profile ``builder``,
    whose file sits in the throwaway home's global agents directory."""
    home = tmp_path / "home"
    (home / ".lionagi" / "agents").mkdir(parents=True)
    (home / ".lionagi" / "agents" / "builder.md").write_text("---\nname: builder\n---\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LIONAGI_HOME", str(home / ".lionagi"))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr("lionagi._paths.LIONAGI_HOME", home / ".lionagi")
    # The store path is fixed when lionhub.state.db is first imported, under whichever HOME
    # that was; the reconnect socket directory the deny list names sits beside it.
    monkeypatch.setattr("lionhub.state.db.DEFAULT_DB_PATH", home / ".lionagi" / "state.db")
    monkeypatch.delenv("UV_CACHE_DIR", raising=False)
    monkeypatch.delenv("LIONAGI_LOGINS_DIR", raising=False)
    settings = {"child_sandbox": {"profiles": {"builder": {"allow_read": [EXEMPT]}}}}
    monkeypatch.setattr(child_sandbox, "_global_settings", lambda: settings)


def _model(provider, *, is_cli=True):
    config = SimpleNamespace(provider=provider, kwargs={})
    return SimpleNamespace(is_cli=is_cli, endpoint=SimpleNamespace(config=config))


def test_a_named_profile_gets_its_own_exemption():
    model = _model(CLAUDE)
    _confine_claude_worker(model, "builder")
    policy = model.endpoint.config.kwargs["child_sandbox"]
    assert policy["enabled"] is True
    assert EXEMPT not in policy["deny_read"]
    assert set(child_sandbox.DEFAULT_DENY_READ) - set(policy["deny_read"]) == {EXEMPT}


def test_a_bare_worker_and_another_profile_keep_the_full_list():
    for profile in (None, "reviewer"):
        model = _model(CLAUDE)
        _confine_claude_worker(model, profile)
        deny = model.endpoint.config.kwargs["child_sandbox"]["deny_read"]
        assert deny == [
            *child_sandbox.DEFAULT_DENY_READ,
            "~/.lionagi/.env",
            "~/.lionagi/logins",
            "~/.lionagi/studio",
        ]


def test_the_policy_is_a_plain_dict_that_survives_json():
    model = _model(CLAUDE)
    _confine_claude_worker(model, "builder")
    policy = model.endpoint.config.kwargs["child_sandbox"]
    assert isinstance(policy, dict)
    assert child_sandbox.policy_from_dict(json.loads(json.dumps(policy))) == (
        child_sandbox.resolve_child_sandbox("builder")
    )


def test_a_model_that_is_not_a_cli_is_left_alone():
    model = _model(CLAUDE, is_cli=False)
    _confine_claude_worker(model, "builder")
    assert model.endpoint.config.kwargs == {}


def test_a_cli_that_is_not_claude_is_left_alone():
    model = _model("codex")
    _confine_claude_worker(model, "builder")
    assert model.endpoint.config.kwargs == {}


def test_a_bad_setting_refuses_and_sets_no_policy(monkeypatch):
    monkeypatch.setattr(
        child_sandbox, "_global_settings", lambda: {"child_sandbox": {"surprise": 1}}
    )
    model = _model(CLAUDE)
    with pytest.raises(ConfigurationError, match="unknown keys"):
        _confine_claude_worker(model, "builder")
    assert "child_sandbox" not in model.endpoint.config.kwargs


# --------------------------------------------------------------------------- create_agent


def _two_profile_settings():
    """A global block that exempts one path for the profile ``builder`` and for the role name."""
    entry = {"allow_read": [EXEMPT]}
    return {"child_sandbox": {"profiles": {"builder": entry, "implementer": entry}}}


async def _policy_of_built_agent(monkeypatch, **kwargs):
    monkeypatch.setattr(child_sandbox, "_global_settings", _two_profile_settings)
    spec = AgentSpec.compose("implementer", model="claude_code/sonnet")
    branch = await create_agent(spec, load_settings=False, **kwargs)
    return branch.chat_model.endpoint.config.kwargs["child_sandbox"]


def test_sandbox_profile_is_a_keyword_only_parameter_that_defaults_to_none():
    param = inspect.signature(create_agent).parameters["sandbox_profile"]
    assert param.kind is inspect.Parameter.KEYWORD_ONLY
    assert param.default is None


@pytest.mark.asyncio
async def test_create_agent_exempts_by_the_agent_profile_name(monkeypatch):
    policy = await _policy_of_built_agent(monkeypatch, sandbox_profile="builder")
    assert EXEMPT not in policy["deny_read"]
    assert set(child_sandbox.DEFAULT_DENY_READ) - set(policy["deny_read"]) == {EXEMPT}


@pytest.mark.asyncio
async def test_create_agent_never_matches_the_role_name(monkeypatch):
    # The spec's role is "implementer" and the global block names it, but only the agent
    # profile name given as sandbox_profile selects an exemption.
    for kwargs in ({"sandbox_profile": None}, {}):
        policy = await _policy_of_built_agent(monkeypatch, **kwargs)
        assert policy["deny_read"] == [
            *child_sandbox.DEFAULT_DENY_READ,
            "~/.lionagi/.env",
            "~/.lionagi/logins",
            "~/.lionagi/studio",
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("serialized", [False, True], ids=["imodel", "serialized"])
async def test_create_agent_confines_a_caller_supplied_claude_model_under_the_profile_name(
    monkeypatch,
    serialized,
):
    from lionagi import iModel

    monkeypatch.setattr(child_sandbox, "_global_settings", _two_profile_settings)
    model = iModel(provider="claude_code", model="sonnet")
    assert "child_sandbox" not in model.endpoint.config.kwargs
    spec = AgentSpec.compose("implementer")
    branch = await create_agent(
        spec,
        load_settings=False,
        chat_model=model.to_dict() if serialized else model,
        sandbox_profile="builder",
    )
    if serialized:
        assert branch.chat_model is not branch.parse_model
    policy = branch.chat_model.endpoint.config.kwargs["child_sandbox"]
    assert set(child_sandbox.DEFAULT_DENY_READ) - set(policy["deny_read"]) == {EXEMPT}
    assert branch.parse_model.endpoint.config.kwargs["child_sandbox"] == policy


@pytest.mark.asyncio
async def test_create_agent_confines_the_effort_copy_without_changing_the_supplied_model():
    from lionagi import iModel

    model = iModel(provider="claude_code", model="sonnet", effort="low")
    original_kwargs = model.endpoint.config.kwargs.copy()
    branch = await create_agent(
        AgentSpec.compose("implementer", effort="high"),
        load_settings=False,
        chat_model=model,
        sandbox_profile="builder",
    )

    assert branch.chat_model is not model
    expected = child_sandbox.resolve_child_sandbox("builder").to_dict()
    for branch_model in (branch.chat_model, branch.parse_model):
        kwargs = branch_model.endpoint.config.kwargs
        assert kwargs["effort"] == "high"
        assert kwargs["child_sandbox"] == expected
    assert model.endpoint.config.kwargs == original_kwargs


@pytest.mark.asyncio
async def test_create_agent_leaves_a_caller_supplied_model_that_is_not_claude_code_alone(
    monkeypatch,
):
    from lionagi import iModel

    monkeypatch.setattr(child_sandbox, "_global_settings", _two_profile_settings)
    model = iModel(provider="openai", model="gpt-4.1-mini", api_key="test-key")
    branch = await create_agent(
        AgentSpec.compose("implementer"),
        load_settings=False,
        chat_model=model,
        sandbox_profile="builder",
    )
    assert "child_sandbox" not in branch.chat_model.endpoint.config.kwargs


@pytest.mark.asyncio
async def test_an_api_agent_can_be_built_without_loading_the_claude_cli(monkeypatch):
    from lionagi import iModel

    model = iModel(provider="openai", model="gpt-4.1-mini", api_key="test-key")
    monkeypatch.setitem(sys.modules, "lionhub.providers.anthropic.claude_code", None)
    branch = await create_agent(
        AgentSpec.compose("implementer"), load_settings=False, chat_model=model
    )
    assert branch.chat_model is model


@pytest.mark.asyncio
async def test_invalid_policy_refuses_before_installing_the_agent_prompt(monkeypatch):
    from lionagi import iModel

    def refuse(profile):
        assert profile == "builder"
        raise ConfigurationError("invalid test policy")

    def unexpected(self):
        pytest.fail("built a prompt before checking the policy")

    model = iModel(provider="claude_code", model="sonnet", effort="low")
    monkeypatch.setattr(child_sandbox, "resolve_child_sandbox", refuse)
    monkeypatch.setattr(AgentSpec, "build_system_message", unexpected)
    with pytest.raises(ConfigurationError, match="invalid test policy"):
        await create_agent(
            AgentSpec.compose("implementer", effort="high"),
            load_settings=False,
            chat_model=model,
            sandbox_profile="builder",
        )
    assert model.endpoint.config.kwargs["effort"] == "low"


# --------------------------------------------------------------------------- the call sites

# Each command path that builds an agent and the least number of create_agent calls it holds.
# Every one of them names the agent profile it was given, so the exemption key is never the
# role the profile casts.
_CALL_SITES = {
    "lionhub.serve.cli.agent": 1,
    "lionhub.serve.cli.orchestrate._orchestration": 2,
    "lionhub.serve.cli.orchestrate.fanout": 1,
}


def _create_agent_calls(module_name):
    origin = importlib.util.find_spec(module_name).origin
    tree = ast.parse(Path(origin).read_text(encoding="utf-8"))
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "create_agent"
    ]


@pytest.mark.parametrize("module_name", sorted(_CALL_SITES))
def test_every_create_agent_caller_passes_the_agent_profile_name(module_name):
    calls = _create_agent_calls(module_name)
    assert len(calls) >= _CALL_SITES[module_name]
    for call in calls:
        assert "sandbox_profile" in {keyword.arg for keyword in call.keywords}


# --------------------------------------------------------------------------- branches built directly


@pytest.mark.asyncio
async def test_a_flow_orchestrator_with_a_loaded_profile_gets_that_profiles_exemption(
    monkeypatch, tmp_path
):
    """A profile orchestrator is built as a plain Branch, not by create_agent."""
    from lionhub.orchestration.runs import RunDir
    from lionhub.serve.cli.orchestrate import _orchestration as orch

    work = tmp_path / "work"
    work.mkdir()
    # The profile is the global one the exemption was written for.
    agents = tmp_path / "home" / ".lionagi" / "agents"
    (agents / "builder.md").write_text(f"---\nmodel: {CLAUDE}/haiku\n---\nOrchestrate.\n")
    monkeypatch.chdir(work)
    monkeypatch.setattr("lionhub.orchestration.spawn._plugin_agent_profiles", lambda: {})

    def allocate(save_dir=None, run_id=None):
        run = RunDir(
            run_id="test-run",
            state_root=tmp_path / "state",
            artifact_root=tmp_path / "artifacts",
        )
        run.ensure_state_dirs()
        run.ensure_artifact_root()
        return run

    monkeypatch.setattr(orch, "allocate_run", allocate)
    env = await orch.setup_orchestration(
        pattern_name="Flow",
        model_spec=None,
        agent_name="builder",
        save_dir=None,
        cwd=str(work),
        yolo=False,
        verbose=False,
        effort=None,
        theme=None,
        mcp_config=None,
        no_mcp_config=True,
    )
    policy = env.orc_branch.chat_model.endpoint.config.kwargs["child_sandbox"]
    assert set(child_sandbox.DEFAULT_DENY_READ) - set(policy["deny_read"]) == {EXEMPT}


@pytest.mark.asyncio
async def test_a_plain_li_agent_profile_leg_is_confined_under_its_profile_name(
    monkeypatch, tmp_path
):
    """A ``-a <profile>`` leg with no role key is built as a plain Branch, not by create_agent."""
    from unittest.mock import AsyncMock

    import lionhub.serve.cli.agent as agent_mod
    from lionagi import Branch
    from lionagi.service.manager import iModelManager
    from lionhub.orchestration.spawn import _parse_profile
    from lionhub.serve.cli.orchestrate import _orchestration as orch

    profile = _parse_profile("builder", "---\n---\nBuild.\n")
    monkeypatch.setattr(agent_mod, "load_agent_profile", lambda name: profile)
    monkeypatch.setattr(iModelManager, "shutdown", AsyncMock())
    monkeypatch.setattr(agent_mod, "build_chat_model", lambda *a, **kw: "codex/model")
    monkeypatch.setattr(agent_mod, "resolve_persisted_effort", lambda *a, **kw: None)
    monkeypatch.setattr(
        agent_mod,
        "allocate_run",
        lambda: SimpleNamespace(
            run_id="r",
            artifact_root=tmp_path / "artifacts",
            stream_dir=tmp_path / "stream",
            branches_dir=tmp_path / "branches",
        ),
    )
    monkeypatch.setattr(agent_mod, "setup_agent_persist", AsyncMock(return_value=None))
    monkeypatch.setattr(agent_mod, "teardown_agent_persist", AsyncMock(return_value="completed"))
    monkeypatch.setattr(agent_mod, "save_last_branch_pointer", lambda *a, **kw: None)
    monkeypatch.setattr(
        agent_mod,
        "_provenance",
        SimpleNamespace(
            resolve_model_spec=lambda p, m: f"{p}/{m}",
            agent_definition_hash=lambda n: "abc",
        ),
    )
    monkeypatch.setattr(agent_mod, "resolve_artifact_contract", lambda **_: None)
    confined = []
    monkeypatch.setattr(
        orch, "_confine_claude_worker", lambda model, name: confined.append((model, name))
    )

    async def fake_operate(self, instruction=None, **kw):
        return "ok"

    monkeypatch.setattr(Branch, "operate", fake_operate)

    await agent_mod._run_agent("codex/model", "do the thing", agent_name="builder")

    assert [name for _, name in confined] == ["builder"]


# --------------------------------------------------------------------------- the launch profile


# Captured once, so a test that reads two launches never wraps the first spy in a second.
_REAL_EFFECTIVE_POLICY = child_sandbox.effective_policy


class _Resolved(Exception):
    """Raised by the spy in ``_launch_policy`` once the launch's policy is known."""


def _launch_policy(monkeypatch, endpoint, **call):
    """The policy the endpoint's next launch runs under, read where the launch resolves it."""
    seen = []

    def spy(stored, *, launch_profile):
        seen.append(_REAL_EFFECTIVE_POLICY(stored, launch_profile=launch_profile))
        raise _Resolved

    monkeypatch.setattr(child_sandbox, "effective_policy", spy)
    payload, _ = endpoint.create_payload({"messages": [{"role": "user", "content": "hi"}]}, **call)
    with pytest.raises(_Resolved):
        payload["request"]._child_sandbox_settings()
    return seen[0]


async def _builder_branch():
    return await create_agent(
        AgentSpec.compose("implementer", model="claude_code/sonnet"),
        load_settings=False,
        sandbox_profile="builder",
    )


async def _rebuilt_builder_branch():
    from lionagi import Branch

    rebuilt = Branch.from_dict((await _builder_branch()).to_dict())
    stored = rebuilt.chat_model.endpoint.config.kwargs["child_sandbox"]
    # The saved policy still names the profile it was resolved for.
    assert child_sandbox.policy_from_dict(stored).profile == "builder"
    return rebuilt


@pytest.mark.asyncio
async def test_the_launch_create_agent_binds_gets_the_profiles_exemption(monkeypatch):
    branch = await _builder_branch()
    assert EXEMPT not in _launch_policy(monkeypatch, branch.chat_model.endpoint).deny_read


@pytest.mark.asyncio
async def test_a_branch_rebuilt_from_saved_data_launches_without_the_exemption(monkeypatch):
    # Run without naming a profile: the name stored in the policy chooses nothing.
    rebuilt = await _rebuilt_builder_branch()
    assert EXEMPT in _launch_policy(monkeypatch, rebuilt.chat_model.endpoint).deny_read


@pytest.mark.asyncio
async def test_a_launch_profile_in_the_configuration_or_the_call_is_not_taken(monkeypatch):
    rebuilt = await _rebuilt_builder_branch()
    endpoint = rebuilt.chat_model.endpoint
    endpoint.config.kwargs["sandbox_launch_profile"] = "builder"
    assert EXEMPT in _launch_policy(monkeypatch, endpoint).deny_read
    assert (
        EXEMPT in _launch_policy(monkeypatch, endpoint, sandbox_launch_profile="builder").deny_read
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("resumed_as", ["builder", None], ids=["same-profile", "no-profile"])
async def test_a_resume_binds_the_profile_it_names(monkeypatch, resumed_as):
    rebuilt = await _rebuilt_builder_branch()
    child_sandbox.bind_resumed_profile([rebuilt.chat_model], resumed_as)
    denied = _launch_policy(monkeypatch, rebuilt.chat_model.endpoint).deny_read
    assert (EXEMPT in denied) is (resumed_as is None)


@pytest.mark.asyncio
async def test_a_copied_model_keeps_the_launch_profile_and_never_serializes_it(monkeypatch):
    branch = await _builder_branch()
    copied = branch.chat_model.copy()
    assert EXEMPT not in _launch_policy(monkeypatch, copied.endpoint).deny_read
    assert "sandbox_launch_profile" not in json.dumps(branch.chat_model.to_dict(), default=str)


def test_an_orchestration_worker_binds_its_profile(monkeypatch):
    from lionagi import iModel

    worker = iModel(provider="claude_code", model="sonnet")
    _confine_claude_worker(worker, "builder")
    assert EXEMPT not in _launch_policy(monkeypatch, worker.endpoint).deny_read
