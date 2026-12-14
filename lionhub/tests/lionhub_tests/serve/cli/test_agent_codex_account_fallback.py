# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""A profile's ``account_fallback`` on a Codex run: a new run whose account refuses its first
turn for quota has its model built again on the next account's home and sends the prompt
there. Each turn runs through the real Codex request; only the CLI's event stream is a
stand-in, so what a test reads is what the CLI would have been handed."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import lionhub.agent.subscription_accounts as accounts
from lionagi._provider_errors import ProviderQuotaError
from lionhub.providers._cli_subprocess import reveal_redacted

from .test_agent_subscription_account import _role

PROMPT = "do the task"
SYSTEM = "You are a role."
QUOTA = "Codex said: You've hit your usage limit"

#: Each account's home names its own model for the config profile `work` (`work.config.toml`),
#: and its own default effort (`config.toml`).
_HOMES = {"one": ("gpt-5.5", "low"), "two": ("gpt-5.4", "medium")}


@pytest.fixture
def homes(tmp_path, monkeypatch):
    logins = tmp_path / "logins"
    logins.mkdir()
    monkeypatch.setenv(accounts.LOGINS_DIR_ENV, str(logins))
    found: dict[str, Path] = {}
    rows = []
    for name, (model, effort) in _HOMES.items():
        home = tmp_path / f"codex-{name}"
        home.mkdir()
        (home / "config.toml").write_text(f'model_reasoning_effort = "{effort}"\n')
        (home / "work.config.toml").write_text(f'model = "{model}"\n')
        found[name] = home.resolve()
        rows.append(f'[codex.{name}]\nhome = "{found[name]}"\n')
    (logins / accounts.ACCOUNTS_FILE).write_text("".join(rows))
    return found


@pytest.fixture
def agents_dir(tmp_path, monkeypatch):
    """The global profile directory under a stand-in home, and a checkout with none."""
    home = tmp_path / "home"
    agents = home / ".lionagi" / "agents"
    agents.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LIONAGI_HOME", str(home / ".lionagi"))
    checkout = tmp_path / "checkout"
    (checkout / ".git").mkdir(parents=True)
    (checkout / ".lionagi" / "agents").mkdir(parents=True)
    monkeypatch.chdir(checkout)
    return agents


@pytest.fixture
def mcp_config(tmp_path):
    """A server whose `env` reaches codex only through a generated profile in the home."""
    path = tmp_path / "mcp.json"
    servers = {"tools": {"command": "tool-server", "env": {"TOOL_SETTING": "on"}}}
    path.write_text(json.dumps({"mcpServers": servers}))
    return str(path)


def _write_role(agents_dir: Path, **keys: str) -> Path:
    keys = {
        "model": "codex/work",
        "account": "one",
        "account_fallback": "[two]",
        "yolo": "true",
        **keys,
    }
    path = agents_dir / "role.md"
    path.write_text(_role(**keys))
    return path


