# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""A profile's ``account_fallback``: a new Claude Code run whose account refuses its first
turn for quota moves to the next listed account and sends the prompt again. Nothing else
moves it; the saved branch holds the prompt once; every attempt is in the run record."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import lionhub.agent.subscription_accounts as accounts
from lionagi._provider_errors import (
    ProviderAuthError,
    ProviderCapacityError,
    ProviderQuotaError,
    ProviderQuotaExhaustedError,
)
from lionhub.agent.subscription_accounts import SubscriptionAccountError
from lionhub.orchestration.spawn import _parse_profile
from lionhub.providers._cli_subprocess import reveal_redacted

from .orchestrate.test_worker_artifact_directive import _build_worker
from .test_agent_resume_model_override import _wire_agent_stubs
from .test_agent_subscription_account import TOKEN, TOKEN_TWO, _role

TOKEN_THREE = "tok-not-a-real-token-three-24680"
PROMPT = "do the task"


@pytest.fixture
def logins(tmp_path, monkeypatch):
    directory = tmp_path / "logins"
    directory.mkdir()
    monkeypatch.setenv(accounts.LOGINS_DIR_ENV, str(directory))
    (directory / "claude-alpha").write_text(TOKEN)
    (directory / "claude-two").write_text(TOKEN_TWO)
    (directory / "claude-three").write_text(TOKEN_THREE)
    return directory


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


def _write_role(agents_dir: Path, **keys: str) -> Path:
    path = agents_dir / "role.md"
    path.write_text(_role(**keys))
    return path


def _harness(
    monkeypatch,
    tmp_path,
    refusals: dict[str, Any],
    *,
    reply_first: bool = False,
    admit: bool = False,
):
    """Run the agent with an ``operate`` that adds the prompt, then raises what *refusals*
    holds for the token the turn ran with, or saves the branch and returns.

    Records, per turn: the child environment, the session id the endpoint held, the prompts
    already on the branch, and the branch id. Records every manifest written. With *admit*,
    each turn first takes the machine-wide admission the CLI spawn takes from that child
    environment, records each account pool's held slots while it holds them, and gives them
    back when the turn ends, as the provider's closed stream does.
    """
    import lionhub.serve.cli.agent as agent_mod
    from lionagi import Branch
    from lionagi.operations.run.run import _write_branch_snapshot
    from lionagi.protocols.messages import Instruction
    from lionhub.providers._subagent_admission import (
        account_admission,
        admit_subagent,
        subagent_admission_status,
    )

    seen: dict[str, list] = {
        "env": [],
        "session": [],
        "prior": [],
        "branch": [],
        "manifest": [],
        "pools": [],
    }

    async def fake_operate(self, instruction=None, **kw):
        if not admit:
            return await turn(self, instruction, **kw)
        env = reveal_redacted(self.chat_model.endpoint._runtime_state.get("env"))
        account, cap = account_admission(env)
        lease = await admit_subagent(engine=None, environ={}, account=account, account_cap=cap)
        try:
            pools = subagent_admission_status({})["pools"]
            seen["pools"].append(
                {p: e["held"] for p, e in pools.items() if p.startswith("account.")}
            )
            return await turn(self, instruction, **kw)
        finally:
            lease.release()

    async def turn(self, instruction, **kw):
        endpoint = self.chat_model.endpoint
        env = reveal_redacted(endpoint._runtime_state.get("env"))
        seen["env"].append(env)
        seen["session"].append(endpoint.session_id)
        seen["prior"].append(
            [m.content.instruction for m in self.msgs.messages if isinstance(m, Instruction)]
        )
        seen["branch"].append(str(self.id))
        await self.msgs.a_add_message(instruction=instruction)
        refusal = refusals.get(env.get("CLAUDE_CODE_OAUTH_TOKEN"))
        if refusal is not None:
            endpoint.session_id = "session-of-the-refused-account"
            if reply_first:
                await self.msgs.a_add_message(assistant_response="half an answer")
            raise refusal()
        await _write_branch_snapshot(self, kw["snapshot_dir"])
        return "ok"

    _wire_agent_stubs(monkeypatch, tmp_path)
    monkeypatch.setattr(Branch, "operate", fake_operate)
    monkeypatch.setattr(
        agent_mod,
        "allocate_run",
        lambda: SimpleNamespace(
            run_id="r",
            artifact_root=tmp_path / "artifacts",
            stream_dir=tmp_path / "stream",
            branches_dir=tmp_path / "branches",
            write_manifest=lambda manifest: seen["manifest"].append(json.dumps(manifest)),
        ),
    )
    return seen


