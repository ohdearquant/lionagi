# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""A deadline closes worker admission while already invoked operations settle."""

from __future__ import annotations

import asyncio
import json
import time
from collections import Counter
from uuid import uuid4

import pytest

from lionagi._errors import TimeoutError as LionTimeoutError
from lionagi.operations.node import Operation
from lionagi.protocols.flow_requests import SpawnRequest
from lionagi.session.signal import NodeCancelled, NodeQueued, NodeStarted
from lionhub.agent.casts.emission import TaskAssignment
from lionhub.orchestration.flow import checkpoint
from lionhub.orchestration.job import EXIT_CODE_BY_STATUS
from lionhub.serve.cli.orchestrate import _run_orch_command, flow
from lionhub.state import db as stores
from lionhub.state.reasons import RunReasons
from tests._state_path_fixtures import temp_db_path_without_url as temp_db_path_without_url

from .test_flow_planner_deadline import _env
from .test_flow_planner_deadline import run_root as run_root
from .test_flow_written_graph import _node, _source


async def _cross_deadline(env):
    remaining = env.budget_deadline_epoch - time.time()
    assert remaining > 0
    release = asyncio.Event()
    timer = asyncio.get_running_loop().call_later(remaining + 0.12, release.set)
    try:
        await release.wait()
    finally:
        timer.cancel()
    assert time.time() >= env.budget_deadline_epoch


@pytest.mark.parametrize(
    "case",
    [
        "drain",
        "capacity",
        "written",
        "worker_error",
        "save_error",
        "written_reply",
        "written_save_error",
    ],
)
def test_stop_new_starts_and_settle_the_invoked_call(run_root, monkeypatch, case):
    env = _env(run_root)
    names = ["alpha", "beta", "gamma"]
    invoked, finished, queued, started, cancelled = [], [], [], [], []
    observed = {}
    invoke_id = str(uuid4())
    graph = None
    if case in ("written", "written_reply", "written_save_error"):
        graph = _source(
            run_root, [_node("alpha"), _node("beta", ["alpha"]), _node("gamma", names[:2])]
        )
    for event, target in ((NodeQueued, queued), (NodeStarted, started), (NodeCancelled, cancelled)):
        env.session.observe(event, handler=lambda sig, ctx, dest=target: dest.append(sig.op_id))

    async def setup(**kwargs):
        return env

    async def plan(*args, **kwargs):
        assert graph is None
        return [
            TaskAssignment(task="first", assignee="alpha"),
            TaskAssignment(
                task="second", assignee="beta", depends_on=[] if case == "capacity" else ["1"]
            ),
            TaskAssignment(task="join", assignee="gamma", depends_on=["1", "2"]),
        ]

    async def finish(self):
        name = self._branch.name
        invoked.append(name)
        if len(invoked) == 1:
            observed["session_id"] = env._live_persist["session_id"]
            observed["first"] = str(self.id)
            await _cross_deadline(env)
            if case == "worker_error":
                finished.append(name)
                raise ValueError("worker failed late")
        await self._branch.msgs.a_add_message(assistant_response="saved " + name)
        finished.append(name)
        if case == "written_reply" and name in ("alpha", "beta"):
            return SpawnRequest(instruction="extra", assignee="worker")
        return "saved " + name

    async def failed_write(*args, **kwargs):
        raise OSError("storage full")

    monkeypatch.setattr(flow, "available_roles", lambda: [*names, "worker"])
    monkeypatch.setattr(flow, "setup_orchestration", setup)
    monkeypatch.setattr(flow, "plan", plan)
    monkeypatch.setattr(Operation, "_invoke", finish)
    if case in ("save_error", "written_save_error"):
        monkeypatch.setattr(flow.CheckpointWriter, "record", failed_write)

    async def command():
        async with stores.StateDB() as db:
            await db.create_invocation(
                dict(id=invoke_id, skill="flow", status="running", started_at=time.time())
            )
        try:
            await asyncio.wait_for(
                flow._run_flow(
                    "test/model",
                    "work",
                    invocation_id=invoke_id,
                    **({} if case == "written_reply" else {"reactive_spec": "off"}),
                    graph_source=graph,
                    max_concurrent=1,
                    no_mcp_config=True,
                    timeout=2,
                ),
                timeout=20,
            )
        except LionTimeoutError:
            observed["timeout"] = True
            raise
        except flow.FlowPlanError as exc:
            observed["failure"] = str(exc)
            raise
        except TimeoutError as exc:
            raise AssertionError("test watchdog expired") from exc
        finally:
            async with stores.StateDB() as db:
                observed["session"] = await db.get_session(observed["session_id"])
                observed["invocation"] = await db.get_invocation(invoke_id)

    _, code = _run_orch_command(
        command(),
        verbose=False,
        extra_handlers=((flow.FlowPlanError, EXIT_CODE_BY_STATUS["failed"]),),
    )
    if case == "written_reply":
        assert code == 124 and observed["timeout"], observed
    assert env._live_persist is None
    inv = observed["invocation"]
    session = observed["session"]
    assert (
        inv["status"]
        == json.loads(env.run.manifest_path.read_text())["status"]
        == session["status"]
    )
    assert len(invoked) == 1 and invoked == finished
    (first,) = invoked
    assert first in (names[:2] if case == "capacity" else names[:1])
    assert started == [observed["first"]]
    ids = {str(n.id) for n in env.builder.get_graph().internal_nodes.values()}
    assert Counter(queued) == Counter(ids)
    assert Counter(cancelled) == Counter(ids - set(started))
    saved = checkpoint.load_checkpoint(env.run.checkpoint_path)
    assert saved["session_id"] == observed["session_id"]
    assert [item["agent_id"] for item in saved["plan"]] == names
    assert not saved["spawned"]
    if case in ("worker_error", "save_error", "written_save_error"):
        assert code == 1 and inv["status"] == "failed"
        assert "timeout" not in observed and observed["failure"]
        if case in ("save_error", "written_save_error"):
            assert not saved["ops"]
        else:
            assert saved["ops"][first]["status"] == "failed"
        return

    assert code == 124 and inv["status"] == "timed_out" and observed["timeout"]
    assert inv["status_reason_code"] == RunReasons.TIMED_OUT_DEADLINE
    assert set(saved["ops"]) == {first}
    assert saved["ops"][first]["status"] == "completed"
    if case == "written_reply":
        assert saved["config"]["reactive_spec"] == "off"
        assert len(ids) == len(names)
    else:
        assert saved["ops"][first]["response"] == "saved " + first
    if graph is None:
        assert saved["version"] == 2
        assert {entry["node_id"] for entry in saved["plan"]} == ids
    else:
        assert saved["version"] == 4 and saved["config"]["graph"] == graph.record()
        assert all("node_id" not in entry for entry in saved["plan"])

    resumed = _env(run_root)
    monkeypatch.setattr(flow, "_finalize_flow", lambda *args, **kwargs: "done")
    asyncio.run(
        flow._run_flow_inner(
            "test/model",
            "work",
            env=resumed,
            graph_source=graph,
            reactive_spec="all" if case == "written_reply" else "off",
            max_concurrent=1,
            resume_checkpoint=saved,
            checkpoint_config=saved["config"],
        )
    )
    assert sorted(invoked) == names and finished == invoked and invoked[-1] == "gamma"
    assert set(checkpoint.load_checkpoint(resumed.run.checkpoint_path)["ops"]) == set(names)


