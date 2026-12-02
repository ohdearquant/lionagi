# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""A codex leg's account integrations follow the role it runs under: on a new
`li agent` run, on a resume (never the grant a stored branch may carry), and
for the orchestrator and each worker of an orchestration."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from lionhub.orchestration.spawn import (
    _parse_profile,
    build_chat_model,
    resolve_account_integrations,
)
from lionhub.providers.openai.codex import CodexCodeRequest

from .orchestrate.test_worker_artifact_directive import _build_worker
from .test_agent_resume_model_override import _wire_agent_stubs

_GRANTING_ROLE = (
    "---\nmodel: codex/gpt-5.5\ncontain_account_integrations: true\n"
    "account_connectors: [gmail]\n---\n\nWork.\n"
)
_CONTAINED_ROLE = "---\nmodel: codex/gpt-5.5\ncontain_account_integrations: true\n---\n\nWork.\n"
_PLAIN_ROLE = "---\nmodel: codex/gpt-5.5\n---\n\nWork.\n"
_DISABLED_ROLE = "---\nmodel: codex/gpt-5.5\ncontain_account_integrations: false\n---\n\nWork.\n"
_CONNECTOR_ROLE = "---\nmodel: codex/gpt-5.5\naccount_connectors: [gmail]\n---\n\nWork.\n"


def _codex_argv(kwargs: dict) -> list[str]:
    request = CodexCodeRequest(
        prompt="Work.",
        contain_account_integrations=kwargs.get("contain_account_integrations", False),
        account_connectors=kwargs.get("account_connectors"),
    )
    return request.as_cmd_args()


def _disabled_features(argv: list[str]) -> set[str]:
    """The feature names the argv turns off, one per ``--disable`` flag."""
    return {argv[i + 1] for i, arg in enumerate(argv[:-1]) if arg == "--disable"}


_ACCOUNT_FEATURES = {"apps", "plugins"}


def test_a_non_codex_profile_without_a_setting_does_not_change_cli_kwargs():
    profile = _parse_profile("role", "---\nmodel: claude_code/haiku\n---\nWork.")
    connectors, contained = resolve_account_integrations(profile)
    model = build_chat_model(
        "claude_code",
        "haiku",
        False,
        False,
        None,
        account_connectors=connectors,
        contain_account_integrations=contained,
    )

    assert model == "claude_code/haiku"


def _use_role(monkeypatch, text: str) -> None:
    import lionhub.serve.cli.agent as agent_mod

    profile = _parse_profile("role", text)
    monkeypatch.setattr(agent_mod, "load_agent_profile", lambda name: profile)


def _capture_chat_kwargs(monkeypatch) -> list[dict]:
    from lionagi import Branch

    captured: list[dict] = []

    async def fake_operate(self, instruction=None, **kw):
        captured.append(dict(self.chat_model.endpoint.config.kwargs))
        return "ok"

    monkeypatch.setattr(Branch, "operate", fake_operate)
    return captured


def _stored_codex_branch(tmp_path: Path) -> tuple[str, Path]:
    """A persisted codex branch whose stored config still carries a grant, as a
    row written by an older version or another writer could."""
    from lionagi import Branch, iModel

    branch = Branch(chat_model=iModel(provider="codex", model="gpt-5.5"))
    data = branch.to_dict()
    kwargs = data["chat_model"]["endpoint"]["config"]["kwargs"]
    kwargs["account_connectors"] = ["github"]
    kwargs["contain_account_integrations"] = True
    kwargs["containment_profile"] = "stored"
    path = tmp_path / f"{branch.id}.json"
    path.write_text(json.dumps(data))
    return str(branch.id), path


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("role", "expected"),
    [
        (_GRANTING_ROLE, {"account_connectors": ["gmail"], "contain_account_integrations": True}),
        (_CONTAINED_ROLE, {"contain_account_integrations": True}),
        (_PLAIN_ROLE, {"contain_account_integrations": True}),
        (_DISABLED_ROLE, {}),
        (_CONNECTOR_ROLE, {"account_connectors": ["gmail"]}),
    ],
)
async def test_a_new_run_takes_the_roles_settings(monkeypatch, tmp_path, role, expected):
    from lionhub.serve.cli.agent import _run_agent

    _wire_agent_stubs(monkeypatch, tmp_path)
    _use_role(monkeypatch, role)
    captured = _capture_chat_kwargs(monkeypatch)

    await _run_agent("codex/gpt-5.5", "do the thing", agent_name="role")

    kwargs = captured[-1]
    for name in ("account_connectors", "contain_account_integrations"):
        assert kwargs.get(name) == expected.get(name)
    # A contained launch names the role it read its containment from, for its refusals.
    expected_profile = "role" if expected.get("contain_account_integrations") else None
    assert kwargs.get("containment_profile") == expected_profile
    argv = _codex_argv(kwargs)
    if expected.get("contain_account_integrations") and not expected.get("account_connectors"):
        assert _ACCOUNT_FEATURES <= _disabled_features(argv)
    else:
        assert not _ACCOUNT_FEATURES & _disabled_features(argv)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("role", "expected_connectors", "expected_containment"),
    [(_GRANTING_ROLE, ["gmail"], True), (_PLAIN_ROLE, None, True), (_DISABLED_ROLE, None, False)],
)
async def test_a_resume_runs_with_the_roles_grant_not_the_stored_one(
    monkeypatch, tmp_path, role, expected_connectors, expected_containment
):
    import lionhub.serve.cli.agent as agent_mod
    from lionhub.serve.cli.agent import _run_agent

    branch_id, path = _stored_codex_branch(tmp_path)
    monkeypatch.setattr(agent_mod, "find_branch", lambda bid: ("run-x", path))
    _wire_agent_stubs(monkeypatch, tmp_path)
    _use_role(monkeypatch, role)
    captured = _capture_chat_kwargs(monkeypatch)

    await _run_agent(None, "continue", resume=branch_id, agent_name="role")

    assert captured[-1].get("account_connectors") == expected_connectors
    assert captured[-1].get("contain_account_integrations", False) is expected_containment
    # The stored profile name goes with the stored grant; the role names its own.
    assert captured[-1].get("containment_profile") == ("role" if expected_containment else None)