def _warnings(caplog) -> list[str]:
    from lionhub.state.log_channels import WARN_LOGGER_NAME

    return [r.getMessage() for r in caplog.records if r.name == WARN_LOGGER_NAME]


def _quota() -> ProviderQuotaError:
    return ProviderQuotaError("Claude Code said: You've hit your session limit")


def _exhausted() -> ProviderQuotaExhaustedError:
    exc = ProviderQuotaExhaustedError("Claude Code said: usage allocation exhausted")
    exc.retry_after_seconds = 3600
    return exc


def _wrapped() -> ValueError:
    """iModel re-raises a stream failure as a ValueError caused by the provider's error."""
    try:
        raise _quota()
    except ProviderQuotaError as quota:
        try:
            raise ValueError("the stream failed") from quota
        except ValueError as wrapped:
            return wrapped


def _reason(exc: BaseException) -> str:
    from lionhub.orchestration.runs import resolve_run_reason

    return resolve_run_reason(status="failed", exception=exc)[0]


# ---- the profile key --------------------------------------------------------------------


def test_the_profile_lists_the_accounts_in_order():
    profile = _parse_profile("r", _role(account="alpha", account_fallback="[two, three]"))
    assert profile.account_fallback == ("two", "three")
    assert "account_fallback" not in profile.extra
    assert _parse_profile("r", _role(account="alpha")).account_fallback == ()


@pytest.mark.parametrize(
    ("keys", "match"),
    [
        ({"account": "alpha", "account_fallback": "two"}, "must be a list"),
        ({"account_fallback": "[two]"}, "needs `account`"),
        ({"codex_home": "/opt/codex", "account_fallback": "[two]"}, "needs `account`"),
        ({"account": "alpha", "account_fallback": "[two, two]"}, "more than once"),
        ({"account": "alpha", "account_fallback": "[two, alpha]"}, "own account"),
        ({"account": "alpha", "account_fallback": "[Not-Valid]"}, "not an account name"),
    ],
)
def test_a_malformed_fallback_is_refused_when_the_profile_is_read(keys, match):
    with pytest.raises(SubscriptionAccountError, match=match):
        _parse_profile("r", _role(**keys))


# ---- launch -----------------------------------------------------------------------------


def test_a_fallback_on_a_provider_with_no_accounts_is_refused(agents_dir):
    """A Claude Code run and a Codex run move; a run on any other provider has no account to
    move to, and the refusal names the profile file and the provider."""
    from lionhub.serve.cli.agent import _check_account_fallback

    path = _write_role(
        agents_dir, model="gemini-cli/gemini-3", account="alpha", account_fallback="[two]"
    )
    profile = _parse_profile("role", path.read_text())

    with pytest.raises(
        SubscriptionAccountError, match="moves only a Claude Code or a Codex run"
    ) as c:
        _check_account_fallback("role", profile, "gemini-cli")

    assert str(path) in str(c.value) and "'gemini-cli'" in str(c.value)


@pytest.mark.asyncio
async def test_a_listed_name_that_does_not_resolve_is_refused_at_launch(
    monkeypatch, tmp_path, logins, agents_dir
):
    from lionhub.serve.cli.agent import _run_agent

    path = _write_role(
        agents_dir, model="claude_code/sonnet", account="alpha", account_fallback="[two, nobody]"
    )
    seen = _harness(monkeypatch, tmp_path, {})

    with pytest.raises(SubscriptionAccountError, match="lists 'nobody' in account_fallback") as c:
        await _run_agent(None, PROMPT, agent_name="role")

    assert str(path) in str(c.value)
    assert seen["env"] == [] and seen["manifest"] == []


