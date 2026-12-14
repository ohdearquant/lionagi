# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""The deadline interrupts a run only when it withholds required work (ADR-0069 A3)."""

from __future__ import annotations

import asyncio
import json
import time
from uuid import uuid4

import pytest

from lionagi._errors import TimeoutError as LionTimeoutError
from lionagi.operations.node import Operation
from lionagi.protocols.flow_requests import SpawnRequest
from lionhub.agent.casts.emission import TaskAssignment
from lionhub.orchestration.flow import checkpoint
from lionhub.orchestration.job import EXIT_CODE_BY_STATUS
from lionhub.serve.cli.orchestrate import _run_orch_command, flow
from lionhub.state import db as stores
from lionhub.state.reasons import RunReasons
from tests._state_path_fixtures import temp_db_path_without_url as temp_db_path_without_url

from .test_flow_deadline_admission import _cross_deadline
from .test_flow_planner_deadline import _env
from .test_flow_planner_deadline import run_root as run_root
from .test_flow_spawn_recovery import replay as replay
from .test_flow_written_graph import _node, _source


@pytest.mark.parametrize(
    "case",
    [
        "settled",
        "last",
        "play",
        "play_pending",
        "written",
        "synthesis",
        "phase",
        "gate_worker",
        "gate_phase",
        "invoked",
        "failed",
    ],
)
def test_completion_and_required_synthesis(case, run_root, monkeypatch):
    env = _env(run_root)
    run = env.run
    invoke_id = str(uuid4())
    calls, crossed, observed = [], [], {}
    rejected = case in ("gate_worker", "gate_phase")
    written = case == "written"
    graph = _source(run_root, [_node("alpha")]) if written else None
    record = flow.CheckpointWriter.record
    phase = flow._persist_session_phase

    async def setup(**kwargs):
        return env

    async def plan(*args, **kwargs):
        assert graph is None and not calls
        jobs = [TaskAssignment(task="first", assignee="alpha")]
        if case == "play_pending":
            jobs.append(TaskAssignment(task="second", assignee="beta", depends_on=["1"]))
        return jobs

    async def cross(label):
        assert not crossed
        await _cross_deadline(env)
        crossed.append(label)

    async def finish(node):
        name = node._branch.name
        calls.append(name)
        if name == "alpha":
            observed["session_id"] = env._live_persist["session_id"]
            if rejected:
                node.metadata["is_gate"] = True
            if case in ("last", "play", "play_pending", "written", "gate_worker"):
                await cross("worker")
        elif case in ("invoked", "failed"):
            await cross("synthesis")
            if case == "failed":
                raise ValueError("synthesis failed late")
        answer = "answer from " + name
        await node._branch.msgs.a_add_message(assistant_response=answer)
        return {"gate_verdict": "reject"} if rejected and name == "alpha" else answer

    async def save(writer, name, **fields):
        if case in ("settled", "synthesis") and not crossed:
            await cross("save")
        await record(writer, name, **fields)

    async def entering(environment, name):
        await phase(environment, name)
        if case in ("phase", "gate_phase") and name == "synthesizing":
            await cross("setup")

    monkeypatch.setattr(flow, "setup_orchestration", setup)
    monkeypatch.setattr(flow, "available_roles", lambda: ["alpha", "beta", "worker"])
    monkeypatch.setattr(flow, "plan", plan)
    monkeypatch.setattr(flow, "_persist_session_phase", entering)
    monkeypatch.setattr(Operation, "_invoke", finish)
    monkeypatch.setattr(flow.CheckpointWriter, "record", save)

    async def command():
        async with stores.StateDB() as db:
            await db.create_invocation(
                dict(id=invoke_id, skill="flow", status="running", started_at=time.time())
            )
        try:
            return await asyncio.wait_for(
                flow._run_flow(
                    "test/model",
                    "work",
                    invocation_id=invoke_id,
                    graph_source=graph,
                    playbook_name="sample" if case.startswith("play") else None,
                    with_synthesis=rejected
                    or case in ("synthesis", "phase", "invoked", "failed", "written"),
                    no_mcp_config=True,
                    reactive_spec="off",
                    timeout=2,
                ),
                timeout=20,
            )
        except LionTimeoutError:
            observed["timeout"] = True
            raise
        except TimeoutError as exc:
            raise AssertionError("test watchdog expired") from exc
        finally:
            async with stores.StateDB() as db:
                observed["session"] = await db.get_session(observed["session_id"])
                observed["invocation"] = await db.get_invocation(invoke_id)

    result, code = _run_orch_command(
        command(),
        verbose=False,
        extra_handlers=((flow.FlowPlanError, EXIT_CODE_BY_STATUS["failed"]),),
    )
    assert len(crossed) == 1 and env._live_persist is None
    inv = observed["invocation"]
    status = json.loads(run.manifest_path.read_text())["status"]
    assert status == observed["session"]["status"] == inv["status"]
    saved = checkpoint.load_checkpoint(run.checkpoint_path)
    assert saved["session_id"] == observed["session_id"]
    assert saved["version"] == (4 if written else 2)
    assert list(saved["ops"]) == ["alpha"]
    assert saved["ops"]["alpha"]["status"] == "completed"
    if rejected:
        assert saved["ops"]["alpha"]["response"] == {"gate_verdict": "reject"}
        assert observed["session"]["status_reason_code"] == RunReasons.COMPLETED_GATE_REJECTED
        assert inv["status_reason_code"] == RunReasons.COMPLETED_GATE_REJECTED
        skipped = [
            op
            for op in env.builder.get_graph().internal_nodes.values()
            if op.metadata.get("skip_reason_gate_id")
        ]
        assert len(skipped) == 1 and skipped[0].execution.status.value == "skipped"
    else:
        assert saved["ops"]["alpha"]["response"] == "answer from alpha"
    if case == "failed":
        assert calls == ["alpha", "orchestrator"] and not run.synthesis_path.exists()
        assert result is None and code == 1 and status == "failed" and "timeout" not in observed
        return
    if case == "invoked":
        assert calls == ["alpha", "orchestrator"]
        assert run.synthesis_path.read_text() == "answer from orchestrator"
    else:
        assert calls == ["alpha"] and not run.synthesis_path.exists()
    if case in ("synthesis", "phase", "play_pending"):
        assert result is None and code == 124 and observed["timeout"]
        assert status == "timed_out" and inv["status_reason_code"] == RunReasons.TIMED_OUT_DEADLINE
    else:
        assert code == 0 and result[1] == status == "completed" and "timeout" not in observed

    if case == "synthesis":
        env = _env(run_root)
        result, code = _run_orch_command(flow._resume_flow(run.run_id), verbose=False)
        assert code == 0 and result[1] == "completed"
        assert calls == ["alpha", "orchestrator"]
        assert env.run.synthesis_path.read_text() == "answer from orchestrator"
        assert checkpoint.load_checkpoint(run.checkpoint_path) == saved