@pytest.mark.asyncio
async def test_a_resumed_api_branch_takes_no_account_integration_settings(monkeypatch, tmp_path):
    """A model override spelled with the codex alias does not make an API branch a codex
    agent; the resumed branch's endpoint decides, so the role's grant does not reach its
    request."""
    import lionhub.serve.cli.agent as agent_mod
    from lionagi import Branch, iModel
    from lionhub.serve.cli.agent import _run_agent

    branch = Branch(chat_model=iModel(provider="openai", model="gpt-4.1-mini", api_key="dummy"))
    path = tmp_path / f"{branch.id}.json"
    path.write_text(json.dumps(branch.to_dict()))
    monkeypatch.setattr(agent_mod, "find_branch", lambda bid: ("run-x", path))
    _wire_agent_stubs(monkeypatch, tmp_path)
    _use_role(monkeypatch, _GRANTING_ROLE)
    captured = _capture_chat_kwargs(monkeypatch)

    await _run_agent(
        "openai-codex/gpt-4.1-mini", "continue", resume=str(branch.id), agent_name="role"
    )

    assert not ({"contain_account_integrations", "account_connectors"} & set(captured[-1]))


@pytest.mark.asyncio
async def test_a_codex_launch_without_a_profile_is_contained(monkeypatch, tmp_path):
    from lionhub.serve.cli.agent import _run_agent

    _wire_agent_stubs(monkeypatch, tmp_path)
    captured = _capture_chat_kwargs(monkeypatch)

    await _run_agent("codex/gpt-5.5", "do the thing")

    argv = _codex_argv(captured[-1])
    assert _ACCOUNT_FEATURES <= _disabled_features(argv)
    assert "containment_profile" not in captured[-1]


class _Reached(Exception):
    pass


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("role_text", "expected_connectors", "expected_containment"),
    [(_GRANTING_ROLE, ("gmail",), True), (_PLAIN_ROLE, (), True)],
)
async def test_the_orchestrator_takes_its_roles_settings(
    monkeypatch, role_text, expected_connectors, expected_containment
):
    import lionhub.serve.cli.orchestrate._orchestration as orch_mod
    from lionhub.serve.cli.orchestrate._orchestration import setup_orchestration

    seen: dict = {}

    def _capture(*a, **kw):
        seen.update(kw)
        raise _Reached

    monkeypatch.setattr(
        orch_mod, "load_agent_profile", lambda name, *a, **kw: _parse_profile(name, role_text)
    )
    monkeypatch.setattr(orch_mod, "build_imodel_from_spec", _capture)

    with pytest.raises(_Reached):
        await setup_orchestration(
            pattern_name="Fanout",
            model_spec=None,
            agent_name="orchestrator",
            save_dir=None,
            cwd=None,
            yolo=False,
            verbose=False,
            effort=None,
            theme=None,
        )

    assert seen["account_connectors"] == expected_connectors
    assert seen["contain_account_integrations"] is expected_containment
    assert seen["containment_profile"] == "orchestrator"
    argv = _codex_argv(seen)
    if expected_connectors:
        assert not _ACCOUNT_FEATURES & _disabled_features(argv)
    else:
        assert _ACCOUNT_FEATURES <= _disabled_features(argv)


_WORKER_PROFILE = SimpleNamespace(
    raw_body=True,
    system_prompt="You are a specialist.",
    effort=None,
    yolo=False,
    fast_mode=False,
    khive_injection=None,
)

_NAMED_WORKER_PROFILE = SimpleNamespace(**vars(_WORKER_PROFILE), name="specialist")

_CONNECTOR_WORKER_PROFILE = SimpleNamespace(
    raw_body=True,
    system_prompt="You are a specialist.",
    effort=None,
    yolo=False,
    fast_mode=False,
    khive_injection=None,
    account_connectors=("gmail",),
)


@pytest.mark.parametrize(
    ("bare", "profile", "connectors", "contained", "containing_profile"),
    [
        (False, _WORKER_PROFILE, (), True, None),
        (True, _WORKER_PROFILE, (), True, None),
        (False, _NAMED_WORKER_PROFILE, (), True, "specialist"),
        (True, _NAMED_WORKER_PROFILE, (), True, None),
        (False, _CONNECTOR_WORKER_PROFILE, ("gmail",), False, None),
    ],
)
def test_a_worker_takes_its_roles_settings_and_a_bare_worker_none(
    tmp_path, bare, profile, connectors, contained, containing_profile
):
    _env, _imodel, built = _build_worker(
        tmp_path,
        agent_id="specialist",
        role="specialist",
        bare=bare,
        profile=profile,
        provider="codex",
    )
    kwargs = built["imodel_kwargs"]
    assert kwargs["account_connectors"] == connectors
    assert kwargs["contain_account_integrations"] is contained
    assert kwargs["containment_profile"] == containing_profile
    argv = _codex_argv(kwargs)
    if connectors:
        assert not _ACCOUNT_FEATURES & _disabled_features(argv)
    else:
        assert _ACCOUNT_FEATURES <= _disabled_features(argv)