# ---- the move ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "refusal", [_quota, _exhausted, _wrapped], ids=["quota", "exhausted", "wrapped"]
)
async def test_a_quota_refusal_moves_the_first_turn_to_the_next_account(
    monkeypatch, tmp_path, logins, agents_dir, caplog, refusal
):
    from lionhub.serve.cli.agent import _run_agent

    _write_role(
        agents_dir, model="claude_code/sonnet", account="alpha", account_fallback="[two, three]"
    )
    seen = _harness(monkeypatch, tmp_path, {TOKEN: refusal})

    with caplog.at_level("WARNING"):
        await _run_agent(None, PROMPT, agent_name="role")

    assert [env["CLAUDE_CODE_OAUTH_TOKEN"] for env in seen["env"]] == [TOKEN, TOKEN_TWO]
    # The refused prompt was removed before it was sent again, and the session the refused
    # account reported was not resumed.
    assert seen["prior"] == [[], []]
    assert seen["session"][1] is None
    manifest = json.loads(seen["manifest"][-1])
    first = {
        "account": "alpha",
        "account_provider": "claude_code",
        "reason": _reason(refusal()),
        "error_class": type(_quota() if refusal is _wrapped else refusal()).__name__,
    }
    if refusal is _exhausted:
        first["retry_after_seconds"] = 3600
    assert manifest["account_attempts"] == [
        first,
        {"account": "two", "account_provider": "claude_code"},
    ]
    assert (manifest["account"], manifest["account_history"]) == ("two", ["alpha", "two"])
    assert all(t not in m for m in seen["manifest"] for t in (TOKEN, TOKEN_TWO))
    warnings = _warnings(caplog)
    assert "account alpha refused (quota); retrying on two (attempt 2 of 3)" in warnings
    assert "accounts tried, in order: alpha, two" in warnings

    snapshot = json.loads((tmp_path / "branches" / f"{seen['branch'][0]}.json").read_text())
    assert snapshot["metadata"]["subscription_account"]["account"] == "alpha"
    assert snapshot["metadata"]["subscription_account_switches"] == [
        {"account": "two", "account_provider": "claude_code"}
    ]


@pytest.mark.parametrize(
    ("refusals", "expected", "success"),
    [
        ({TOKEN: _quota}, ["alpha", "two"], True),
        ({TOKEN: _quota, TOKEN_TWO: _quota}, ["alpha", "two"], False),
        ({TOKEN: lambda: ProviderAuthError("not logged in")}, ["alpha"], False),
    ],
    ids=["quota", "both-limited", "auth"],
)
def test_scheduled_agent_uses_only_the_profiles_authorized_accounts(
    monkeypatch, tmp_path, logins, agents_dir, refusals, expected, success
):
    """Pass the scheduler's rendered arguments through the agent parser and dispatch."""
    import argparse

    from lionhub.orchestration.scheduler.subprocess import build_argv
    from lionhub.serve.cli.agent import add_agent_subparser, run_agent

    _write_role(agents_dir, model="claude_code/sonnet", account="alpha", account_fallback="[two]")
    seen = _harness(monkeypatch, tmp_path, refusals)
    monkeypatch.setenv("LIONAGI_AGENT_DEPTH", "0")
    schedule = {"action_kind": "agent", "action_agent": "role", "action_prompt": "{{payload}}"}
    argv, _ = build_argv(schedule, {"payload": PROMPT}, executable_prefix=["li"])
    parser = argparse.ArgumentParser(prog="li")
    add_agent_subparser(parser.add_subparsers(dest="command", required=True))
    args = parser.parse_args(argv[1:])

    assert args.query == [PROMPT]
    assert (run_agent(args) == 0) is success
    # A third login exists but the profile did not authorize it.
    tokens = {"alpha": TOKEN, "two": TOKEN_TWO}
    assert [env["CLAUDE_CODE_OAUTH_TOKEN"] for env in seen["env"]] == [tokens[a] for a in expected]
    attempts = json.loads(seen["manifest"][-1])["account_attempts"]
    assert [a["account"] for a in attempts] == expected
    assert [a.get("reason") for a in attempts] == [
        _reason(refusals[tokens[a]]()) if tokens[a] in refusals else None for a in expected
    ]


