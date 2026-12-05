# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""`li agent` asks the run's account for its model before the run is allocated: a model the
account's fetched list does not name refuses the run with no child started, naming the model and
the account; a list that cannot be trusted lets the run go ahead and says so."""

from __future__ import annotations

import json

import pytest

import lionhub.orchestration.console as console
import lionhub.providers.openai.codex as codex_mod
from lionagi._errors import ConfigurationError

from ...providers.test_model_availability import write_fake_codex
from .test_agent_subscription_account import _capture, _role, _stored_branch, _use_role


def _recorded(seen) -> list:
    """The ``model_availability`` each manifest write carried, None where it had none."""
    assert seen["manifest"]
    return [json.loads(manifest).get("model_availability") for manifest in seen["manifest"]]


@pytest.fixture
def notes(monkeypatch) -> list[str]:
    said: list[str] = []
    monkeypatch.setattr(console, "progress", lambda message, *a, **k: said.append(message))
    return said


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A codex home with no sign-in, and the fake CLI as the codex binary."""
    home = tmp_path / "codex-home"
    home.mkdir()
    (home / "config.toml").write_text("")
    monkeypatch.setattr(codex_mod, "CODEX_CLI", str(write_fake_codex(tmp_path / "codex")))
    return home.resolve()


@pytest.mark.asyncio
async def test_a_model_the_account_does_not_list_is_refused_before_the_run(
    monkeypatch, tmp_path, home
):
    from lionhub.serve.cli.agent import _run_agent

    (home / "auth.json").write_text("{}")
    _use_role(monkeypatch, _role(codex_home=str(home)))
    seen = _capture(monkeypatch, tmp_path)

    with pytest.raises(ConfigurationError) as caught:
        await _run_agent("codex/gpt-5.5", "do it", agent_name="role")

    message = str(caught.value)
    assert "'gpt-5.5' is not available" in message
    assert f"the codex home {home}" in message
    assert seen["env"] == [] and seen["manifest"] == []


@pytest.mark.asyncio
async def test_a_model_the_account_lists_runs(monkeypatch, tmp_path, home, notes):
    from lionhub.serve.cli.agent import _run_agent

    (home / "auth.json").write_text("{}")
    monkeypatch.setenv("FAKE_SLUGS", "gpt-5.5,gpt-6")
    _use_role(monkeypatch, _role(codex_home=str(home)))
    seen = _capture(monkeypatch, tmp_path)

    await _run_agent("codex/gpt-5.5", "do it", agent_name="role")

    assert seen["env"][-1]["CODEX_HOME"] == str(home)
    assert (home / "calls").read_text() == "debug models\n"
    assert not [note for note in notes if "availability" in note]
    expected = {
        "model": "gpt-5.5",
        "availability": "available",
        "reason": "the account's model list names it",
    }
    assert _recorded(seen) == [expected] * len(seen["manifest"])
    # The notice reads the record back from run.json: a key spelt differently on either side
    # would drop it from every notice.
    from types import SimpleNamespace

    from lionhub.serve.cli.orchestrate._notify import _run_record_fields

    run = SimpleNamespace(read_manifest=lambda: json.loads(seen["manifest"][-1]))
    assert _run_record_fields(run) == {"model_availability": expected}


@pytest.mark.asyncio
async def test_a_config_profile_on_another_provider_runs_without_asking_the_account(
    monkeypatch, tmp_path, home, notes
):
    """A codex config profile named as the model routes it to its own provider; the signed-in
    account's list does not cover that model, so the run is not refused on it."""
    from lionhub.serve.cli.agent import _run_agent

    (home / "auth.json").write_text("{}")
    (home / "routed.config.toml").write_text(
        'model = "vendor/routed-model"\nmodel_provider = "openrouter"\n'
    )
    _use_role(monkeypatch, _role(codex_home=str(home)))
    seen = _capture(monkeypatch, tmp_path)

    await _run_agent("codex/routed", "do it", agent_name="role")

    assert seen["env"]
    assert not (home / "calls").exists()
    (note,) = [note for note in notes if "availability" in note]
    assert note.startswith("model 'vendor/routed-model' on the codex home ")
    assert "model provider 'openrouter'" in note
    (recorded,) = set(map(json.dumps, _recorded(seen)))
    recorded = json.loads(recorded)
    assert (recorded["model"], recorded["availability"]) == ("vendor/routed-model", "unknown")
    assert recorded["reason"] in note


@pytest.mark.asyncio
async def test_an_unknown_model_runs_and_the_launch_says_so(monkeypatch, tmp_path, home, notes):
    """The home holds no sign-in, so the CLI is not asked and its list is not trusted."""
    from lionhub.serve.cli.agent import _run_agent

    _use_role(monkeypatch, _role(codex_home=str(home)))
    seen = _capture(monkeypatch, tmp_path)

    await _run_agent("codex/gpt-5.5", "do it", agent_name="role")

    assert seen["env"]
    assert not (home / "calls").exists()
    (note,) = [note for note in notes if "availability" in note]
    assert note.startswith(f"model 'gpt-5.5' on the codex home {home}: ")
    assert "not verified" in note and "no sign-in" in note
    (recorded,) = set(map(json.dumps, _recorded(seen)))
    recorded = json.loads(recorded)
    assert (recorded["model"], recorded["availability"]) == ("gpt-5.5", "unknown")
    assert "no sign-in" in recorded["reason"] and recorded["reason"] in note


