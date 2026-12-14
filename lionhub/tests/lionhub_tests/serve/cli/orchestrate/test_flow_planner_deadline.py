# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Planning boundaries and v2 checkpoint identity for flow deadlines."""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from lionagi import Branch
from lionagi._errors import TimeoutError as LionTimeoutError
from lionagi.operations.builder import OperationGraphBuilder
from lionagi.operations.node import Operation
from lionagi.session.signal import NodeStarted
from lionhub.agent.casts.emission import TaskAssignment
from lionhub.orchestration.flow import checkpoint
from lionhub.orchestration.job import EXIT_CODE_BY_STATUS
from lionhub.orchestration.runs import RunDir, register_branch_hook
from lionhub.serve.cli.orchestrate import _run_orch_command, flow
from lionhub.serve.daemon.services.run_resume import (
    RunResumeCheckpointError,
    _resolve_flow_checkpoint,
)
from lionhub.state import db as stores
from lionhub.state.reasons import RunReasons
from tests._checkpoint_test_support import _minimal_real_env
from tests._state_path_fixtures import temp_db_path_without_url as temp_db_path_without_url


@pytest.fixture
def run_root(tmp_path, monkeypatch, temp_db_path_without_url):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LIONAGI_HOME", str(home / ".lionagi"))
    monkeypatch.delenv("LIONAGI_STATE_DB_URL", raising=False)
    monkeypatch.setattr(
        "lionagi.ln._proc.current_pid_markers",
        lambda: {"pid": 1234, "process_identity_mode": "local"},
    )
    monkeypatch.setattr(checkpoint, "RUNS_ROOT", tmp_path)
    monkeypatch.setattr(flow, "available_roles", lambda: ["alpha", "beta"])

    async def build_worker(environment, *, agent_id, **_kwargs):
        branch = Branch(name=agent_id)
        environment.session.include_branches(branch)
        if environment._live_persist is not None:
            register_branch_hook(environment._live_persist, branch)
        return branch, "test/model", None, False

    monkeypatch.setattr(flow, "build_worker_branch", build_worker)
    return tmp_path


def _env(tmp_path):
    run_id = "20260101T000000-" + uuid4().hex[:6]
    state = tmp_path / run_id
    run = RunDir(run_id=run_id, state_root=state, artifact_root=state / "artifacts", cwd=tmp_path)
    run.ensure_state_dirs()
    run.ensure_artifact_root()
    env = _minimal_real_env()
    env.run = run
    env.builder = OperationGraphBuilder()
    env.cwd = str(tmp_path)
    return env