def _stub_run(monkeypatch, tmp_path: Path, *, refused=("one",), unlisted=()):
    """Run the agent for real down to the Codex request; the CLI's event stream is a stand-in.

    The stream refuses for quota in the home of each account in ``seen["refused"]`` and
    answers in any other. An account in *unlisted* does not list the model. Records each
    request as the CLI would get it, with whether its generated MCP profile file was there,
    and every run record written.
    """
    import lionhub.orchestration.spawn as spawn
    import lionhub.providers.model_availability as availability
    import lionhub.serve.cli.agent as agent_mod
    from lionagi.service.manager import iModelManager

    from . import _agent_run_stubs as run_stubs

    run_stubs.patch_model_defaults(monkeypatch, agent_mod, iModelManager)
    # The effort a run records is read off its model, as in a real run.
    monkeypatch.setattr(agent_mod, "resolve_persisted_effort", spawn.resolve_persisted_effort)

    async def fake_setup(*a, **kw):
        return None

    async def fake_teardown(ctx, *, status="completed", **kw):
        return status

    monkeypatch.setattr(agent_mod, "setup_agent_persist", fake_setup)
    monkeypatch.setattr(agent_mod, "teardown_agent_persist", fake_teardown)
    run_stubs.patch_run_metadata(monkeypatch, agent_mod)
    run_stubs.patch_run_allocation(monkeypatch, agent_mod, tmp_path)
    seen: dict = {"requests": [], "manifest": [], "refused": set(refused)}

    def allocate():
        # Each run gets its own state directory, as allocate_run gives a real one.
        state_root = tmp_path / f"state-{len(list(tmp_path.glob('state-*')))}"
        state_root.mkdir()
        return SimpleNamespace(
            run_id="r",
            artifact_root=tmp_path / "artifacts",
            stream_dir=tmp_path / "stream",
            branches_dir=tmp_path / "branches",
            state_root=state_root,
            write_manifest=lambda manifest: seen["manifest"].append(json.dumps(manifest)),
        )

    monkeypatch.setattr(agent_mod, "allocate_run", allocate)

    def account_of(env) -> str:
        return Path(reveal_redacted(env)["CODEX_HOME"]).name.removeprefix("codex-")

    async def check(provider, model, *, env=None, **kw):
        if account_of(env) in unlisted:
            return SimpleNamespace(
                model=model, availability="unavailable", reason="the account does not list it"
            )
        return SimpleNamespace(model=model, availability="available", reason="listed")

    monkeypatch.setattr(availability, "check_model_availability", check)

    async def events(request):
        home = Path(reveal_redacted(request.env)["CODEX_HOME"])
        profile_file = home / f"{request.profile}.config.toml" if request.profile else None
        seen["requests"].append(
            {
                "account": account_of(request.env),
                "model": request.model,
                "effort": request.reasoning_effort,
                "profile": request.profile,
                "profile_text": profile_file.read_text() if profile_file else None,
                "deny_read": list(request.profile_deny_read),
                "prompt": request.prompt,
                "request": request,
            }
        )
        if seen["requests"][-1]["account"] in seen["refused"]:
            raise ProviderQuotaError(QUOTA)
        number = len(seen["requests"])
        yield {"type": "thread.started", "thread_id": f"thread-{number}"}
        yield {
            "type": "item.completed",
            "item": {"type": "agent_message", "text": f"answer-{number}"},
        }
        yield {"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}}

    monkeypatch.setattr("lionhub.providers.openai.codex.stream_codex_cli_events", events)
    return seen


def _warnings(caplog) -> list[str]:
    from lionhub.state.log_channels import WARN_LOGGER_NAME

    return [r.getMessage() for r in caplog.records if r.name == WARN_LOGGER_NAME]


def _reason() -> str:
    from lionhub.orchestration.runs import resolve_run_reason

    return resolve_run_reason(status="failed", exception=ProviderQuotaError(QUOTA))[0]


def _quota_refusal_in(exc: BaseException | None) -> bool:
    """The stream wraps the CLI's refusal; the run ends with it as the cause."""
    while exc is not None:
        if isinstance(exc, ProviderQuotaError):
            return True
        exc = exc.__cause__
    return False


def _generated(home: Path) -> list[str]:
    return sorted(path.name for path in home.glob("lionagi-mcp-*.config.toml"))


# ---- the move ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_quota_refusal_moves_a_codex_run_to_the_next_accounts_home(
    monkeypatch, tmp_path, homes, agents_dir, caplog
):
    from lionhub.serve.cli.agent import _run_agent

    _write_role(agents_dir)
    seen = _stub_run(monkeypatch, tmp_path)

    with caplog.at_level("WARNING"):
        await _run_agent(None, PROMPT, agent_name="role", no_mcp_config=True)

    sent = seen["requests"]
    # The model comes from each account's own profile file. Neither the request nor the record
    # names an effort: Codex reads it from the config.toml of the home it runs in.
    assert [(r["account"], r["model"], r["effort"]) for r in sent] == [
        ("one", "gpt-5.5", None),
        ("two", "gpt-5.4", None),
    ]
    # A fresh thread: the branch's messages are rendered into the prompt, the prompt once.
    assert SYSTEM in sent[1]["prompt"] and sent[1]["prompt"].count(PROMPT) == 1
    manifest = json.loads(seen["manifest"][-1])
    assert manifest["account_attempts"] == [
        {
            "account": "one",
            "account_provider": "codex",
            "codex_home": str(homes["one"]),
            "model": "gpt-5.5",
            "effort": None,
            "reason": _reason(),
            "error_class": "ProviderQuotaError",
        },
        {
            "account": "two",
            "account_provider": "codex",
            "codex_home": str(homes["two"]),
            "model": "gpt-5.4",
            "effort": None,
        },
    ]
    assert (manifest["account"], manifest["codex_home"]) == ("two", str(homes["two"]))
    assert manifest["account_history"] == ["one", "two"]
    assert manifest["model_availability"]["model"] == "gpt-5.4"
    warnings = _warnings(caplog)
    assert "account one refused (quota); retrying on two (attempt 2 of 2)" in warnings
    assert "accounts tried, in order: one, two" in warnings


