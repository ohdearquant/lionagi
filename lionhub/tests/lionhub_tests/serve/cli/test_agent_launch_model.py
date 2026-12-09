# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""A new run's model is built in one place and the profile's reads are held in one place,
and create_agent applies its model settings in one place. A model built again from the
launch's own record and passed through those places carries the request the first turn ran
with, and a branch given create_agent's model and passed through its place carries the
request create_agent produced."""

from __future__ import annotations

import copy

import pytest

from lionhub.providers._cli_subprocess import reveal_redacted

from .test_agent_subscription_account import _capture, _role, _use_role


@pytest.fixture
def codex_home(tmp_path):
    home = tmp_path / "codex-one"
    home.mkdir()
    (home / "config.toml").write_text("")
    return home.resolve()


def _request_of(model) -> tuple[dict, dict | None, object]:
    """The request settings, the child environment and the secret-lookup skip set."""
    state = model.endpoint._runtime_state
    return (
        copy.deepcopy(dict(model.endpoint.config.kwargs)),
        reveal_redacted(state.get("env")),
        state.get("secret_fill_skip"),
    )


def _record_launch(monkeypatch):
    """Record what the launch builds its model from and what it holds the reads with."""
    import lionhub.serve.cli.agent as agent_mod

    calls: dict[str, list] = {"build": [], "hold": []}
    build = agent_mod._build_launch_model
    hold = agent_mod._hold_profile_reads

    async def recording_build(request, leg_account):
        calls["build"].append((request, leg_account))
        return await build(request, leg_account)

    def recording_hold(branch, profile, agent_name, **kw):
        calls["hold"].append((profile, agent_name, kw))
        return hold(branch, profile, agent_name, **kw)

    monkeypatch.setattr(agent_mod, "_build_launch_model", recording_build)
    monkeypatch.setattr(agent_mod, "_hold_profile_reads", recording_hold)
    return calls, build, hold


@pytest.mark.asyncio
@pytest.mark.parametrize("keys", [{}, {"deny_read": "[~/.ssh]"}], ids=["plain", "deny_read"])
async def test_a_model_built_again_from_the_launch_record_takes_the_first_turns_request(
    monkeypatch, tmp_path, codex_home, keys
):
    import lionhub.agent.child_sandbox as child_sandbox
    from lionagi import Branch
    from lionhub.serve.cli.agent import _run_agent
    from lionhub.serve.cli.orchestrate._orchestration import _confine_claude_worker

    # deny_read is held only while the child sandbox is on.
    monkeypatch.setattr(child_sandbox, "_global_settings", lambda: {"child_sandbox": {}})
    _use_role(monkeypatch, _role(codex_home=str(codex_home), **keys))
    _capture(monkeypatch, tmp_path)
    turns = []

    async def fake_operate(self, instruction=None, **kw):
        turns.append(_request_of(self.chat_model))
        return "ok"

    monkeypatch.setattr(Branch, "operate", fake_operate)
    calls, build, hold = _record_launch(monkeypatch)

    await _run_agent("codex/gpt-5.5", "do it", agent_name="role", yolo=True)

    [(request, leg_account)] = calls["build"]
    [(profile, agent_name, hold_kw)] = calls["hold"]
    again = await build(request, leg_account)
    _confine_claude_worker(again.chat_model, agent_name)
    branch = Branch(chat_model=again.chat_model)
    hold(branch, profile, agent_name, **hold_kw)

    assert len(turns) == 1
    kwargs, env, skip = turns[0]
    assert env["CODEX_HOME"] == str(codex_home)
    assert ("profile_deny_read" in kwargs) == bool(keys)
    assert _request_of(branch.chat_model) == (kwargs, env, skip)


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["codex", "claude_code"])
async def test_create_agent_applies_its_model_settings_in_one_place(tmp_path, provider):
    from lionagi import Branch, iModel
    from lionhub.agent.factory import (
        _forward_mcp_to_cli_request,
        _prepare_agent_models,
        create_agent,
    )
    from lionhub.serve.cli.agent import _make_coding_preset

    def model():
        return iModel(provider=provider, endpoint="query_cli", model="sonnet", api_key="dummy")

    spec = _make_coding_preset(
        cwd=str(tmp_path), effort="high", system_prompt=None, role="implementer"
    )
    spec._set_origins(effort="explicit", supplied_model=True)
    created = await create_agent(
        spec, chat_model=model(), load_settings=False, resolved_mcp_servers={}
    )

    supplied = model()
    branch = Branch(chat_model=supplied)
    _prepare_agent_models(
        branch, spec, chat_model=supplied, supplied_model=True, sandbox_profile=None
    )
    _forward_mcp_to_cli_request(branch, spec, resolved_servers={})

    expected = _request_of(created.chat_model)
    assert _request_of(branch.chat_model) == expected
    assert expected[0] != _request_of(model())[0]
    assert ("child_sandbox" in expected[0]) == (provider == "claude_code")
