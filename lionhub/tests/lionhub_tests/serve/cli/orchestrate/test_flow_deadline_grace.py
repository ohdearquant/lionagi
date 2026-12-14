# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Real flow runs with an explicit bound on already admitted work."""

from __future__ import annotations

import asyncio
import json
import time
from uuid import uuid4

import pytest

from lionagi._errors import TimeoutError as LionTimeoutError
from lionagi.operations.node import Operation
from lionhub.agent.casts.emission import TaskAssignment
from lionhub.orchestration.flow import checkpoint
from lionhub.serve.cli.orchestrate import _run_orch_command, flow
from lionhub.serve.daemon.services.run_resume import (
    RunResumeCheckpointError,
    _resolve_flow_checkpoint,
)
from lionhub.state import db as stores
from lionhub.state.reasons import RunReasons
from tests._state_path_fixtures import temp_db_path_without_url as temp_db_path_without_url

from .test_flow_planner_deadline import _env
from .test_flow_planner_deadline import run_root as run_root
from .test_flow_written_graph import _node, _source
from .test_flow_written_graph_v2 import _v2_source


@pytest.mark.parametrize(
    ("timeout", "grace"),
    [
        (None, 0),
        (0, 1),
        (-1, 1),
        (True, 1),
        (1, -1),
        (1, float("nan")),
        (1, float("inf")),
        (1, False),
        (1, "0"),
    ],
)
async def test_invalid_grace_refused_before_invocation(monkeypatch, timeout, grace):
    async def unexpected(_):
        pytest.fail("run setup started")

    monkeypatch.setattr(flow, "_validate_flow_invocation", unexpected)
    with pytest.raises(ValueError, match="--deadline-grace"):
        await flow._run_flow(
            "test/model", "work", invocation_id="test", timeout=timeout, deadline_grace=grace
        )