@pytest.mark.asyncio
async def test_the_generated_mcp_profile_is_written_in_the_next_home_and_leaves_the_first(
    monkeypatch, tmp_path, homes, agents_dir, mcp_config
):
    """The refused account's profile goes at the move, and only the one this run wrote: the
    profile of another run on that account stays, whether that run is in another process or
    in this one."""
    from lionhub.agent import factory
    from lionhub.serve.cli.agent import _run_agent

    other_process = homes["one"] / ("lionagi-mcp-" + "0" * 32 + ".config.toml")
    other_process.write_text("# another process's servers\n")
    this_process: dict = {}
    factory._write_codex_mcp_secret_profile(
        this_process, {"tools": {"env": {"OTHER": "on"}}}, {"CODEX_HOME": str(homes["one"])}
    )
    other_runs = sorted([other_process.name, f"{this_process['profile']}.config.toml"])
    _write_role(agents_dir)
    seen = _stub_run(monkeypatch, tmp_path)

    await _run_agent(None, PROMPT, agent_name="role", mcp_config=mcp_config)

    first, second = seen["requests"]
    assert "TOOL_SETTING" in first["profile_text"] and "TOOL_SETTING" in second["profile_text"]
    assert first["profile"] != second["profile"]
    assert _generated(homes["one"]) == other_runs
    assert f"{second['profile']}.config.toml" in _generated(homes["two"])


@pytest.mark.asyncio
async def test_a_next_account_that_does_not_list_the_model_ends_the_run_with_both_reasons(
    monkeypatch, tmp_path, homes, agents_dir, mcp_config, caplog
):
    """The run ends with the first account's quota refusal, and its record and warning say
    why it did not move, so it does not read as a plain quota end."""
    from lionhub.serve.cli.agent import _run_agent

    _write_role(agents_dir)
    seen = _stub_run(monkeypatch, tmp_path, unlisted=("two",))

    with caplog.at_level("WARNING"), pytest.raises(Exception) as ended:
        await _run_agent(None, PROMPT, agent_name="role", mcp_config=mcp_config)

    assert _quota_refusal_in(ended.value)
    assert [r["account"] for r in seen["requests"]] == ["one"]
    (attempt,) = json.loads(seen["manifest"][-1])["account_attempts"]
    assert (attempt["error_class"], attempt["not_moved_to"]["account"]) == (
        "ProviderQuotaError",
        "two",
    )
    unlisted = "model 'gpt-5.4' is not available on account 'two'"
    assert unlisted in attempt["not_moved_to"]["reason"]
    prefix = "account one refused the first turn (quota); not moving to two: "
    assert any(w.startswith(prefix) and unlisted in w for w in _warnings(caplog))
    # What the refused build wrote into the next account's home went with it.
    assert _generated(homes["two"]) == []


