# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Tests for per-profile default --timeout.

Covers:
  * profile 'timeout' used as the --timeout default when the flag is absent
  * an explicit --timeout still beats the profile value
  * an invalid profile 'timeout' is warned-and-ignored, not raised
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from lionhub.orchestration.spawn import AgentProfile, _parse_profile

from . import _agent_run_stubs as run_stubs
from ._worker_fixtures import WorkerSetup

# Unit tests: profile field parsing/validation


# Integration: _run_agent precedence (explicit flag > profile > built-in default)


def _wire_agent_stubs(
    monkeypatch,
    tmp_path: Path,
    *,
    profile: AgentProfile | None = None,
):
    """Wire all external I/O in _run_agent; captures the timeout passed to operate()."""
    import lionhub.serve.cli.agent as agent_mod
    from lionagi import Branch
    from lionagi.service.manager import iModelManager

    captured_timeouts: list[int | None] = []

    async def fake_operate(self, instruction=None, **kw):
        captured_timeouts.append(kw.get("timeout"))
        return "done"

    monkeypatch.setattr(Branch, "operate", fake_operate)
    run_stubs.patch_model_defaults(monkeypatch, agent_mod, iModelManager)
    monkeypatch.setattr(agent_mod, "build_chat_model", lambda *a, **kw: "claude_code/sonnet")

    persistence = WorkerSetup()
    monkeypatch.setattr(agent_mod, "setup_agent_persist", persistence.setup)
    monkeypatch.setattr(agent_mod, "teardown_agent_persist", persistence.teardown)
    run_stubs.patch_run_metadata(monkeypatch, agent_mod)
    run_stubs.patch_run_allocation(monkeypatch, agent_mod, tmp_path)

    if profile is not None:
        monkeypatch.setattr(agent_mod, "load_agent_profile", lambda name: profile)

    return captured_timeouts


@pytest.mark.asyncio
async def test_profile_timeout_used_when_flag_absent(monkeypatch, tmp_path):
    profile = AgentProfile(name="reviewer", model="claude_code/sonnet", timeout=999)
    timeouts = _wire_agent_stubs(monkeypatch, tmp_path, profile=profile)

    from lionhub.serve.cli.agent import _run_agent

    await _run_agent(None, "hello", agent_name="reviewer", timeout=None)

    # What is left of the deadline when the turn starts, so a little under it.
    assert timeouts == [pytest.approx(999, abs=1)] and timeouts[0] <= 999


@pytest.mark.asyncio
async def test_explicit_timeout_beats_profile(monkeypatch, tmp_path):
    profile = AgentProfile(name="reviewer", model="claude_code/sonnet", timeout=999)
    timeouts = _wire_agent_stubs(monkeypatch, tmp_path, profile=profile)

    from lionhub.serve.cli.agent import _run_agent

    await _run_agent(None, "hello", agent_name="reviewer", timeout=42)

    assert timeouts == [pytest.approx(42, abs=1)] and timeouts[0] <= 42


@pytest.mark.asyncio
async def test_no_profile_no_flag_timeout_stays_none(monkeypatch, tmp_path):
    timeouts = _wire_agent_stubs(monkeypatch, tmp_path)

    from lionhub.serve.cli.agent import _run_agent

    await _run_agent("claude_code/sonnet", "hello", timeout=None)

    assert timeouts == [None]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("flag", "profile_timeout", "expected"),
    [
        (None, 999, {"seconds": 999, "origin": "profile"}),
        (42, 999, {"seconds": 42, "origin": "explicit"}),
        (None, None, None),
    ],
)
async def test_the_run_record_names_the_deadline_and_where_it_came_from(
    monkeypatch, tmp_path, flag, profile_timeout, expected
):
    from types import SimpleNamespace

    import lionhub.serve.cli.agent as agent_mod

    profile = AgentProfile(name="reviewer", model="claude_code/sonnet", timeout=profile_timeout)
    _wire_agent_stubs(monkeypatch, tmp_path, profile=profile)
    written: list[dict] = []
    monkeypatch.setattr(
        agent_mod,
        "allocate_run",
        lambda: SimpleNamespace(
            run_id="r",
            artifact_root=tmp_path / "artifacts",
            stream_dir=tmp_path / "stream",
            branches_dir=tmp_path / "branches",
            write_manifest=lambda manifest: written.append(dict(manifest)),
        ),
    )

    await agent_mod._run_agent(None, "hello", agent_name="reviewer", timeout=flag)

    assert written
    assert all(manifest.get("deadline") == expected for manifest in written)