@pytest.mark.parametrize(
    "case",
    [
        "planning_write",
        "planner",
        "retry",
        "setup",
        "first_checkpoint",
        "lost_ack",
        "worker",
        "worker_error",
        "play",
        "written",
        "version5",
        "synthesis",
        "late",
        "result_save",
        "save_error",
        "final_write",
    ],
)
def test_cutoff_once_per_run(run_root, monkeypatch, case):
    env = _env(run_root)
    run = env.run
    identifier = str(uuid4())
    calls, seen, observed = [], [], {}
    graph = None
    if case in ("written", "version5"):
        graph = (_source if case == "written" else _v2_source)(run_root, [_node("alpha")])

    async def setup(**kwargs):
        return env

    async def block():
        observed["sid"] = env._live_persist["session_id"]
        try:
            await asyncio.sleep(8)
        except asyncio.CancelledError:
            observed["cancelled"] = True
            if case == "late":
                return
            raise
        pytest.fail("the run did not request cancellation")

    phase = flow._persist_session_phase
    build = flow._build_dag
    flush = flow.CheckpointWriter.flush
    write = flow.CheckpointWriter._write_locked
    record = flow.CheckpointWriter.record

    async def record_phase(environment, name):
        await phase(environment, name)
        if case == "planning_write" and name == "planning":
            await block()

    async def plan(*args, **kwargs):
        calls.append("planner")
        if case == "retry" and len(calls) == 1:
            return []
        if case in ("planner", "retry"):
            await block()
        plan = [TaskAssignment(task="job", assignee="alpha")]
        if case in ("worker", "worker_error", "save_error"):
            plan.append(TaskAssignment(task="independent", assignee="beta"))
        return plan

    async def prepare(*args, **kwargs):
        if case == "setup":
            await block()
        return await build(*args, **kwargs)

    async def save(writer):
        if case == "first_checkpoint":
            await block()
        await flush(writer)
        if case == "lost_ack":
            await block()

    async def save_result(writer, agent, **fields):
        if case == "result_save" and agent == "alpha":
            await block()
        if case == "save_error" and agent == "beta":
            raise OSError("sibling storage failed")
        return await record(writer, agent, **fields)

    async def publish(writer, **parts):
        if case == "final_write" and parts.get("terminal") is not None:
            raise OSError("storage full")
        return await write(writer, **parts)

    async def finish(node):
        name = node._branch.name
        seen.append(name)
        if case == "worker_error" and name == "beta":
            raise ValueError("known failure")
        if name == "orchestrator" or (
            name == "alpha" and case not in ("synthesis", "result_save") and seen.count(name) == 1
        ):
            await block()
        await node._branch.msgs.a_add_message(assistant_response="reply " + name)
        return "reply " + name

    monkeypatch.setattr(flow, "setup_orchestration", setup)
    monkeypatch.setattr(flow, "_persist_session_phase", record_phase)
    monkeypatch.setattr(flow, "plan", plan)
    monkeypatch.setattr(flow, "_build_dag", prepare)
    monkeypatch.setattr(flow.CheckpointWriter, "flush", save)
    monkeypatch.setattr(flow.CheckpointWriter, "record", save_result)
    monkeypatch.setattr(flow.CheckpointWriter, "_write_locked", publish)
    monkeypatch.setattr(Operation, "_invoke", finish)

    async def command():
        async with stores.StateDB() as db:
            await db.create_invocation(
                dict(id=identifier, skill="flow", status="running", started_at=time.time())
            )
        try:
            await asyncio.wait_for(
                flow._run_flow(
                    "test/model",
                    "work",
                    invocation_id=identifier,
                    graph_source=graph,
                    timeout=1,
                    deadline_grace=0.2,
                    no_mcp_config=True,
                    reactive_spec="off",
                    playbook_name="sample" if case == "play" else None,
                    with_synthesis=case == "synthesis",
                ),
                timeout=12,
            )
        except LionTimeoutError as exc:
            observed["message"] = str(exc)
            raise
        finally:
            async with stores.StateDB() as db:
                observed["invocation"] = await db.get_invocation(identifier)
                observed["session"] = await db.get_session(observed["sid"])

    _, code = _run_orch_command(command(), verbose=False)
    assert observed["cancelled"]
    manifest = run.read_manifest()
    failed = case in ("worker_error", "save_error", "final_write")
    expected = "failed" if failed else "timed_out"
    assert code == (1 if failed else 124)
    assert manifest["status"] == observed["session"]["status"] == expected
    assert observed["invocation"]["status"] == expected
    if not failed:
        assert observed["invocation"]["status_reason_code"] == RunReasons.TIMED_OUT_DEADLINE
    decision = manifest["flow_deadline"]
    assert decision["limit"] == "B" and "external_stop" not in decision
    assert decision["decision_seconds"] >= 1.199
    assert manifest["ended_at"] >= decision["decided_at"]
    assert len(calls) == (0 if graph or case == "planning_write" else 2 if case == "retry" else 1)
    attempts = decision["attempts"]
    if case == "lost_ack":
        assert not seen and run.checkpoint_path.exists()
        assert decision["checkpoint"] == "unconfirmed"
        assert "No resumable checkpoint" in observed["message"]
        with pytest.raises(RunResumeCheckpointError, match="deadline decision"):
            asyncio.run(_resolve_flow_checkpoint(run.run_id))
        return
    if case in ("planning_write", "planner", "retry", "setup", "first_checkpoint"):
        assert not seen and not run.checkpoint_path.exists()
        assert decision["phase"] == ("planner" if case == "retry" else case)
        assert "No resumable checkpoint" in observed["message"]
        if case == "retry":
            assert [(r["attempt"], r["outcome"]) for r in attempts] == [
                (1, "empty"),
                (2, "unknown"),
            ]
        return
    assert decision["phase"] == (case if case in ("synthesis", "result_save") else "worker")
    assert seen.count("alpha") == 1
    saved = checkpoint.load_checkpoint(run.checkpoint_path)
    assert saved["config"]["deadline_grace"] == 0.2
    if case == "final_write":
        assert decision["checkpoint"] == "unconfirmed" and "flow_deadline" not in saved
        with pytest.raises(RunResumeCheckpointError, match="deadline decision"):
            asyncio.run(_resolve_flow_checkpoint(run.run_id))
        return
    assert saved["flow_deadline"] == decision
    assert "resume_hold" not in manifest
    (unknown,) = [r for r in attempts if r["outcome"] == "unknown"]
    assert unknown["limit"] == "B" and unknown["attempt"] == 1
    if case == "synthesis":
        assert seen == ["alpha", "orchestrator"]
        assert saved["ops"]["alpha"]["status"] == "completed"
    elif case == "version5":
        assert saved["version"] == 5 and saved["ops"]["alpha"]["status"] == "started"
    else:
        assert "alpha" not in saved["ops"]
        if case in ("worker", "worker_error"):
            assert saved["ops"]["beta"]["status"] == ("failed" if failed else "completed")
    if case == "result_save":
        assert unknown["kind"] == "save" and not saved["ops"]
    if case == "late":
        warnings = []
        monkeypatch.setattr(flow, "_warn", warnings.append)
        env = _env(run_root)
        result, code = _run_orch_command(flow._resume_flow(run.run_id), verbose=False)
        assert code == 0 and result[1] == "completed"
        assert seen == ["alpha", "alpha"] and calls == ["planner"]
        assert any("repeat external effects" in line for line in warnings)
        resumed = env.run.read_manifest()["flow_deadline"]
        assert resumed["grace"] == 0.2 and resumed["timeout"] == 1
        assert "limit" not in resumed
    if case == "worker":
        assert "repeat external effects" in observed["message"]
        assert asyncio.run(_resolve_flow_checkpoint(run.run_id))[1] == saved
        saved["flow_deadline"]["phase"] = "other"
        run.checkpoint_path.write_text(json.dumps(saved))
        with pytest.raises(checkpoint.FlowResumeError, match="deadline decision"):
            asyncio.run(flow._resume_flow(run.run_id))