@pytest.mark.asyncio
async def test_a_read_hold_in_force_on_the_refused_account_holds_on_the_next(
    monkeypatch, tmp_path, homes, agents_dir
):
    from lionhub.agent import child_sandbox
    from lionhub.serve.cli.agent import _run_agent

    monkeypatch.setattr(child_sandbox, "_global_settings", lambda: {"child_sandbox": {}})
    _write_role(agents_dir, deny_read="[~/.ssh]")
    seen = _stub_run(monkeypatch, tmp_path)

    await _run_agent(None, PROMPT, agent_name="role", no_mcp_config=True)

    first, second = seen["requests"]
    assert first["deny_read"], "the hold was not in force on the refused account"
    assert second["deny_read"] == first["deny_read"]


@pytest.mark.asyncio
async def test_cli_prepares_effort_once_per_account_and_keeps_read_holds(
    monkeypatch, tmp_path, homes, agents_dir
):
    from unittest.mock import AsyncMock, Mock

    from lionhub.agent import child_sandbox, factory
    from lionhub.serve.cli import agent

    monkeypatch.setattr(child_sandbox, "_global_settings", lambda: {"child_sandbox": {}})
    _write_role(agents_dir, role="implementer", deny_read="[~/.ssh]", effort="high")
    seen = _stub_run(monkeypatch, tmp_path)
    build = AsyncMock(wraps=agent._build_launch_model)
    initial = AsyncMock(wraps=factory.create_agent)
    replacement = Mock(wraps=factory._prepare_supplied_agent_model)
    reapply = Mock(wraps=factory._resolved_model_effort_kwargs)
    monkeypatch.setattr(agent, "_build_launch_model", build)
    monkeypatch.setattr(factory, "create_agent", initial)
    monkeypatch.setattr(factory, "_prepare_supplied_agent_model", replacement)
    monkeypatch.setattr(factory, "_resolved_model_effort_kwargs", reapply)

    await agent._run_agent(None, PROMPT, agent_name="role", no_mcp_config=True)

    first, second = seen["requests"]
    assert [first["account"], second["account"]] == ["one", "two"]
    assert first["deny_read"] and second["deny_read"] == first["deny_read"]
    assert first["effort"] == second["effort"] == "high"
    assert [call.args[0].effort for call in build.await_args_list] == ["high", "high"]
    initial.assert_awaited_once()
    replacement.assert_called_once()
    assert initial.await_args.kwargs.get("effort_in_model") is True
    assert replacement.call_args.kwargs.get("effort_in_model") is True
    reapply.assert_not_called()


@pytest.mark.asyncio
async def test_the_moved_model_keeps_the_runs_scratch_and_the_profiles_effort(
    monkeypatch, tmp_path, homes, agents_dir, mcp_config
):
    """What the launch gave its model before the first turn, the moved model has too: the
    run's scratch directory and the effort the profile declares."""
    from lionhub.agent import child_sandbox
    from lionhub.serve.cli.agent import _run_agent

    monkeypatch.setattr(child_sandbox, "_global_settings", lambda: {"child_sandbox": {}})
    _write_role(agents_dir, scratch="true", effort="high")
    seen = _stub_run(monkeypatch, tmp_path)

    await _run_agent(None, PROMPT, agent_name="role", mcp_config=mcp_config)

    first, second = seen["requests"]
    assert first["request"].scratch_dir, "the run had no scratch directory"
    assert second["request"].scratch_dir == first["request"].scratch_dir
    assert first["effort"] == second["effort"] == "high"


