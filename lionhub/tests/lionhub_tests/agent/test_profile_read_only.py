# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""An agent profile's ``read_only`` keeps its child from writing its working directory.

Only the Antigravity CLI holds the key, in the macOS sandbox policy lionagi runs it under,
whose writable roots then leave the working directory and the include directories out; every
other route refuses the run, naming what is missing (ADR-0041 Amendment 15). HOME is a
throwaway directory in every test.
"""

from __future__ import annotations

import importlib
import re
import tempfile

import pytest

from lionagi._errors import ConfigurationError

from .test_profile_deny_read import (
    _DENY,
    KEYS,
    OFF,
    SETTINGS,
    _model,
    _role,
    _stage_profile,
    _wire_run,
    _worker_profile,
)

child_sandbox = importlib.import_module("lionhub.agent.child_sandbox")
seatbelt = importlib.import_module("lionhub.tools._seatbelt")
spawn = importlib.import_module("lionhub.orchestration.spawn")
factory = importlib.import_module("lionhub.agent.factory")
gemini_code = importlib.import_module("lionhub.providers.google.gemini_code")

AGY = "/opt/agy"
#: The sentence every route's refusal of the key ends with.
REMEDY = (
    "Run the profile on gemini-cli on a host with /usr/bin/sandbox-exec, or remove read_only "
    "from it."
)
_RO = "read_only: true\n"


@pytest.fixture(autouse=True)
def home(monkeypatch, tmp_path):
    home = tmp_path.resolve() / "home"
    agents = home / ".lionagi" / "agents"
    agents.mkdir(parents=True)
    (agents / "ro.md").write_text(f"---\nname: ro\n{_RO}---\n")
    (agents / "plain.md").write_text("---\nname: plain\n---\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LIONAGI_HOME", str(home / ".lionagi"))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr("lionagi._paths.LIONAGI_HOME", home / ".lionagi")
    monkeypatch.setattr("lionhub.state.db.DEFAULT_DB_PATH", home / ".lionagi" / "state.db")
    monkeypatch.delenv("UV_CACHE_DIR", raising=False)
    monkeypatch.delenv("LIONAGI_LOGINS_DIR", raising=False)
    monkeypatch.setattr(child_sandbox, "_global_settings", lambda: SETTINGS)
    return home


@pytest.fixture
def roots(monkeypatch, tmp_path, home):
    """A workspace and the policy's temporary directory beside it, and the CLI's state
    directory under HOME, all resolved; the host has the macOS sandbox."""
    base = tmp_path.resolve()
    for name in ("work", "tmp"):
        (base / name).mkdir()
    monkeypatch.setattr(seatbelt, "seatbelt_available", lambda: True)
    monkeypatch.setattr(tempfile, "tempdir", str(base / "tmp"))
    state = home / ".gemini" / "antigravity-cli"
    return base / "work", base / "tmp", state


def _writable(argv: list[str]) -> set[str]:
    params = dict(argv[i + 1].split("=", 1) for i, arg in enumerate(argv) if arg == "-D")
    return {value for name, value in params.items() if name.startswith("WRITABLE_ROOT_")}


# --------------------------------------------------------------------------- the profile key


def test_the_profile_carries_the_key_and_reports_it():
    ro = spawn.load_agent_profile("ro")
    assert ro.read_only is True
    assert "read_only" not in ro.extra
    assert spawn.profile_config(ro)["read_only"] is True
    plain = spawn.load_agent_profile("plain")
    assert plain.read_only is False
    assert "read_only" not in spawn.profile_config(plain)


def test_false_leaves_the_key_off(home):
    (home / ".lionagi" / "agents" / "off.md").write_text("---\nread_only: false\n---\n")
    profile = spawn.load_agent_profile("off")
    assert profile.read_only is False
    assert "read_only" not in spawn.profile_config(profile)


@pytest.mark.parametrize("value", ['"no"', "0", ""])
def test_a_value_other_than_true_or_false_warns_and_keeps_the_key_set(monkeypatch, home, value):
    said: list[str] = []
    monkeypatch.setattr("lionhub.orchestration.console.warn", said.append)
    (home / ".lionagi" / "agents" / "odd.md").write_text(f"---\nread_only: {value}\n---\n")
    assert spawn.load_agent_profile("odd").read_only is True
    assert len(said) == 1
    assert said[0].startswith("agent profile 'odd': read_only ")
    assert said[0].endswith("is not true or false; keeping it set")


def test_a_frontmatter_that_does_not_read_refuses_when_it_names_read_only(home):
    text = "---\nname: [broken\nread_only: true\n---\nReview.\n"
    (home / ".lionagi" / "agents" / "broken.md").write_text(text)
    with pytest.raises(ConfigurationError, match="read_only could not be read") as refused:
        spawn.load_agent_profile("broken")
    assert "would write its working directory" in str(refused.value)


def test_read_only_in_a_hidden_leading_block_refuses(home):
    # A first line that is not a bare --- hides the block; a line in it setting the key refuses.
    text = "--- # agent\nread_only: true\n---\nReview.\n"
    (home / ".lionagi" / "agents" / "hidden.md").write_text(text)
    with pytest.raises(ConfigurationError, match="read_only could not be read"):
        spawn.load_agent_profile("hidden")


def test_read_only_after_the_leading_frontmatter_refuses(home):
    text = "---\nname: late\n---\nReview.\n\n---\nread_only: true\n---\n"
    (home / ".lionagi" / "agents" / "late.md").write_text(text)
    with pytest.raises(ConfigurationError, match="sets read_only outside the leading"):
        spawn.load_agent_profile("late")


def test_the_files_searched_report_read_only(home):
    agents = home / ".lionagi" / "agents"
    names = spawn._profile_files_naming_deny_read
    assert names("ro") == (f"{agents / 'ro.md'} names read_only",)
    assert names("plain") == ()


# --------------------------------------------------------------------------- routes


def test_only_the_antigravity_cli_under_the_sandbox_holds_the_key(monkeypatch):
    refusal = child_sandbox.profile_read_only_refusal
    monkeypatch.setattr(seatbelt, "seatbelt_available", lambda: True)
    assert refusal("gemini_code", is_cli=True) is None
    assert refusal("claude_code", is_cli=True) == (
        "the claude_code provider keeps its working directory writable; read_only is held only "
        "by the Antigravity CLI's macOS sandbox policy"
    )
    assert refusal("codex", is_cli=True).startswith("the codex provider keeps")
    assert refusal("", is_cli=True).startswith("the unknown provider keeps")
    assert refusal("anthropic", is_cli=False).startswith("an API model keeps")
    assert refusal("gemini_code", is_cli=False).startswith("an API model keeps")
    monkeypatch.setattr(seatbelt, "seatbelt_available", lambda: False)
    assert refusal("gemini_code", is_cli=True) == (
        "the Antigravity CLI is kept from writing its working directory only by the macOS "
        "sandbox (/usr/bin/sandbox-exec), and this host has none"
    )


def test_the_route_check_words_the_refusal_one_way(monkeypatch):
    refuse = child_sandbox.refuse_unheld_read_only
    monkeypatch.setattr(seatbelt, "seatbelt_available", lambda: True)
    refuse("p", "gemini_code", is_cli=True)
    with pytest.raises(ConfigurationError) as refused:
        refuse("p", "claude_code", is_cli=True)
    assert str(refused.value) == (
        "agent profile 'p' declares read_only, which this run cannot hold: the claude_code "
        "provider keeps its working directory writable; read_only is held only by the "
        f"Antigravity CLI's macOS sandbox policy. {REMEDY}"
    )
    with pytest.raises(ConfigurationError) as unnamed:
        refuse(None, "anthropic", is_cli=False)
    assert str(unnamed.value).startswith("the agent profile declares read_only")


def test_the_route_check_refuses_with_the_sandbox_off_first(monkeypatch):
    monkeypatch.setattr(seatbelt, "seatbelt_available", lambda: True)
    monkeypatch.setattr(child_sandbox, "_global_settings", lambda: OFF)
    # Even the route that holds the key is refused: nothing would apply the policy.
    for provider in ("gemini_code", "claude_code"):
        with pytest.raises(ConfigurationError, match="declares read_only, which only the child"):
            child_sandbox.refuse_unheld_read_only("p", provider, is_cli=True)


def test_the_antigravity_cli_takes_the_key(monkeypatch):
    monkeypatch.setattr(seatbelt, "seatbelt_available", lambda: True)
    model = _model("gemini_code")
    factory._hold_profile_read_only([model], "ro")
    assert model.endpoint.config.kwargs == {"profile_read_only": True}


@pytest.mark.parametrize("provider", ["claude_code", "codex", "pi"])
def test_a_cli_model_that_keeps_its_directory_writable_refuses_the_build(monkeypatch, provider):
    monkeypatch.setattr(seatbelt, "seatbelt_available", lambda: True)
    model = _model(provider)
    with pytest.raises(ConfigurationError, match="'ro' declares read_only") as refused:
        factory._hold_profile_read_only([model], "ro")
    assert str(refused.value).endswith(REMEDY)
    assert model.endpoint.config.kwargs == {}


def test_an_api_model_refuses_the_build():
    model = _model("anthropic", is_cli=False)
    with pytest.raises(ConfigurationError, match="an API model keeps"):
        factory._hold_profile_read_only([model], "ro")
    assert model.endpoint.config.kwargs == {}


def test_the_flag_handed_in_decides_and_a_profile_without_the_key_builds_anywhere():
    model = _model("claude_code")
    factory._hold_profile_read_only([model, _model("pi")], "plain")
    factory._hold_profile_read_only([model], "ro", enabled=False)
    assert model.endpoint.config.kwargs == {}
    with pytest.raises(ConfigurationError, match="'plain' declares read_only"):
        factory._hold_profile_read_only([model], "plain", enabled=True)


@pytest.mark.asyncio
async def test_create_agent_refuses_a_cli_model_for_a_profile_with_the_key():
    from lionhub.agent.factory import create_agent
    from lionhub.agent.spec import AgentSpec

    # Control: the same build for a profile without the key.
    await create_agent(
        AgentSpec.compose("implementer", model="claude_code/sonnet"),
        load_settings=False,
        sandbox_profile="plain",
    )
    with pytest.raises(ConfigurationError, match="'ro' declares read_only"):
        await create_agent(
            AgentSpec.compose("implementer", model="claude_code/sonnet"),
            load_settings=False,
            sandbox_profile="ro",
        )


# --------------------------------------------------------------------------- the sandbox policy


def test_the_working_directory_and_include_directories_are_not_writable(roots):
    work, tmp, state = roots
    (work / "docs").mkdir()
    request = gemini_code.GeminiCodeRequest(
        prompt="hi", repo=work, yolo=True, include_directories=["docs"]
    )
    # Control: without the key the working directory is a writable root.
    assert str(work) in _writable(gemini_code._confined_agy_command(AGY, request))
    request.profile_read_only = True
    argv = gemini_code._confined_agy_command(AGY, request)
    assert _writable(argv) == {str(tmp), str(state.resolve())}
    assert argv[argv.index(AGY) :] == [AGY, *request._cmd_args(native_sandbox=False)]


def test_the_key_is_not_sent_to_the_cli():
    request = gemini_code.GeminiCodeRequest(prompt="hi", profile_read_only=True)
    assert "profile_read_only" not in request.model_dump()
    assert request.profile_read_only is True
    assert gemini_code.GeminiCodeRequest(prompt="hi").profile_read_only is False


def test_the_roots_resolve_an_include_directory_against_the_repo_and_the_workspace(roots):
    work, tmp, state = roots
    sub = work / "sub"
    record = gemini_code._agy_read_only_roots(sub, ["docs", "docs"], work)
    assert record == {
        "read_only": [str(sub), str(work / "docs"), str(sub / "docs")],
        "writable": [str(tmp), str(state.resolve())],
    }
    assert state.is_dir()


def test_a_workspace_inside_the_temporary_directory_is_refused(roots):
    _work, tmp, _state = roots
    inside = tmp / "work"
    inside.mkdir()
    with pytest.raises(ConfigurationError) as refused:
        gemini_code._agy_read_only_roots(inside, [], inside)
    assert str(refused.value) == (
        f"read_only: {str(inside)!r}, which read_only keeps from being written, lies inside the "
        f"writable directory {str(tmp)!r}, where a command could move a directory above it and "
        "write the moved tree; start the agent from a directory outside it"
    )


def test_a_temporary_directory_inside_the_workspace_is_refused(monkeypatch, roots):
    work, _tmp, _state = roots
    (work / "tmp").mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(work / "tmp"))
    with pytest.raises(ConfigurationError) as refused:
        gemini_code._agy_read_only_roots(work, [], work)
    assert str(refused.value).startswith(
        f"read_only: the writable directory {str(work / 'tmp')!r} lies inside {str(work)!r}, "
        "which read_only keeps from being written"
    )


def test_a_state_directory_inside_an_include_directory_is_refused(roots, home):
    work, _tmp, _state = roots
    with pytest.raises(ConfigurationError, match="the writable directory .* lies inside"):
        gemini_code._agy_read_only_roots(work, [str(home)], work)


def test_a_policy_that_differs_from_the_recorded_roots_is_refused(monkeypatch, roots):
    work, tmp, _state = roots
    monkeypatch.setattr(
        gemini_code,
        "_agy_read_only_roots",
        lambda *args: {"read_only": [str(work)], "writable": [str(tmp)]},
    )
    request = gemini_code.GeminiCodeRequest(
        prompt="hi", repo=work, yolo=True, profile_read_only=True
    )
    with pytest.raises(ConfigurationError, match="the sandbox policy would let the run write"):
        gemini_code._confined_agy_command(AGY, request)


@pytest.mark.parametrize("settings", [SETTINGS, OFF])
def test_the_key_is_refused_where_there_is_no_sandbox(monkeypatch, tmp_path, settings):
    monkeypatch.setattr(seatbelt, "seatbelt_available", lambda: False)
    monkeypatch.setattr(child_sandbox, "_global_settings", lambda: settings)
    request = gemini_code.GeminiCodeRequest(
        prompt="hi", repo=tmp_path, workload="light", profile_read_only=True
    )
    with pytest.raises(ConfigurationError) as refused:
        gemini_code._confined_agy_command(AGY, request)
    assert str(refused.value).startswith("the agent profile declares read_only")
    assert str(refused.value).endswith("remove read_only from the profile")


class _Endpoint:
    """Builds the request the way the Antigravity endpoint does, keeping what it was asked."""

    def __init__(self) -> None:
        self.asked: list[dict] = []

    def create_payload(self, request: dict):
        self.asked.append(dict(request))
        built = gemini_code.GeminiCodeRequest(**request, include_directories=["docs"])
        return {"request": built}, {}


def test_the_record_holds_the_roots_of_the_request_the_endpoint_sends(monkeypatch, roots):
    work, tmp, state = roots
    (work / "docs").mkdir()
    endpoint = _Endpoint()
    record = gemini_code._agy_read_only_record(endpoint, work)
    assert endpoint.asked == [{"prompt": "read_only check", "repo": work}]
    assert record == {
        "read_only": [str(work), str(work / "docs")],
        "writable": [str(tmp), str(state.resolve())],
    }
    monkeypatch.chdir(work)
    assert gemini_code._agy_read_only_record(endpoint, None) == record
    assert endpoint.asked[-1] == {"prompt": "read_only check"}


@pytest.mark.asyncio
@pytest.mark.parametrize(("profile", "held"), [({"read_only": True}, True), ({}, False)])
async def test_the_model_list_probe_runs_under_the_runs_own_policy(monkeypatch, profile, held):
    seen: list[bool] = []

    def confined(binary, **kwargs):
        seen.append(kwargs["read_only"])
        raise ConfigurationError("stop here")

    monkeypatch.setattr(gemini_code, "AGY_CLI", AGY)
    monkeypatch.setattr(gemini_code, "_confined_agy_argv", confined)
    with pytest.raises(ConfigurationError, match="stop here"):
        await gemini_code._probe_agy_model("gemini-2.5-pro", profile)
    assert seen == [held]


@pytest.mark.asyncio
async def test_the_model_list_check_starts_agy_as_the_run_it_checks_does(
    monkeypatch, tmp_path, roots
):
    """`li agent` lists the account's models before the run, and both start agy under the same
    sandbox, with the same environment, from the same directory."""
    import lionhub.serve.cli.agent as agent_mod
    from lionagi import Branch

    work, _tmp, _state = roots
    monkeypatch.chdir(work)
    _wire_run(monkeypatch, tmp_path, _role(_RO + _DENY, model="gemini-cli/gemini-2.5-pro"))
    monkeypatch.setattr(gemini_code, "AGY_CLI", AGY)
    started: list[dict] = []

    class Started(Exception):
        pass

    def start(command, **kwargs):
        started.append({"command": command, **kwargs})
        raise Started

    monkeypatch.setattr(gemini_code, "ndjson_from_cli", start)

    async def fake_operate(self, instruction=None, **kw):
        payload, _ = self.chat_model.endpoint.create_payload({"prompt": "review"})
        with pytest.raises(Started):
            async for _ in gemini_code._ndjson_from_cli(payload["request"]):
                pass
        return "ok"

    monkeypatch.setattr(Branch, "operate", fake_operate)
    await agent_mod._run_agent(None, "review", agent_name="role")
    check, run = started
    for kept in ("cwd", "engine", "workload", "env", "auth_env"):
        assert check[kept] == run[kept], kept
    assert check["cwd"] == work

    def sandbox(command: list[str]) -> list[str]:
        # Each launch gets a new, empty uv cache directory of its own, so its name differs.
        return [
            re.sub(r"lionagi-leg-uv-[^/\s]+", "lionagi-leg-uv-*", part)
            for part in command[: command.index(AGY)]
        ]

    assert sandbox(check["command"]) == sandbox(run["command"])
    assert KEYS in " ".join(check["command"])
    assert check["command"][check["command"].index(AGY) :] == [
        AGY,
        "--output-format=json",
        "models",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("held", [True, False])
async def test_li_agent_hands_the_key_to_the_model_availability_check(monkeypatch, held):
    from types import SimpleNamespace

    import lionhub.providers.model_availability as availability
    import lionhub.serve.cli.agent as agent_mod

    asked: list[dict] = []

    async def check(provider, model, *, profile, **kwargs):
        asked.append(profile)

    monkeypatch.setattr(availability, "check_model_availability", check)
    await agent_mod._refuse_unavailable_model(
        "gemini_code",
        "gemini-2.5-pro",
        leg_account=None,
        requested_account=None,
        profile=SimpleNamespace(read_only=held, deny_read=()),
        workload="light",
        yolo=False,
        bypass=False,
    )
    assert asked[0]["read_only"] is held


# --------------------------------------------------------------------------- before the run


@pytest.mark.asyncio
async def test_li_agent_runs_the_antigravity_cli_with_the_key_and_records_its_roots(
    monkeypatch, tmp_path, roots
):
    import lionhub.serve.cli.agent as agent_mod
    from lionagi import Branch

    work, tmp, state = roots
    monkeypatch.chdir(work)
    run = _wire_run(monkeypatch, tmp_path, _role(_RO, model="gemini-cli/gemini-2.5-pro"))
    allocate = agent_mod.allocate_run
    manifests: list[dict] = []

    def allocate_and_keep():
        layout = allocate()
        layout.write_manifest = lambda data: manifests.append(dict(data))
        return layout

    monkeypatch.setattr(agent_mod, "allocate_run", allocate_and_keep)
    seen: dict = {}

    async def fake_operate(self, instruction=None, **kw):
        seen["kwargs"] = dict(self.chat_model.endpoint.config.kwargs)
        return "ok"

    monkeypatch.setattr(Branch, "operate", fake_operate)
    await agent_mod._run_agent(None, "review", agent_name="role")
    assert run["allocated"] == 1
    assert seen["kwargs"]["profile_read_only"] is True
    recorded = [m["read_only"] for m in manifests if "read_only" in m]
    assert recorded and recorded[0] == {
        "read_only": [str(work)],
        "writable": [str(tmp), str(state.resolve())],
    }


@pytest.mark.asyncio
async def test_li_agent_leaves_an_api_parse_model_alone(monkeypatch, tmp_path, roots):
    import lionhub.serve.cli.agent as agent_mod
    from lionagi import Branch, iModel

    work, _tmp, _state = roots
    monkeypatch.chdir(work)
    run = _wire_run(monkeypatch, tmp_path, _role(_RO, model="gemini-cli/gemini-2.5-pro"))
    parse = iModel(provider="openai", model="gpt-4.1-mini", api_key="dummy")

    class ApiParse(Branch):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.parse_model = parse

    monkeypatch.setattr(agent_mod, "Branch", ApiParse)
    seen: dict = {}

    async def fake_operate(self, instruction=None, **kw):
        seen["parse"] = self.parse_model
        return "ok"

    monkeypatch.setattr(Branch, "operate", fake_operate)
    # An API parse model runs no tools, so it neither refuses the run nor takes the key.
    await agent_mod._run_agent(None, "review", agent_name="role")
    assert run["allocated"] == 1
    assert seen["parse"] is parse
    assert "profile_read_only" not in parse.endpoint.config.kwargs


@pytest.mark.asyncio
async def test_li_agent_refuses_the_key_on_a_cli_model_before_the_run(monkeypatch, tmp_path):
    import lionhub.serve.cli.agent as agent_mod

    state = _wire_run(monkeypatch, tmp_path, _role(_RO))
    with pytest.raises(ConfigurationError, match="'role' declares read_only") as refused:
        await agent_mod._run_agent(None, "review", agent_name="role")
    assert "the claude_code provider keeps" in str(refused.value)
    assert str(refused.value).endswith(REMEDY)
    assert state["allocated"] == 0


@pytest.mark.asyncio
async def test_li_agent_runs_the_same_role_without_the_key(monkeypatch, tmp_path):
    import lionhub.serve.cli.agent as agent_mod
    from lionagi import Branch

    state = _wire_run(monkeypatch, tmp_path, _role("read_only: false\n"))
    seen: dict = {}

    async def fake_operate(self, instruction=None, **kw):
        seen["kwargs"] = dict(self.chat_model.endpoint.config.kwargs)
        return "ok"

    monkeypatch.setattr(Branch, "operate", fake_operate)
    await agent_mod._run_agent(None, "review", agent_name="role")
    assert state["allocated"] == 1
    assert "profile_read_only" not in seen["kwargs"]


@pytest.mark.asyncio
async def test_li_agent_refuses_the_key_while_the_sandbox_is_off_before_the_run(
    monkeypatch, tmp_path
):
    import lionhub.serve.cli.agent as agent_mod

    state = _wire_run(monkeypatch, tmp_path, _role(_RO, model="gemini-cli/gemini-2.5-pro"))
    monkeypatch.setattr(seatbelt, "seatbelt_available", lambda: True)
    monkeypatch.setattr(child_sandbox, "_global_settings", lambda: OFF)
    with pytest.raises(ConfigurationError, match="declares read_only, which only the child"):
        await agent_mod._run_agent(None, "review", agent_name="role")
    assert state["allocated"] == 0


@pytest.mark.asyncio
async def test_an_orchestrator_with_the_key_is_refused_before_its_run(monkeypatch, tmp_path):
    import lionhub.serve.cli.orchestrate._orchestration as orch_mod

    monkeypatch.setattr(seatbelt, "seatbelt_available", lambda: True)
    profile = spawn._parse_profile("orc", _role(_RO, model="gemini-cli/gemini-2.5-pro"))
    allocated: list = []
    monkeypatch.setattr(orch_mod, "load_agent_profile", lambda name, *a, **kw: profile)
    monkeypatch.setattr(orch_mod, "allocate_run", lambda *a, **kw: allocated.append(1))
    with pytest.raises(ConfigurationError) as refused:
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
    assert str(refused.value) == (
        "agent profile 'orc' declares read_only, which this run cannot hold: a flow runs its "
        "orchestrator and workers without it. Run the profile with `li agent`, or remove "
        "read_only from it."
    )
    assert allocated == []


def test_a_worker_whose_role_declares_the_key_is_refused_when_built(tmp_path):
    from ..serve.cli.orchestrate.test_worker_artifact_directive import _build_worker

    worker = {"agent_id": "reader", "role": "reader", "bare": False, "is_cli": False}
    # Control: the same worker builds when its role does not set the key.
    _env, _imodel, built = _build_worker(
        tmp_path, profile=_worker_profile(()), provider="anthropic", **worker
    )
    assert "imodel_kwargs" in built
    profile = _worker_profile(())
    profile.read_only = True
    with pytest.raises(ConfigurationError, match="'reader' declares read_only") as refused:
        _build_worker(tmp_path, profile=profile, provider="anthropic", **worker)
    assert "a flow's worker writes its artifacts in its working directory" in str(refused.value)


# --------------------------------------------------------------------------- engine stages


@pytest.mark.asyncio
async def test_an_engine_stage_whose_role_declares_the_key_is_refused_when_built(home):
    from lionhub.orchestration.engines.engine import Engine

    _stage_profile(home, "critic", _RO)
    run = Engine().new_run()
    with pytest.raises(ConfigurationError, match="'critic' declares read_only") as refused:
        await run.make_agent("critic", name="c1")
    assert "engine stage takes only the model and effort" in str(refused.value)
    assert run.agents_made == 0
    # Control: the same role with the key off is built.
    _stage_profile(home, "critic", "read_only: false\n")
    branch = await Engine().new_run().make_agent("critic", name="c2")
    assert branch.name == "c2"


@pytest.mark.asyncio
async def test_an_engine_stage_whose_role_fails_to_load_and_names_the_key_is_refused(home):
    from lionhub.orchestration.engines.engine import Engine

    _stage_profile(home, "critic", _RO + "mcp: everything\n")
    with pytest.raises(Exception) as failed:
        spawn.load_agent_profile("critic")
    assert "read_only" not in str(failed.value)
    run = Engine().new_run()
    with pytest.raises(ConfigurationError, match="'critic' did not load") as refused:
        await run.make_agent("critic", name="c1")
    assert "critic.md names read_only" in str(refused.value)
    assert run.agents_made == 0


@pytest.mark.asyncio
async def test_an_engine_stage_hands_on_the_loaders_own_refusal_of_the_key(home):
    from lionhub.orchestration.engines.engine import Engine

    text = "---\nname: [broken\nread_only: true\n---\n"
    (home / ".lionagi" / "agents" / "critic.md").write_text(text)
    run = Engine().new_run()
    with pytest.raises(ConfigurationError) as refused:
        await run.make_agent("critic", name="c1")
    assert str(refused.value).startswith("agent profile 'critic': read_only could not be read")
    assert run.agents_made == 0


def test_the_sandbox_off_refusal_names_the_key():
    message = str(child_sandbox._sandbox_off_refusal("p", "read_only"))
    assert "declares read_only" in message and "remove read_only" in message