@pytest.mark.parametrize(
    "case",
    [
        "single",
        "timely",
        "before",
        "plan",
        "empty",
        "unknown",
        "retry",
        "invalid",
        "cycle",
        "limit",
        "retry_empty",
        "saved",
        "save_error",
    ],
)
def test_deadline_at_assignment_boundaries(case, run_root, monkeypatch):
    env = _env(run_root)
    run = env.run
    invoke_id = str(uuid4())
    calls, invoked, started, crossed, snapshots = [], [], [], [], []
    observed = {}
    env.session.observe(NodeStarted, handler=lambda sig, _ctx: started.append(sig.name))

    async def cross(label):
        # Only start waiting once the call, phase or write under test has begun.
        remaining = env.budget_deadline_epoch - time.time()
        assert remaining > 0, (label, remaining)
        await asyncio.sleep(remaining + 0.12)
        assert time.time() >= env.budget_deadline_epoch
        crossed.append(label)

    async def setup(**_kwargs):
        return env

    phase_write = flow._persist_session_phase

    async def record_phase(environment, phase, *args, **kwargs):
        await phase_write(environment, phase, *args, **kwargs)
        if phase == "planning":
            observed["session_id"] = environment._live_persist["session_id"]
            if case == "before":
                await cross("pre-planner")

    async def reply(self, **kwargs):
        assert self is env.orc_branch
        calls.append(kwargs["guidance"])
        if case in ("retry", "retry_empty") and len(calls) == 1:
            return SimpleNamespace(assignments=[])
        if case not in ("single", "timely", "saved"):
            await cross("planner")
        if case == "invalid":
            raise ValueError("malformed plan")
        role = "unknown" if case == "unknown" else "alpha"
        result = [
            TaskAssignment(task="task", assignee=role, depends_on=["2"] if case == "cycle" else [])
        ]
        if case in ("cycle", "limit", "plan"):
            result.append(TaskAssignment(task="more", assignee="beta", depends_on=["1"]))
        if case in ("empty", "retry_empty"):
            result.clear()
        return SimpleNamespace(assignments=result)

    async def finish(self):
        invoked.append(self.id)
        await self._branch.msgs.a_add_message(assistant_response="done")
        return "done"

    flush = flow.CheckpointWriter.flush

    async def save(self):
        if case == "save_error":
            raise OSError("plan storage failed")
        await flush(self)
        snapshots.append(checkpoint.load_checkpoint(run.checkpoint_path))
        if case == "saved" and len(snapshots) == 1:
            await cross("saved-plan")

    monkeypatch.setattr(flow, "_persist_session_phase", record_phase)
    monkeypatch.setattr(flow, "setup_orchestration", setup)
    monkeypatch.setattr(Branch, "operate", reply)
    monkeypatch.setattr(Operation, "_invoke", finish)
    monkeypatch.setattr(flow.CheckpointWriter, "flush", save)

    async def command():
        async with stores.StateDB() as db:
            await db.create_invocation(
                dict(id=invoke_id, skill="flow", status="running", started_at=time.time())
            )
        call = flow._run_flow(
            "test/model",
            "work",
            max_concurrent=1,
            no_mcp_config=True,
            invocation_id=invoke_id,
            reactive_spec="off",
            max_ops=1 if case == "limit" else 0,
            timeout=None if case == "single" else 2,
        )
        try:
            return await asyncio.wait_for(call, 20)
        except flow.FlowPlanError as exc:
            observed["error"] = str(exc)
            raise
        except LionTimeoutError as exc:
            observed["timeout"] = str(exc)
            raise
        except TimeoutError as exc:
            raise AssertionError("test watchdog expired") from exc
        finally:
            sid = observed["session_id"]
            async with stores.StateDB() as db:
                observed["session"] = await db.get_session(sid)
                observed["invocation"] = await db.get_invocation(invoke_id)
            try:
                _, observed["resolved"] = await _resolve_flow_checkpoint(sid)
            except RunResumeCheckpointError as exc:
                observed["reason"] = exc.reason

    result, code = _run_orch_command(
        command(),
        verbose=False,
        extra_handlers=((flow.FlowPlanError, EXIT_CODE_BY_STATUS["failed"]),),
    )
    assert env._live_persist is None
    inv = observed["invocation"]
    status = observed["session"]["status"]
    assert inv["status"] == json.loads(run.manifest_path.read_text())["status"] == status
    assert len(calls) == (0 if case == "before" else 2 if case in ("retry", "retry_empty") else 1)
    if len(calls) == 2:
        assert "Return ONLY the assignments list" in calls[1]
    if case in ("single", "timely"):
        assert code == 0 and result[1] == status == "completed"
        assert len(invoked) == 1 and not crossed
        assert observed["resolved"]["ops"]["alpha"]["response"] == "done"
        if case == "single":
            assert "node_id" not in snapshots[0]["plan"][0]
        else:
            assert snapshots[0]["plan"][0]["node_id"] == str(invoked[0])
        return

    assert result is None and not started and not invoked
    assert crossed == [{"before": "pre-planner", "saved": "saved-plan"}.get(case, "planner")]
    errors = {
        "invalid": "malformed plan",
        "limit": "max_tasks=1",
        "cycle": "cycle",
        "retry_empty": "no usable plan",
        "save_error": "plan storage failed",
    }
    if case in errors:
        assert code == 1 and status == "failed" and errors[case] in observed["error"]
        assert "timeout" not in observed and not run.checkpoint_path.exists()
        return
    assert code == 124 and status == "timed_out" and observed["timeout"]
    assert inv["status_reason_code"] == RunReasons.TIMED_OUT_DEADLINE
    if case in ("before", "empty", "unknown"):
        assert not snapshots and not run.checkpoint_path.exists()
        assert "no resumable checkpoint" in observed["timeout"].lower()
        assert observed["reason"] == "no_checkpoint"
        return
    saved = observed["resolved"]
    assert snapshots[0] == saved and saved["version"] == 2
    assert saved["session_id"] == observed["session_id"]
    assert not saved["ops"] and not saved["spawned"]
    plan = saved["plan"]
    assert [row["agent_id"] for row in plan] == (["alpha", "beta"] if case == "plan" else ["alpha"])
    assert len({UUID(row["node_id"]) for row in plan}) == len(plan)
    if case == "plan":
        assert plan[1]["dep_indices"] == [0]


def _checkpoint():
    return {
        "version": 2,
        "prompt": "work",
        "plan": [{"task": "task", "assignee": "alpha", "agent_id": "alpha", "dep_indices": []}],
        "ops": {},
        "config": {"model_spec": "test/model", "no_mcp_config": True, "reactive_spec": "off"},
    }


async def _no_plan(*args, **kwargs):
    pytest.fail("resume called the planner")