@pytest.mark.asyncio
async def test_a_moved_run_sends_what_a_run_launched_on_that_account_sends(
    monkeypatch, tmp_path, homes, agents_dir, mcp_config
):
    """The move and the launch build the model by the same steps, so the next account's
    request is the one a run started there would send; only the generated profile's name,
    which is new for each file, differs."""
    from lionhub.agent import child_sandbox
    from lionhub.serve.cli.agent import _run_agent

    monkeypatch.setattr(child_sandbox, "_global_settings", lambda: {"child_sandbox": {}})
    _write_role(agents_dir, deny_read="[~/.ssh]")
    moved = _stub_run(monkeypatch, tmp_path)
    await _run_agent(None, PROMPT, agent_name="role", mcp_config=mcp_config)
    written_by_the_move = len(_generated(homes["two"]))

    _write_role(agents_dir, account="two", deny_read="[~/.ssh]", account_fallback="[one]")
    launched = _stub_run(monkeypatch, tmp_path, refused=())
    await _run_agent(None, PROMPT, agent_name="role", mcp_config=mcp_config)
    written_by_the_launch = len(_generated(homes["two"])) - written_by_the_move

    # The move writes into the next home what a launch there writes.
    assert written_by_the_move == written_by_the_launch > 0

    on_two = moved["requests"][1]
    direct = launched["requests"][0]
    assert on_two["account"] == direct["account"] == "two"
    assert on_two["profile_text"] == direct["profile_text"]

    def sent(record) -> dict:
        request = record["request"].model_dump()
        request.pop("profile")
        request["env"] = dict(reveal_redacted(record["request"].env))
        return request

    assert sent(on_two) == sent(direct)


@pytest.mark.asyncio
async def test_a_turn_answered_on_the_refused_account_reaches_the_first_turn_on_the_next(
    monkeypatch, tmp_path, homes
):
    """No Codex thread is resumed: each turn renders the branch into its prompt, so a fresh
    thread on the next account still carries every turn the branch holds."""
    from lionagi import Branch
    from lionhub.agent.subscription_accounts import resolve_leg_account
    from lionhub.orchestration.spawn import DEFAULT_WORKLOAD
    from lionhub.serve.cli.agent import (
        _build_launch_model,
        _first_turn_on_fallback_accounts,
        _LaunchModelRequest,
        _move_codex_run,
    )

    seen = _stub_run(monkeypatch, tmp_path, refused=())
    launch = _LaunchModelRequest(
        provider="codex",
        model="work",
        canonical="codex",
        yolo=True,
        verbose=False,
        theme=None,
        effort=None,
        effort_origin="default",
        fast=False,
        bypass=False,
        mcp_resolution=SimpleNamespace(servers=None, exclusive=False),
        account_connectors=(),
        contain_account_integrations=False,
        containment_profile=None,
        workload=DEFAULT_WORKLOAD,
        tool_settings=None,
        profile=None,
        agent_name=None,
        requested_account={"account": "one"},
    )
    one = resolve_leg_account("codex", account="one")
    branch = Branch(chat_model=(await _build_launch_model(launch, one)).chat_model)

    async def turn(instruction: str):
        return await branch.operate(
            instruction=instruction,
            stream_persist=True,
            persist_dir=str(tmp_path / "stream"),
            snapshot_dir=str(tmp_path / "branches"),
        )

    await turn("the earlier question")
    seen["refused"].add("one")

    async def move(leg):
        held, _ = await _move_codex_run(
            branch,
            leg,
            launch=launch,
            shape=lambda candidate: None,
            profile=None,
            agent_name=None,
            cwd=None,
            scratch=None,
            run_profiles=set(),
        )
        return held

    await _first_turn_on_fallback_accounts(
        branch,
        lambda: turn(PROMPT),
        provider="codex",
        leg_account=one,
        fallback=("two",),
        account_switches=[],
        run_manifest={},
        snapshot_dir=str(tmp_path / "branches"),
        move=move,
    )

    answered, refused, moved = seen["requests"]
    assert [answered["account"], refused["account"], moved["account"]] == ["one", "one", "two"]
    assert "the earlier question" in moved["prompt"] and "answer-1" in moved["prompt"]
    assert moved["prompt"].count(PROMPT) == 1


