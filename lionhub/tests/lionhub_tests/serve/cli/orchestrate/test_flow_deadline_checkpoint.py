# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Checkpoint ordering and unlaunched version 5 commands at a flow cutoff."""

from __future__ import annotations

import asyncio
import json
import os
from types import SimpleNamespace

import pytest

from lionagi._errors import TimeoutError as LionTimeoutError
from lionhub.orchestration.flow import command
from lionhub.orchestration.flow.checkpoint import CheckpointWriter, hold_run_lease
from tests._checkpoint_test_support import temp_db_path as temp_db_path

from .test_flow_command_nodes import _env, _run, _source
from .test_flow_command_nodes import approved as approved
from .test_flow_written_graph import runtime as runtime


@pytest.mark.skipif(os.name != "posix", reason="command groups require POSIX")
@pytest.mark.parametrize("grace", [0, 3])
async def test_command_whose_start_crosses_admission_never_launches(
    tmp_path, monkeypatch, runtime, approved, grace
):
    from lionhub.orchestration.flow._deadline import _bounded_flow

    source = _source(tmp_path, approved)
    env, seen = _env(tmp_path, monkeypatch, "withheld")
    env._run_manifest = {}
    workspace = command.make_workspace(tmp_path / "workspace")
    started = CheckpointWriter.started
    transitions = []

    async def suspend(writer, agent, **options):
        execution = await started(writer, agent, **options)
        if agent == "c":
            transitions.append(writer.ops[agent].copy())
            await asyncio.sleep(max(0, run.deadline - asyncio.get_running_loop().time()) + 0.05)
        return execution

    async def launch(*args, **kwargs):
        pytest.fail("withheld command reached the launcher")

    monkeypatch.setattr(CheckpointWriter, "started", suspend)
    monkeypatch.setattr(command, "run_command_node", launch)
    with hold_run_lease(env.run.state_root), pytest.raises(LionTimeoutError):
        async with _bounded_flow(env, 1, grace) as run:
            await _run(env, source, workspace, admission_deadline=run.deadline)
    assert len(transitions) == 1 and transitions[0]["status"] == "started"
    assert list(seen) == ["a"]
    saved = json.loads(env.run.checkpoint_path.read_bytes())
    assert list(saved["ops"]) == ["a"] and saved["ops"]["a"]["status"] == "completed"
    assert env._run_manifest["flow_deadline"]["limit"] == ("B" if grace == 0 else "admission")


@pytest.mark.parametrize("case", ["unissued", "launched", "other_execution", "group"])
async def test_withdrawal_requires_private_launch_ownership_and_current_entry(tmp_path, case):
    from lionhub.orchestration.flow._deadline import _bounded_flow

    prior = dict(
        agent_id="cmd",
        status="failed",
        execution=2,
        inputs={"prior": 1},
        response={"status": "failed", "exit_code": 1},
    )
    env = SimpleNamespace(_run_manifest={})
    writer = CheckpointWriter(
        tmp_path / "checkpoint.json",
        "session",
        "",
        [],
        {"graph": {"version": 2}},
        ops={"cmd": prior},
    )

    async def invoke():
        raise asyncio.CancelledError

    with hold_run_lease(tmp_path), pytest.raises(LionTimeoutError):
        async with _bounded_flow(env, 60, 0) as run:
            writer._deadline = run
            run.writer = writer
            run.commands = {"cmd": "owner"}
            await writer.started("cmd", inputs={"changed": True})
            await writer.record("sibling", status="completed", response="keep")
            if case == "launched":
                with pytest.raises(asyncio.CancelledError):
                    await run.invoke(SimpleNamespace(id="owner", invoke=invoke))
            if case == "other_execution":
                writer.ops["cmd"]["execution"] += 1
            if case == "group":
                await writer.record_group("cmd", {"pgid": 123})
            run.expire()
    saved = json.loads(writer.path.read_bytes())
    assert saved["ops"]["sibling"]["response"] == "keep"
    if case == "unissued":
        assert saved["ops"]["cmd"] == prior
    else:
        assert saved["ops"]["cmd"]["status"] == "started"
        assert "group_gone" not in saved["ops"]["cmd"]
    if case in ("other_execution", "group"):
        assert saved["flow_deadline"]["uncertain_starts"] == ["owner"]
    frozen = writer.path.read_bytes()
    with pytest.raises(asyncio.CancelledError):
        await writer.record("cmd", status="completed", response="late")
    assert writer.path.read_bytes() == frozen


@pytest.mark.parametrize("replaced", [False, True])
async def test_blocked_publication_checks_the_clock_at_replacement(tmp_path, monkeypatch, replaced):
    from lionhub.orchestration.flow import _deadline, checkpoint

    writer = CheckpointWriter(tmp_path / "checkpoint.json", "session", "", [], {})
    env = SimpleNamespace(_run_manifest={})
    now = [1.0]
    monkeypatch.setattr(_deadline, "_current_time", lambda: now[0])
    with pytest.raises(LionTimeoutError):
        async with _deadline._bounded_flow(env, 10, 0) as run:
            writer._deadline = run
            run.writer = writer
            await writer.flush()
            if replaced:
                replace = os.replace

                def lost_ack(*args, **kwargs):
                    replace(*args, **kwargs)
                    now[0] = run.cutoff

                monkeypatch.setattr(checkpoint.os, "replace", lost_ack)
            else:
                assemble = writer._snapshot

                def blocked(**parts):
                    now[0] = run.cutoff
                    return assemble(**parts)

                monkeypatch.setattr(writer, "_snapshot", blocked)
            await writer.record("a", status="completed", response="answer")

    saved = json.loads(writer.path.read_bytes())
    result = env._run_manifest["flow_deadline"]
    assert result["limit"] == "B"
    if replaced:
        assert result["checkpoint"] == "unconfirmed" and "flow_deadline" not in saved
    else:
        assert "a" not in saved["ops"]
        assert result["checkpoint"] == "confirmed" and saved["flow_deadline"] == result
