# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""`li agent` asks the run's account for its model before the run is allocated: a model the
account's fetched list does not name refuses the run with no child started, naming the model and
the account; a list that cannot be trusted lets the run go ahead and says so."""

from __future__ import annotations

import pytest

import lionhub.orchestration.console as console
import lionhub.providers.openai.codex as codex_mod
from lionagi._errors import ConfigurationError

from ...providers.test_model_availability import write_fake_codex
from .test_agent_subscription_account import _capture, _role, _use_role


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


@pytest.mark.asyncio
async def test_an_unverified_model_runs_and_the_launch_says_so(monkeypatch, tmp_path, home, notes):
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