async def test_restored_work_at_the_deadline(replay, monkeypatch):
    saved = await replay()
    flush = flow.CheckpointWriter.flush

    async def expire(writer):
        await flush(writer)
        replay.expired = True

    monkeypatch.setattr(flow.CheckpointWriter, "flush", expire)
    done = await replay(saved, timed=True)
    assert not replay.calls and not replay.syntheses
    assert set(done["ops"]) == {"alpha", "beta"}


async def test_synthesis_after_a_spawn_is_required_even_without_the_flag(replay, monkeypatch):
    execute = flow._execute_dag

    async def expire(*args, **kwargs):
        result = await execute(*args, **kwargs)
        assert result.n_spawned == 1
        replay.expired = True
        return result

    def request(node):
        if len(replay.calls) == 1:
            return SpawnRequest(instruction="check", assignee="alpha")
        return "done"

    with monkeypatch.context() as patch:
        patch.setattr(flow, "_execute_dag", expire)
        with pytest.raises(LionTimeoutError):
            await replay(timed=True, response=request)
        saved = replay.writes[-1]
        assert saved["spawned"][0]["status"] == "completed" and not replay.syntheses
        with pytest.raises(LionTimeoutError):
            await replay(saved, timed=True)
        assert not replay.calls and not replay.syntheses
    await replay(saved)
    assert not replay.calls and replay.syntheses == 1


async def test_no_result_means_no_required_synthesis(replay, monkeypatch):
    execute = flow._execute_dag

    async def no_output(*args, **kwargs):
        result = await execute(*args, **kwargs)
        result.n_spawned = 1
        result.agent_results.clear()
        replay.expired = True
        return result

    monkeypatch.setattr(flow, "_execute_dag", no_output)
    await replay(timed=True)
    assert not replay.syntheses