@pytest.mark.asyncio
@pytest.mark.parametrize("marked", [False, True], ids=["legacy", "marked"])
async def test_resume_saved_plan(run_root, monkeypatch, marked):
    original = _env(run_root).run
    env = _env(run_root)
    saved = _checkpoint()
    old_id = str(uuid4())
    if marked:
        saved["plan"][0]["node_id"] = old_id
    original.checkpoint_path.write_text(json.dumps(saved))
    invoked = []

    async def setup(**kwargs):
        return env

    async def finish(self):
        invoked.append(str(self.id))
        await self._branch.msgs.a_add_message(assistant_response="resumed")
        return "resumed"

    monkeypatch.setattr(flow, "setup_orchestration", setup)
    monkeypatch.setattr(flow, "plan", _no_plan)
    monkeypatch.setattr(Operation, "_invoke", finish)
    _, status = await flow._resume_flow(original.run_id)
    assert status == "completed" and len(invoked) == 1
    result = checkpoint.load_checkpoint(env.run.checkpoint_path)
    assert result["ops"]["alpha"]["response"] == "resumed"
    if marked:
        assert old_id != result["plan"][0]["node_id"] == invoked[0]
    else:
        assert result["plan"] == saved["plan"]
    assert checkpoint.load_checkpoint(original.checkpoint_path) == saved


@pytest.mark.asyncio
@pytest.mark.parametrize("retry", [False, True], ids=["completed", "retry"])
async def test_resume_refreshes_planned_parent(run_root, monkeypatch, retry):
    saved = _checkpoint()
    parent = str(uuid4())
    child = uuid4()
    saved["plan"][0]["node_id"] = parent
    saved["ops"]["alpha"] = {"status": "failed" if retry else "completed", "response": "planned"}
    saved["spawned"] = [
        {
            "node_id": str(child),
            "operation": "operate",
            "instruction": "follow up",
            "assignee": "alpha",
            "status": "completed",
            "response": "old",
            "parent_id": parent,
            "spawn_id": "spawn-1",
        }
    ]
    invoked = []

    async def finish(self):
        invoked.append(str(self.id))
        await self._branch.msgs.a_add_message(assistant_response="fresh")
        return "fresh"

    async def no_synthesis(*args, **kwargs):
        return None

    monkeypatch.setattr(flow, "plan", _no_plan)
    monkeypatch.setattr(flow, "_synthesize", no_synthesis)
    monkeypatch.setattr(flow, "_finalize_flow", lambda *a, **kw: "done")
    monkeypatch.setattr(Operation, "_invoke", finish)
    for attempt in (1, 2):
        env = _env(run_root)
        before = json.dumps(saved, sort_keys=True)
        await flow._run_flow_inner(
            "test/model",
            "work",
            env=env,
            resume_checkpoint=saved,
            checkpoint_config=saved["config"],
            retry_failed=retry and attempt == 1,
            reactive_spec="all",
        )
        assert json.dumps(saved, sort_keys=True) == before
        saved = checkpoint.load_checkpoint(env.run.checkpoint_path)
        graph = env.builder.get_graph()
        current = saved["plan"][0]["node_id"]
        assert current != parent and UUID(current) in graph.internal_nodes
        if retry:
            assert not saved["spawned"] and child not in graph.internal_nodes
            assert len(invoked) == 1
            if attempt == 1:
                assert invoked == [current]
        else:
            assert not invoked
            assert saved["spawned"][0]["parent_id"] == current
            assert [str(n.id) for n in graph.get_predecessors(graph.internal_nodes[child])] == [
                current
            ]
        parent = current


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["missing", "invalid", "duplicate", "collision", "splice", "unguarded", "unknown", "v1"]
)
async def test_refuse_ambiguous_checkpoint_plan(run_root, monkeypatch, case):
    saved = _checkpoint()
    entry = saved["plan"][0]
    value = str(uuid4())
    entry["node_id"] = value
    if case == "invalid":
        entry["node_id"] = "alpha"
    elif case in ("missing", "duplicate"):
        saved["plan"].append({**entry, "agent_id": "beta", "assignee": "beta"})
        if case == "missing":
            del entry["node_id"]
    elif case == "collision":
        saved["spawned"] = [{"node_id": value}]
    elif case in ("splice", "unguarded"):
        if case == "unguarded":
            del entry["node_id"]
        saved["spawned"] = [{"node_id": str(uuid4()), "escalated_from": value}]
    elif case == "unknown":
        entry["unexpected"] = "metadata"
    else:
        saved["version"] = 1
    monkeypatch.setattr(flow, "plan", _no_plan)
    # Unknown assignment fields still pass through the strict model validation.
    error = ValueError if case in ("unknown", "v1") else flow.FlowResumeError
    with pytest.raises(error):
        await flow._run_flow_inner(
            "test/model", "work", env=_env(run_root), resume_checkpoint=saved, dry_run=True
        )