@pytest.mark.asyncio
async def test_the_retry_is_admitted_in_the_next_accounts_pool(
    monkeypatch, tmp_path, logins, agents_dir
):
    """The admission slot is taken per spawn from the account the endpoint holds, so the
    retry after a move counts in the next account's pool, not the refused one's."""
    import lionhub.providers._subagent_admission as admission
    from lionhub.serve.cli.agent import _run_agent

    monkeypatch.setattr(admission, "_pools_root", lambda: tmp_path / "pools")
    # Both accounts as accounts.toml rows with a cap, reading the same tokens from a .env file.
    dotenv = tmp_path / "tokens.env"
    dotenv.write_text(f"ALPHA_TOKEN={TOKEN}\nTWO_TOKEN={TOKEN_TWO}\n")
    for name in ("alpha", "two"):
        (logins / f"claude-{name}").unlink()
    (logins / accounts.ACCOUNTS_FILE).write_text(
        "".join(
            f'[claude_code.{name}]\nmax_concurrent = 1\ndotenv = {{ file = "{dotenv}", '
            f'var = "{var}" }}\n'
            for name, var in (("alpha", "ALPHA_TOKEN"), ("two", "TWO_TOKEN"))
        )
    )
    _write_role(agents_dir, model="claude_code/sonnet", account="alpha", account_fallback="[two]")
    seen = _harness(monkeypatch, tmp_path, {TOKEN: _quota}, admit=True)

    await _run_agent(None, PROMPT, agent_name="role")

    assert [env["CLAUDE_CODE_OAUTH_TOKEN"] for env in seen["env"]] == [TOKEN, TOKEN_TWO]
    assert seen["pools"] == [
        {"account.claude_code.alpha": 1},
        {"account.claude_code.alpha": 0, "account.claude_code.two": 1},
    ]


@pytest.mark.asyncio
async def test_the_saved_branch_holds_the_prompt_once_and_a_resume_sends_it_once(
    monkeypatch, tmp_path, logins, agents_dir
):
    import lionhub.serve.cli.agent as agent_mod
    from lionagi import Branch
    from lionagi.protocols.messages import Instruction
    from lionhub.serve.cli.agent import _run_agent

    _write_role(agents_dir, model="claude_code/sonnet", account="alpha", account_fallback="[two]")
    seen = _harness(monkeypatch, tmp_path, {TOKEN: _quota})
    await _run_agent(None, PROMPT, agent_name="role")

    path = tmp_path / "branches" / f"{seen['branch'][0]}.json"
    saved = Branch.from_dict(json.loads(path.read_text()))
    prompts = [m.content.instruction for m in saved.messages if isinstance(m, Instruction)]
    assert prompts == [PROMPT]

    monkeypatch.setattr(agent_mod, "find_branch", lambda bid: ("run-x", path))
    await _run_agent(None, "and the next step", resume=seen["branch"][0])

    # The resumed turn ran on the account the run moved to, with the prompt on its branch once.
    assert seen["env"][-1]["CLAUDE_CODE_OAUTH_TOKEN"] == TOKEN_TWO
    assert seen["prior"][-1] == [PROMPT]