@pytest.mark.asyncio
async def test_a_resumed_run_is_not_checked_and_records_no_availability(
    monkeypatch, tmp_path, home, notes
):
    import lionhub.serve.cli.agent as agent_mod
    from lionhub.serve.cli.agent import _run_agent

    (home / "auth.json").write_text("{}")
    branch_id, path = _stored_branch(
        tmp_path, {"codex_home": str(home), "account_provider": "codex"}
    )
    monkeypatch.setattr(agent_mod, "find_branch", lambda bid: ("run-x", path))
    seen = _capture(monkeypatch, tmp_path)

    await _run_agent(None, "continue", resume=branch_id)

    assert seen["env"][-1]["CODEX_HOME"] == str(home)
    assert not (home / "calls").exists()
    assert not [note for note in notes if "availability" in note]
    assert _recorded(seen) == [None] * len(seen["manifest"])


# The --notify notice

_CHECKED = {"model": "gpt-5.5", "availability": "unknown", "reason": "no list"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("manifest", "expected"),
    [
        ({"model_availability": _CHECKED}, {"model_availability": _CHECKED}),
        (
            {"model_availability": _CHECKED, "completion_marker": {"final_state": "cleared"}},
            {"completion_marker_state": "cleared", "model_availability": _CHECKED},
        ),
        (
            {"model_availability": {**_CHECKED, "extra": "kept out"}},
            {"model_availability": _CHECKED},
        ),
        ({"model_availability": {"model": "gpt-5.5", "availability": "unknown"}}, {}),
        ({"model_availability": {**_CHECKED, "reason": None}}, {}),
        ({"model_availability": "unknown"}, {}),
        ({}, {}),
    ],
    ids=[
        "recorded",
        "beside-marker",
        "extra-key",
        "no-reason",
        "null-reason",
        "not-a-table",
        "none",
    ],
)
async def test_the_notice_carries_the_recorded_availability_only_when_recorded(
    monkeypatch, tmp_path, manifest, expected
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from lionhub.orchestration.runs import RunDir
    from lionhub.serve.cli.orchestrate._notify import deliver_flow_notify_now
    from lionhub.state.lifecycle import notify_settings
    from lionhub.state.reasons import RunReasons

    run = RunDir(
        run_id="availability-notice",
        state_root=tmp_path / "state",
        artifact_root=tmp_path / "artifacts",
    )
    run.ensure_state_dirs()
    run.write_manifest({"status": "completed", **manifest})
    payloads: list[dict] = []

    async def spawn(argv, env, _marker):
        payloads.append(json.loads(env["LIONAGI_NOTIFY_PAYLOAD"]))
        return SimpleNamespace(communicate=AsyncMock(return_value=(b"", b"")), returncode=0), None

    monkeypatch.setattr(notify_settings, "_spawn_in_group", spawn)
    await deliver_flow_notify_now(
        override="capture-notify",
        run=run,
        entity_kind="invocation",
        entity_id="inv-availability",
        invocation_id="inv-availability",
        flow_kind="agent",
        playbook=None,
        save_dir=str(run.artifact_root),
        cwd=str(tmp_path),
        started_at=1.0,
        final_response="done",
        terminal_status="completed",
        reason_code=RunReasons.COMPLETED_OK,
        occurred_at=2.0,
    )

    [payload] = payloads
    keys = ("completion_marker_state", "model_availability")
    assert {key: payload[key] for key in keys if key in payload} == expected
    # The common fields are all still there, in their order, ahead of the added keys.
    assert list(payload)[: len(payload) - len(expected)][-1] == "correlation"


def test_li_agent_and_profile_show_hand_the_check_one_request(monkeypatch, tmp_path, home):
    """For a model that names a codex config profile and a run handed no MCP servers,
    `li profile show --check-availability` asks the check what `li agent` asks before the run:
    the model the profile resolves to and the profile's settings, and no other request key."""
    import asyncio

    import lionhub.providers.model_availability as availability
    from lionhub.providers._cli_subprocess import reveal_redacted
    from lionhub.serve.cli.agent import _run_agent
    from lionhub.serve.cli.profile import _codex_cli_model

    (home / "auth.json").write_text("{}")
    (home / "tuned.config.toml").write_text(
        'model = "gpt-5.5"\nmodel_reasoning_summary = "concise"\n'
    )
    asked: list[tuple] = []

    async def check(provider, model, *, env=None, profile=None, codex_request=None):
        request = {key: reveal_redacted(value) for key, value in codex_request.items()}
        asked.append((provider, model, env["CODEX_HOME"], request))
        return availability.ModelAvailability(model, "available", "the account's list names it")

    monkeypatch.setattr(availability, "check_model_availability", check)
    _use_role(monkeypatch, _role(codex_home=str(home)))
    _capture(monkeypatch, tmp_path)

    asyncio.run(_run_agent("codex/tuned", "do it", agent_name="role"))
    shown = _codex_cli_model({"model": "codex/tuned", "codex_home": str(home)})

    expected = (
        "codex",
        "gpt-5.5",
        str(home),
        {"config_overrides": {"model_reasoning_summary": "concise"}, "profile": None, "oss": None},
    )
    assert asked == [expected, expected]
    assert (shown["name"], shown["availability"]) == ("gpt-5.5", "available")


def test_an_unreadable_run_json_leaves_every_record_key_out():
    from types import SimpleNamespace

    from lionhub.serve.cli.orchestrate._notify import _run_record_fields

    def broken():
        raise ValueError("not json")

    assert _run_record_fields(SimpleNamespace(read_manifest=broken)) == {}
    assert _run_record_fields(SimpleNamespace(read_manifest=lambda: ["not", "a", "table"])) == {}
    assert _run_record_fields(None) == {}
