# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""``no_access``: a gemini-cli run whose agent has no file, command, URL or MCP tool."""

from __future__ import annotations

import importlib
import json

import pytest
from pydantic import ValidationError

from lionagi import Branch, iModel
from lionagi._errors import ConfigurationError

from .test_profile_deny_read import SETTINGS, _role, _stage_profile, _wire_run, _worker_profile

child_sandbox = importlib.import_module("lionhub.agent.child_sandbox")
factory = importlib.import_module("lionhub.agent.factory")
spawn = importlib.import_module("lionhub.orchestration.spawn")
gemini_code = importlib.import_module("lionhub.providers.google.gemini_code")

_NO = "no_access: true\n"
_GEMINI = "gemini-cli/gemini-2.5-pro"


@pytest.fixture(autouse=True)
def agents(monkeypatch, tmp_path):
    """The profiles directory of a throwaway HOME."""
    home = tmp_path.resolve() / "home"
    agents = home / ".lionagi" / "agents"
    agents.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("LIONAGI_HOME", str(home / ".lionagi"))
    monkeypatch.setattr("lionagi._paths.LIONAGI_HOME", home / ".lionagi")
    monkeypatch.setattr(child_sandbox, "_global_settings", lambda: SETTINGS)
    return agents


def _gemini(**kwargs) -> iModel:
    return iModel(provider="gemini_code", model="gemini-2.5-pro", **kwargs)


# ------------------------------------------------------------------------------ the command


def test_the_command_denies_every_tool_a_rule_can_name():
    args = gemini_code.GeminiCodeRequest(prompt="judge", no_access=True).as_cmd_args()
    assert args.count("--settings") == 1
    assert "--dangerously-skip-permissions" not in args
    assert json.loads(args[args.index("--settings") + 1]) == {
        "toolPermission": "strict",
        "permissions": {
            "deny": [
                "read_file(*)",
                "write_file(*)",
                "command(*)",
                "read_url(*)",
                "execute_url(*)",
                "mcp(*)",
            ]
        },
    }


def test_the_command_carries_no_settings_without_it():
    assert "--settings" not in gemini_code.GeminiCodeRequest(prompt="judge").as_cmd_args()


def test_a_request_refuses_it_together_with_yolo():
    with pytest.raises(ValidationError, match="no_access cannot be combined with yolo"):
        gemini_code.GeminiCodeRequest(prompt="judge", no_access=True, yolo=True)


# ------------------------------------------------------------------------------ the profile


@pytest.mark.parametrize(
    ("line", "held"), [(_NO, True), ("no_access: false\n", False), ("", False)]
)
def test_the_profile_carries_the_key_and_reports_it(agents, line, held):
    (agents / "role.md").write_text(f"---\nname: role\n{line}---\n")
    profile = spawn.load_agent_profile("role")
    assert profile.no_access is held
    assert "no_access" not in profile.extra
    assert spawn.profile_config(profile).get("no_access", False) is held
    assert child_sandbox._declared_no_access("role") is held


def test_a_run_with_no_profile_declares_nothing():
    assert child_sandbox._declared_no_access(None) is False
    assert child_sandbox._declared_no_access("nobody") is False


@pytest.mark.parametrize("value", ['"no"', "0", ""])
def test_a_value_other_than_true_or_false_warns_and_keeps_the_key_set(monkeypatch, agents, value):
    said: list[str] = []
    monkeypatch.setattr("lionhub.orchestration.console.warn", said.append)
    (agents / "odd.md").write_text(f"---\nno_access: {value}\n---\n")
    assert spawn.load_agent_profile("odd").no_access is True
    assert len(said) == 1
    assert said[0].startswith("agent profile 'odd': no_access ")
    assert said[0].endswith("is not true or false; keeping it set")


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("---\nname: [broken\nno_access: true\n---\nJudge.\n", "no_access could not be read"),
        ("--- # agent\nno_access: true\n---\nJudge.\n", "no_access could not be read"),
        (
            "---\nname: x\n---\nJudge.\n\n---\nno_access: true\n---\n",
            "sets no_access outside the leading",
        ),
    ],
)
def test_a_profile_that_names_the_key_and_does_not_read_is_refused(agents, text, message):
    (agents / "odd.md").write_text(text)
    with pytest.raises(ConfigurationError, match=message):
        spawn.load_agent_profile("odd")