@pytest.mark.asyncio
async def test_every_account_refusing_ends_the_run_with_every_attempt_recorded(
    monkeypatch, tmp_path, logins, agents_dir, caplog
):
    from lionhub.serve.cli.agent import _run_agent

    _write_role(
        agents_dir, model="claude_code/sonnet", account="alpha", account_fallback="[two, three]"
    )
    refusals = {TOKEN: _quota, TOKEN_TWO: _quota, TOKEN_THREE: _quota}
    seen = _harness(monkeypatch, tmp_path, refusals)

    with caplog.at_level("WARNING"), pytest.raises(ProviderQuotaError):
        await _run_agent(None, PROMPT, agent_name="role")

    tokens = [env["CLAUDE_CODE_OAUTH_TOKEN"] for env in seen["env"]]
    assert tokens == [TOKEN, TOKEN_TWO, TOKEN_THREE]
    attempts = json.loads(seen["manifest"][-1])["account_attempts"]
    assert [(a["account"], a["error_class"]) for a in attempts] == [
        ("alpha", "ProviderQuotaError"),
        ("two", "ProviderQuotaError"),
        ("three", "ProviderQuotaError"),
    ]
    assert "accounts tried, in order: alpha, two, three" in _warnings(caplog)
    # Saved at each move, so a run that ends before its next turn saves leaves the moves and
    # no refused prompt on disk.
    from lionagi import Branch
    from lionagi.protocols.messages import Instruction

    snapshot = json.loads((tmp_path / "branches" / f"{seen['branch'][0]}.json").read_text())
    switches = snapshot["metadata"]["subscription_account_switches"]
    assert [s["account"] for s in switches] == ["two", "three"]
    assert not any(isinstance(m, Instruction) for m in Branch.from_dict(snapshot).messages)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "refusal",
    [
        lambda: ProviderAuthError("Claude Code said: not logged in"),
        lambda: ProviderCapacityError("Claude Code said: overloaded"),
        lambda: RuntimeError("something else"),
    ],
    ids=["auth", "capacity", "other"],
)
async def test_a_failure_other_than_quota_does_not_move(
    monkeypatch, tmp_path, logins, agents_dir, caplog, refusal
):
    from lionhub.serve.cli.agent import _run_agent

    _write_role(agents_dir, model="claude_code/sonnet", account="alpha", account_fallback="[two]")
    seen = _harness(monkeypatch, tmp_path, {TOKEN: refusal})

    with caplog.at_level("WARNING"), pytest.raises(type(refusal())):
        await _run_agent(None, PROMPT, agent_name="role")

    assert [env["CLAUDE_CODE_OAUTH_TOKEN"] for env in seen["env"]] == [TOKEN]
    attempts = json.loads(seen["manifest"][-1])["account_attempts"]
    assert attempts == [
        {"account": "alpha", "account_provider": "claude_code", "reason": _reason(refusal())}
    ]
    assert not any("accounts tried" in w for w in _warnings(caplog))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("partial", "reply_first", "why"),
    [
        ("half an answer", False, "the refused turn had already returned text"),
        (None, True, "the refused turn added more than its prompt to the branch"),
    ],
    ids=["partial-text", "reply-on-branch"],
)
async def test_a_refusal_after_anything_came_back_does_not_move(
    monkeypatch, tmp_path, logins, agents_dir, caplog, partial, reply_first, why
):
    from lionhub.serve.cli.agent import _run_agent

    def refusal():
        exc = _quota()
        exc.partial_text = partial
        return exc

    _write_role(agents_dir, model="claude_code/sonnet", account="alpha", account_fallback="[two]")
    seen = _harness(monkeypatch, tmp_path, {TOKEN: refusal}, reply_first=reply_first)

    with caplog.at_level("WARNING"), pytest.raises(ProviderQuotaError):
        await _run_agent(None, PROMPT, agent_name="role")

    assert [env["CLAUDE_CODE_OAUTH_TOKEN"] for env in seen["env"]] == [TOKEN]
    expected = f"account alpha refused the first turn (quota); not moving to two: {why}"
    assert expected in _warnings(caplog)
    assert "subscription_account_switches" not in json.loads(seen["manifest"][-1])


@pytest.mark.asyncio
async def test_an_account_gone_since_launch_does_not_move_the_run(
    monkeypatch, tmp_path, logins, agents_dir, caplog
):
    from lionhub.serve.cli.agent import _run_agent

    def refusal():
        (logins / "claude-two").unlink()
        return _quota()

    _write_role(agents_dir, model="claude_code/sonnet", account="alpha", account_fallback="[two]")
    seen = _harness(monkeypatch, tmp_path, {TOKEN: refusal})

    with caplog.at_level("WARNING"), pytest.raises(ProviderQuotaError):
        await _run_agent(None, PROMPT, agent_name="role")

    assert len(seen["env"]) == 1
    assert any(
        w.startswith(
            "account alpha refused the first turn (quota); not moving to two: "
            "that account cannot be used"
        )
        for w in _warnings(caplog)
    )


@pytest.mark.asyncio
async def test_a_model_that_does_not_take_the_next_account_does_not_move(
    monkeypatch, tmp_path, logins, agents_dir, caplog
):
    """An endpoint that kept no environment of the next account would run the prompt again on
    the refused one, or on this machine's own login."""
    from lionhub.serve.cli.agent import _run_agent

    reached = accounts.leg_account_reached
    monkeypatch.setattr(
        accounts,
        "leg_account_reached",
        lambda leg, state: leg.record["account"] != "two" and reached(leg, state),
    )
    _write_role(agents_dir, model="claude_code/sonnet", account="alpha", account_fallback="[two]")
    seen = _harness(monkeypatch, tmp_path, {TOKEN: _quota})

    with caplog.at_level("WARNING"), pytest.raises(ProviderQuotaError):
        await _run_agent(None, PROMPT, agent_name="role")

    assert len(seen["env"]) == 1
    expected = (
        "account alpha refused the first turn (quota); not moving to two: the branch's model "
        "did not take that account's environment"
    )
    assert expected in _warnings(caplog)