# ---- who removes a generated profile ----------------------------------------------------


def test_a_generated_profile_is_removed_only_by_the_process_that_wrote_it(tmp_path):
    from lionhub.agent import factory

    home = tmp_path / "codex"
    home.mkdir()
    kwargs: dict = {}
    with factory._collect_codex_profiles(set()) as collected:
        factory._write_codex_mcp_secret_profile(
            kwargs, {"tools": {"env": {"TOOL_SETTING": "on"}}}, {"CODEX_HOME": str(home)}
        )
    (written,) = collected
    assert written.name == f"{kwargs['profile']}.config.toml" and written.is_file()
    other_process = home / ("lionagi-mcp-" + "f" * 32 + ".config.toml")
    other_process.write_text("")

    assert factory._remove_written_codex_profile(other_process) is False
    assert other_process.is_file()
    assert factory._remove_written_codex_profile(written) is True
    assert not written.exists()
    # Removed once: the exit hook, which removes through the same test, finds nothing to do.
    assert factory._remove_written_codex_profile(written) is False


@pytest.mark.asyncio
async def test_runs_running_at_once_each_collect_only_the_profiles_they_wrote(tmp_path):
    """Two runs in one process writing into one home at the same moment: each run's set
    holds its own files, so neither run's move can remove the other's."""
    import asyncio

    from lionhub.agent import factory

    home = tmp_path / "codex"
    home.mkdir()
    both_writing = asyncio.Barrier(2)

    async def run(setting: str) -> tuple[set, str]:
        kwargs: dict = {}
        with factory._collect_codex_profiles(set()) as collected:
            await both_writing.wait()
            factory._write_codex_mcp_secret_profile(
                kwargs, {"tools": {"env": {"SETTING": setting}}}, {"CODEX_HOME": str(home)}
            )
            await both_writing.wait()
        return collected, kwargs["profile"]

    (first, first_profile), (second, second_profile) = await asyncio.gather(run("a"), run("b"))
    assert [p.name for p in first] == [f"{first_profile}.config.toml"]
    assert [p.name for p in second] == [f"{second_profile}.config.toml"]
    # Outside any run nothing collects.
    factory._write_codex_mcp_secret_profile(
        {}, {"tools": {"env": {"SETTING": "c"}}}, {"CODEX_HOME": str(home)}
    )
    assert len(first) == len(second) == 1


# ---- a move that does not happen leaves nothing behind -----------------------------------


class _Model:
    def __init__(self) -> None:
        self.closed = 0
        self.endpoint = SimpleNamespace(_runtime_state={})

    async def close(self) -> None:
        self.closed += 1


def _stub_move(monkeypatch, home: Path, *, refuse_at: str, error: BaseException):
    """Stand-ins for the steps of a move: the build writes a generated profile into *home* and
    returns a model, and the step named *refuse_at* raises *error*. Returns the model the build
    makes and the run's spawn shape."""
    import lionhub.serve.cli.agent as agent_mod
    from lionhub.agent import factory

    model = _Model()

    async def build(launch, leg):
        factory._write_codex_mcp_secret_profile(
            {}, {"tools": {"env": {"TOOL_SETTING": "on"}}}, {"CODEX_HOME": str(home)}
        )
        if refuse_at == "build":
            raise error
        return SimpleNamespace(chat_model=model)

    def step(name: str):
        def run(*args, **kwargs):
            if refuse_at == name:
                raise error

        return run

    monkeypatch.setattr(agent_mod, "_build_launch_model", build)
    monkeypatch.setattr(
        agent_mod, "Branch", lambda chat_model, **kwargs: SimpleNamespace(chat_model=chat_model)
    )
    monkeypatch.setattr(agent_mod, "_hold_profile_reads", step("holds"))
    monkeypatch.setattr(agent_mod, "_bind_run_scratch", step("scratch"))
    return model, step("shape")