# ------------------------------------------------------------------------------- the models


def test_a_gemini_cli_model_is_handed_it():
    model = _gemini()
    child_sandbox.hold_no_access([model], "this run")
    assert model.endpoint.config.kwargs["no_access"] is True
    payload, _ = model.endpoint.create_payload({"prompt": "judge"})
    assert "--settings" in payload["request"].as_cmd_args()


@pytest.mark.parametrize(
    "model",
    [
        lambda: iModel(provider="claude_code", model="sonnet"),
        lambda: iModel(provider="codex", model="gpt-5.4"),
        lambda: iModel(provider="openai", model="gpt-4.1-mini", api_key="dummy"),
    ],
)
def test_any_other_model_refuses_it(model):
    built = model()
    with pytest.raises(ConfigurationError, match="which only the Antigravity CLI"):
        child_sandbox.hold_no_access([built], "this run")
    assert "no_access" not in built.endpoint.config.kwargs


def test_a_model_that_approves_every_tool_refuses_it():
    model = _gemini(yolo=True)
    with pytest.raises(ConfigurationError, match="approves every tool"):
        child_sandbox.hold_no_access([model], "this run")


@pytest.mark.asyncio
async def test_create_agent_holds_it_for_the_profile_or_refuses(agents):
    from lionhub.agent.spec import AgentSpec

    (agents / "role.md").write_text(f"---\nname: role\n{_NO}---\n")
    spec = AgentSpec.compose("implementer")
    held = await factory.create_agent(
        spec, chat_model=_gemini(), load_settings=False, sandbox_profile="role"
    )
    assert held.chat_model.endpoint.config.kwargs["no_access"] is True
    with pytest.raises(ConfigurationError, match="which only the Antigravity CLI"):
        await factory.create_agent(
            spec,
            chat_model=iModel(provider="claude_code", model="sonnet"),
            load_settings=False,
            sandbox_profile="role",
        )


# ------------------------------------------------------------- routes that cannot hold the key


@pytest.mark.asyncio
async def test_an_orchestrator_with_the_key_is_refused_before_its_run(monkeypatch, tmp_path):
    import lionhub.serve.cli.orchestrate._orchestration as orch_mod

    profile = spawn._parse_profile("orc", _role(_NO, model=_GEMINI))
    allocated: list = []
    monkeypatch.setattr(orch_mod, "load_agent_profile", lambda name, *a, **kw: profile)
    monkeypatch.setattr(orch_mod, "allocate_run", lambda *a, **kw: allocated.append(1))
    with pytest.raises(ConfigurationError, match="'orc' sets no_access, which this run cannot"):
        await orch_mod.setup_orchestration(
            pattern_name="Fanout",
            model_spec=None,
            agent_name="orc",
            save_dir=tmp_path / "runs",
            cwd=str(tmp_path),
            yolo=False,
            verbose=False,
            effort=None,
            theme=None,
            no_mcp_config=True,
        )
    assert allocated == []


def test_a_worker_whose_role_sets_the_key_is_refused_when_built(tmp_path):
    from ..serve.cli.orchestrate.test_worker_artifact_directive import _build_worker

    worker = {"agent_id": "judge", "role": "judge", "bare": False, "is_cli": False}
    # Control: the same worker builds when its role does not set the key.
    _env, _imodel, built = _build_worker(
        tmp_path, profile=_worker_profile(()), provider="anthropic", **worker
    )
    assert "imodel_kwargs" in built
    profile = _worker_profile(())
    profile.no_access = True
    with pytest.raises(ConfigurationError, match="sets no_access, which this run cannot hold"):
        _build_worker(tmp_path, profile=profile, provider="anthropic", **worker)