@pytest.mark.asyncio
async def test_the_flag_pins_the_run_to_its_account(monkeypatch, tmp_path, logins, agents_dir):
    from lionhub.serve.cli.agent import _run_agent

    _write_role(agents_dir, model="claude_code/sonnet", account="alpha", account_fallback="[two]")
    seen = _harness(monkeypatch, tmp_path, {TOKEN: _quota})

    with pytest.raises(ProviderQuotaError):
        await _run_agent(None, PROMPT, agent_name="role", account="alpha")

    assert [env["CLAUDE_CODE_OAUTH_TOKEN"] for env in seen["env"]] == [TOKEN]
    assert all("account_attempts" not in json.loads(m) for m in seen["manifest"])


@pytest.mark.asyncio
async def test_a_resumed_branch_does_not_move(monkeypatch, tmp_path, logins, agents_dir):
    """Only a new run's first turn moves; a resume stays on its branch's account."""
    import lionhub.serve.cli.agent as agent_mod
    from lionagi import Branch, iModel
    from lionhub.serve.cli.agent import _run_agent

    _write_role(agents_dir, model="claude_code/sonnet", account="alpha", account_fallback="[two]")
    branch = Branch(chat_model=iModel(provider="claude_code", model="sonnet"))
    branch.metadata["subscription_account"] = {
        "account": "alpha",
        "account_provider": "claude_code",
    }
    path = tmp_path / f"{branch.id}.json"
    path.write_text(json.dumps(branch.to_dict()))
    monkeypatch.setattr(agent_mod, "find_branch", lambda bid: ("run-x", path))
    seen = _harness(monkeypatch, tmp_path, {TOKEN: _quota})

    with pytest.raises(ProviderQuotaError):
        await _run_agent(None, PROMPT, resume=str(branch.id), agent_name="role")

    assert [env["CLAUDE_CODE_OAUTH_TOKEN"] for env in seen["env"]] == [TOKEN]


# ---- the state store --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_store_lists_one_prompt_per_attempt_and_the_snapshot_one(tmp_path, logins):
    """The store records what was sent, so it keeps the refused prompt beside the one sent
    again; the saved branch, which a resume reads, holds it once."""
    from lionagi import Branch, Session, iModel
    from lionagi.hooks import route_message_persistence, unroute_message_persistence
    from lionagi.operations.run.run import _write_branch_snapshot
    from lionagi.protocols.messages import Instruction
    from lionhub.agent.subscription_accounts import resolve_leg_account
    from lionhub.orchestration.runs import _make_message_handler
    from lionhub.serve.cli.agent import (
        _first_turn_on_fallback_accounts,
        _place_account_on_branch,
    )
    from lionhub.state.db import StateDB
    from tests._state_seed import seed_progression_session

    branch = Branch(chat_model=iModel(provider="claude_code", model="sonnet"))
    alpha = resolve_leg_account("claude_code", account="alpha")
    assert _place_account_on_branch(branch, alpha) is None
    session = Session(default_branch=branch)
    session_id, branch_id = str(session.id), str(branch.id)
    db = StateDB(":memory:")
    await db.open()
    snapshots = tmp_path / "branches"
    try:
        await db.create_progression("bp")
        await seed_progression_session(db, id=session_id, progression_id="sp", status="running")
        await db.create_branch({"id": branch_id, "session_id": session_id, "progression_id": "bp"})
        queues: list = []
        callback = _make_message_handler(
            db, branch_id, session_id, "bp", "sp", dedup_set=set(), message_retry_queues=queues
        )
        route = route_message_persistence(session, branch, callback)
        turns = []

        async def take_turn():
            await branch.msgs.a_add_message(instruction=PROMPT)
            turns.append(reveal_redacted(branch.chat_model.endpoint._runtime_state["env"]))
            if len(turns) == 1:
                raise _quota()
            await _write_branch_snapshot(branch, snapshots)
            return "ok"

        manifest: dict = {}
        await _first_turn_on_fallback_accounts(
            branch,
            take_turn,
            provider="claude_code",
            leg_account=alpha,
            fallback=("two",),
            account_switches=[],
            run_manifest=manifest,
            snapshot_dir=str(snapshots),
        )
        assert [await queue.flush_final() for queue in queues] == [True]
        stored = [await db.get_message(uid) for uid in await db.get_progression("bp")]
        unroute_message_persistence(branch, route)
    finally:
        await db.close()

    assert [env["CLAUDE_CODE_OAUTH_TOKEN"] for env in turns] == [TOKEN, TOKEN_TWO]
    sent = [row for row in stored if row["role"] == "user"]
    assert len(sent) == 2 and len({row["id"] for row in sent}) == 2
    assert all(PROMPT in json.dumps(row["content"]) for row in sent)
    saved = Branch.from_dict(json.loads((snapshots / f"{branch_id}.json").read_text()))
    assert [m.content.instruction for m in saved.messages if isinstance(m, Instruction)] == [PROMPT]
    # The branch carries no starting account record here; the history starts at the run's own.
    assert manifest["account_history"] == ["alpha", "two"]