async def _move(branch, shape, run_profiles: set[Path]):
    from lionhub.serve.cli.agent import _move_codex_run

    return await _move_codex_run(
        branch,
        SimpleNamespace(),
        launch=None,
        shape=shape,
        profile=None,
        agent_name=None,
        cwd=None,
        scratch=None,
        run_profiles=run_profiles,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("refuse_at", ["shape", "holds", "scratch"])
async def test_a_step_that_refuses_the_next_accounts_model_closes_it_and_removes_its_profile(
    monkeypatch, tmp_path, refuse_at
):
    from lionagi._errors import ConfigurationError

    home = tmp_path / "codex-two"
    home.mkdir()
    model, shape = _stub_move(
        monkeypatch, home, refuse_at=refuse_at, error=ConfigurationError("refused here")
    )
    old = _Model()
    branch = SimpleNamespace(chat_model=old, parse_model=None)
    run_profiles: set[Path] = set()

    reason, launched = await _move(branch, shape, run_profiles)

    assert (reason, launched) == (
        "its model could not be built on that account: refused here",
        None,
    )
    assert model.closed == 1
    assert _generated(home) == []
    assert branch.chat_model is old and old.closed == 0
    assert run_profiles == set()


@pytest.mark.asyncio
@pytest.mark.parametrize("refuse_at", ["build", "shape", "holds", "scratch"])
async def test_a_move_that_fails_another_way_raises_and_leaves_nothing_on_the_next_account(
    monkeypatch, tmp_path, refuse_at
):
    home = tmp_path / "codex-two"
    home.mkdir()
    model, shape = _stub_move(
        monkeypatch, home, refuse_at=refuse_at, error=RuntimeError("the step broke")
    )
    old = _Model()
    branch = SimpleNamespace(chat_model=old, parse_model=None)
    run_profiles: set[Path] = set()

    with pytest.raises(RuntimeError, match="the step broke"):
        await _move(branch, shape, run_profiles)

    # A build that raised made no model to close.
    assert model.closed == (0 if refuse_at == "build" else 1)
    assert _generated(home) == []
    assert branch.chat_model is old and old.closed == 0
    assert run_profiles == set()


# ---- an unlisted model at launch ---------------------------------------------------------


@pytest.mark.asyncio
async def test_an_unlisted_default_model_is_refused_naming_how_to_choose_one(
    monkeypatch, tmp_path, homes, agents_dir
):
    """A spec naming only the provider runs the provider's default model; when the account
    does not list it, the refusal says it was the default and how to name another."""
    from lionagi._errors import ConfigurationError
    from lionhub.serve.cli.agent import _run_agent

    _write_role(agents_dir, model="codex")
    seen = _stub_run(monkeypatch, tmp_path, refused=(), unlisted=("one",))

    with pytest.raises(ConfigurationError) as refused:
        await _run_agent(None, PROMPT, agent_name="role", no_mcp_config=True)

    message = str(refused.value)
    assert "is not available on account 'one'" in message
    assert "It is the 'codex' default" in message
    assert "'codex/<model>'" in message
    assert seen["requests"] == []


@pytest.mark.asyncio
async def test_an_unlisted_named_model_is_refused_without_the_default_note(
    monkeypatch, tmp_path, homes, agents_dir
):
    from lionagi._errors import ConfigurationError
    from lionhub.serve.cli.agent import _run_agent

    _write_role(agents_dir, model="codex/gpt-5.5")
    _stub_run(monkeypatch, tmp_path, refused=(), unlisted=("one",))

    with pytest.raises(ConfigurationError) as refused:
        await _run_agent(None, PROMPT, agent_name="role", no_mcp_config=True)

    message = str(refused.value)
    assert "model 'gpt-5.5' is not available on account 'one'" in message
    assert "default" not in message
    assert "Choose a model the account lists" in message