@pytest.mark.asyncio
async def test_an_engine_stage_whose_role_sets_the_key_is_refused_when_built(agents):
    from lionhub.orchestration.engines.engine import Engine

    home = agents.parent.parent
    _stage_profile(home, "critic", _NO)
    run = Engine().new_run()
    with pytest.raises(ConfigurationError, match="'critic' sets no_access"):
        await run.make_agent("critic", name="c1")
    assert run.agents_made == 0
    # Control: the same role with the key off is built.
    _stage_profile(home, "critic", "no_access: false\n")
    branch = await Engine().new_run().make_agent("critic", name="c2")
    assert branch.name == "c2"


# --------------------------------------------------------------------------------- li agent


def _watch(monkeypatch, tmp_path, role: str) -> tuple[dict, dict, list[dict]]:
    import lionhub.serve.cli.agent as agent_mod

    state = _wire_run(monkeypatch, tmp_path, role)
    allocate = agent_mod.allocate_run
    manifests: list[dict] = []
    seen: dict = {}

    def allocate_and_keep():
        layout = allocate()
        layout.write_manifest = lambda data: manifests.append(dict(data))
        return layout

    async def fake_operate(self, instruction=None, **kw):
        seen["kwargs"] = dict(self.chat_model.endpoint.config.kwargs)
        return "ok"

    monkeypatch.setattr(agent_mod, "allocate_run", allocate_and_keep)
    monkeypatch.setattr(Branch, "operate", fake_operate)
    return state, seen, manifests


@pytest.mark.asyncio
@pytest.mark.parametrize(("line", "flag"), [(_NO, False), ("", True), (_NO, True)])
async def test_li_agent_holds_and_records_it(monkeypatch, tmp_path, line, flag):
    import lionhub.serve.cli.agent as agent_mod

    state, seen, manifests = _watch(monkeypatch, tmp_path, _role(line, model=_GEMINI))
    await agent_mod._run_agent(None, "judge", agent_name="role", no_access=flag)
    assert state["allocated"] == 1
    assert seen["kwargs"]["no_access"] is True
    assert [m["no_access"] for m in manifests if "no_access" in m][:1] == [True]


@pytest.mark.asyncio
async def test_li_agent_leaves_it_out_when_nothing_asks(monkeypatch, tmp_path):
    import lionhub.serve.cli.agent as agent_mod

    state, seen, manifests = _watch(monkeypatch, tmp_path, _role("", model=_GEMINI))
    await agent_mod._run_agent(None, "judge", agent_name="role")
    assert state["allocated"] == 1
    assert "no_access" not in seen["kwargs"]
    assert not [m for m in manifests if "no_access" in m]


@pytest.mark.asyncio
@pytest.mark.parametrize("switch", ["yolo", "bypass"])
@pytest.mark.parametrize("in_profile", [True, False])
async def test_li_agent_refuses_it_with_yolo_or_bypass_before_the_run(
    monkeypatch, tmp_path, switch, in_profile
):
    import lionhub.serve.cli.agent as agent_mod

    role = _role(_NO + (f"{switch}: true\n" if in_profile else ""), model=_GEMINI)
    state, seen, _ = _watch(monkeypatch, tmp_path, role)
    asked = {} if in_profile else {switch: True}
    with pytest.raises(ConfigurationError, match="no_access"):
        await agent_mod._run_agent(None, "judge", agent_name="role", **asked)
    assert state["allocated"] == 0
    assert seen == {}


@pytest.mark.asyncio
async def test_li_agent_refuses_it_on_another_model_before_the_run(monkeypatch, tmp_path):
    import lionhub.serve.cli.agent as agent_mod

    state, seen, _ = _watch(monkeypatch, tmp_path, _role(_NO))
    with pytest.raises(ConfigurationError, match="which only the Antigravity CLI"):
        await agent_mod._run_agent(None, "judge", agent_name="role")
    assert state["allocated"] == 0
    assert seen == {}


def test_the_flag_reaches_the_parser():
    import argparse

    from lionhub.serve.cli.agent import add_agent_subparser

    parser = argparse.ArgumentParser()
    add_agent_subparser(parser.add_subparsers(dest="command"))
    line = ["agent", _GEMINI, "judge"]
    assert parser.parse_args(line).no_access is False
    assert parser.parse_args([*line, "--no-access"]).no_access is True