# --idle-timeout: the flag, the profile field, and what the run does with it


def _wire_idle_stubs(monkeypatch, tmp_path: Path, *, profile: AgentProfile | None = None):
    """Like _wire_agent_stubs, but records the idle_timeout keyword ``operate`` sees."""
    import lionhub.serve.cli.agent as agent_mod
    from lionagi import Branch
    from lionagi.service.manager import iModelManager

    captured: list[dict] = []

    async def fake_operate(self, instruction=None, **kw):
        captured.append(kw)
        return "done"

    monkeypatch.setattr(Branch, "operate", fake_operate)
    run_stubs.patch_model_defaults(monkeypatch, agent_mod, iModelManager)
    monkeypatch.setattr(agent_mod, "build_chat_model", lambda *a, **kw: "claude_code/sonnet")

    persistence = WorkerSetup()
    monkeypatch.setattr(agent_mod, "setup_agent_persist", persistence.setup)
    monkeypatch.setattr(agent_mod, "teardown_agent_persist", persistence.teardown)
    run_stubs.patch_run_metadata(monkeypatch, agent_mod)
    run_stubs.patch_run_allocation(monkeypatch, agent_mod, tmp_path)
    if profile is not None:
        monkeypatch.setattr(agent_mod, "load_agent_profile", lambda name: profile)
    return captured


@pytest.mark.asyncio
async def test_idle_timeout_reaches_the_turn(monkeypatch, tmp_path):
    """A flag that parses and is never read would leave the worker's own default
    in force, so the value has to arrive at the call that watches for silence."""
    captured = _wire_idle_stubs(monkeypatch, tmp_path)

    from lionhub.serve.cli.agent import _run_agent

    await _run_agent("claude_code/sonnet", "hello", idle_timeout=90)

    assert captured[0]["idle_timeout"] == 90


@pytest.mark.asyncio
async def test_absent_idle_timeout_is_omitted_so_the_setting_applies(monkeypatch, tmp_path):
    """Passing None explicitly switches the watchdog off; leaving the key out is
    what lets LIONAGI_WORKER_IDLE_TIMEOUT apply."""
    captured = _wire_idle_stubs(monkeypatch, tmp_path)

    from lionhub.serve.cli.agent import _run_agent

    await _run_agent("claude_code/sonnet", "hello")

    assert "idle_timeout" not in captured[0]


@pytest.mark.asyncio
async def test_profile_idle_timeout_used_when_flag_absent(monkeypatch, tmp_path):
    profile = AgentProfile(name="reviewer", model="claude_code/sonnet", idle_timeout=450)
    captured = _wire_idle_stubs(monkeypatch, tmp_path, profile=profile)

    from lionhub.serve.cli.agent import _run_agent

    await _run_agent(None, "hello", agent_name="reviewer")

    assert captured[0]["idle_timeout"] == 450


@pytest.mark.asyncio
async def test_explicit_idle_timeout_beats_profile(monkeypatch, tmp_path):
    profile = AgentProfile(name="reviewer", model="claude_code/sonnet", idle_timeout=450)
    captured = _wire_idle_stubs(monkeypatch, tmp_path, profile=profile)

    from lionhub.serve.cli.agent import _run_agent

    await _run_agent(None, "hello", agent_name="reviewer", idle_timeout=30)

    assert captured[0]["idle_timeout"] == 30