# ---- the endpoints an account is put on -------------------------------------------------


@pytest.mark.parametrize(
    ("parse", "moves"),
    [("claude_code", True), ("codex", False), (None, False)],
    ids=["own-cli-parse-model", "other-provider", "chat-model-parses"],
)
def test_a_separate_parse_model_on_the_same_provider_moves_with_the_chat_model(
    logins, parse, moves
):
    """It spawns the same child, so it runs on the same account and loses the same session."""
    from lionagi import Branch, iModel
    from lionhub.serve.cli.agent import _account_endpoints, _place_account_on_branch

    chat = iModel(provider="claude_code", model="sonnet")
    branch = Branch(chat_model=chat)
    if parse is not None:
        branch.parse_model = iModel(
            provider=parse, model="sonnet" if parse == "claude_code" else "gpt-5.5"
        )
    other = branch.parse_model
    other.endpoint.session_id = "session-of-the-refused-account"
    chat.endpoint.session_id = "session-of-the-refused-account"

    endpoints = _account_endpoints(branch)
    two = accounts.resolve_leg_account("claude_code", account="two")
    assert _place_account_on_branch(branch, two) is None

    assert (other.endpoint in endpoints) is (moves or other is chat)
    assert chat.endpoint.session_id is None
    reached = accounts.leg_account_reached(two, getattr(other.endpoint, "_runtime_state", None))
    assert reached is (moves or other is chat)
    if other is not chat:
        assert (other.endpoint.session_id is None) is moves


# ---- orchestration workers --------------------------------------------------------------


def test_a_worker_with_a_fallback_runs_on_its_account_and_says_it_does_not_move(
    tmp_path, logins, caplog
):
    profile = SimpleNamespace(
        raw_body=True,
        system_prompt="You are a reader.",
        effort=None,
        yolo=False,
        fast_mode=False,
        khive_injection=None,
        account="alpha",
        codex_home=None,
        account_fallback=("two",),
    )
    with caplog.at_level("WARNING"):
        _env, _imodel, built = _build_worker(
            tmp_path, agent_id="reader", role="reader", bare=False, profile=profile
        )
    assert built["imodel_kwargs"]["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == TOKEN
    assert any("account_fallback moves only an `li agent`" in w for w in _warnings(caplog))


class _Built(Exception):
    pass


@pytest.mark.asyncio
async def test_an_orchestrator_with_a_fallback_says_it_does_not_move(monkeypatch, logins, caplog):
    import lionhub.serve.cli.orchestrate._orchestration as orch_mod
    from lionhub.serve.cli.orchestrate._orchestration import setup_orchestration

    profile = _parse_profile(
        "orc", _role(model="claude_code/sonnet", account="alpha", account_fallback="[two]")
    )
    built: dict = {}

    def build(*a, **kw):
        built.update(kw)
        raise _Built

    monkeypatch.setattr(orch_mod, "load_agent_profile", lambda name, *a, **kw: profile)
    monkeypatch.setattr(orch_mod, "build_imodel_from_spec", build)
    with caplog.at_level("WARNING"), pytest.raises(_Built):
        await setup_orchestration(
            pattern_name="Fanout",
            model_spec=None,
            agent_name="orc",
            save_dir=None,
            cwd=None,
            yolo=False,
            verbose=False,
            effort=None,
            theme=None,
            no_mcp_config=True,
        )
    assert built["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == TOKEN
    expected = (
        "orchestrator: account_fallback moves only an `li agent` run; the orchestrator runs "
        "on alpha and does not move."
    )
    assert expected in _warnings(caplog)