@pytest.mark.parametrize("pause", [True, False], ids=["paused", "start-hook"])
async def test_close_admission_while_waiting_to_invoke(run_root, monkeypatch, pause):
    from lionagi.operations.flow import DependencyAwareExecutor

    env = _env(run_root)
    transitions = []
    started = []
    cancelled = []
    env.session.observe(NodeStarted, handler=lambda sig, ctx: started.append(sig.op_id))
    env.session.observe(NodeCancelled, handler=lambda sig, ctx: cancelled.append(sig))
    original = DependencyAwareExecutor._preallocate_all_branches

    async def setup(**kwargs):
        return env

    async def plan(*args, **kwargs):
        return [TaskAssignment(task="wait", assignee="alpha")]

    async def hook(node):
        assert node._branch is not None
        transitions.append("entered")
        await _cross_deadline(env)
        transitions.append("left")

    async def prepare(executor):
        await original(executor)
        if pause:
            executor.pause()
            transitions.append("paused")
        else:
            executor._on_operation_starting = hook

    async def unexpected(node):
        transitions.append("invoked")

    monkeypatch.setattr(flow, "setup_orchestration", setup)
    monkeypatch.setattr(flow, "plan", plan)
    monkeypatch.setattr(DependencyAwareExecutor, "_preallocate_all_branches", prepare)
    monkeypatch.setattr(Operation, "_invoke", unexpected)
    with pytest.raises(LionTimeoutError):
        await asyncio.wait_for(
            flow._run_flow(
                "test/model", "work", no_mcp_config=True, reactive_spec="off", timeout=2
            ),
            timeout=12,
        )
    assert transitions == (["paused"] if pause else ["entered", "left"])
    saved = checkpoint.load_checkpoint(env.run.checkpoint_path)
    assert not started
    assert [sig.op_id for sig in cancelled] == [saved["plan"][0]["node_id"]]
    assert cancelled[0].elapsed == 0
    assert not saved["ops"] and not saved["spawned"]
