# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""A version 2 written graph through the flow command (ADR-0069 Amendment 6).

Each node's start is on disk before the node runs and its end before any node that needs it
starts, under a new execution number each time it runs; a node runs only when every node it
needs completed; each node's own model, effort and workload come first and are recorded as
asked for, resolved and sent; and a run or a resume holds the run's execution lease.
"""

from __future__ import annotations

import asyncio
import json
import os
import stat
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import lionhub.orchestration.flow.checkpoint as checkpoint_mod
from lionagi.session.branch import Branch
from lionhub.orchestration.engines import EngineRun
from lionhub.orchestration.flow.checkpoint import (
    RESPONSE_SHA256_KEY,
    CheckpointWriter,
    FlowResumeError,
    RunLeaseHeldError,
    hold_run_lease,
)
from lionhub.orchestration.flow.checkpoint_version import (
    GRAPH_CHECKPOINT_VERSION,
    GRAPH_V2_CHECKPOINT_VERSION,
)
from lionhub.orchestration.flow.graph import GRAPH_SOURCES_DIRNAME, load_graph, write_graph_copy
from lionhub.serve.cli.orchestrate import flow as flow_module
from lionhub.serve.cli.orchestrate.flow import _run_flow_inner
from tests._checkpoint_test_support import temp_db_path as temp_db_path

from .test_flow_written_graph import _engine_env, _source
from .test_flow_written_graph import runtime as runtime  # noqa: F401 -- fixture


def _node(node_id: str, needs: list[str] | None = None, **extra) -> dict:
    return {
        "id": node_id,
        "agent": "worker",
        "prompt": f"do {node_id}",
        "needs": needs or [],
        **extra,
    }


def _v2_source(tmp_path: Path, nodes: list[dict], name: str = "graph.json"):
    path = tmp_path / name
    path.write_text(json.dumps({"version": 2, "nodes": nodes}))
    return load_graph(str(path))


def _record_writes(monkeypatch, events: list) -> None:
    """Log each checkpoint write, as each op's (status, execution) once it is on disk."""
    real_write = CheckpointWriter._write_locked

    async def write(self, **parts):
        await real_write(self, **parts)
        events.append(
            ("write", {key: (op["status"], op.get("execution")) for key, op in self.ops.items()})
        )

    monkeypatch.setattr(CheckpointWriter, "_write_locked", write)


def _record_runs(monkeypatch, events: list) -> None:
    inner = Branch.operate

    async def operate(self, **kwargs):
        events.append(("run", self.name))
        return await inner(self, **kwargs)

    monkeypatch.setattr(Branch, "operate", operate)


def _first(events: list, predicate) -> int:
    return next(i for i, event in enumerate(events) if predicate(event))


def _written(agent: str, state: tuple) -> object:
    return lambda event: event[0] == "write" and event[1].get(agent) == state


async def _run(env, source, **kwargs):
    return await _run_flow_inner(
        "codex/gpt-5.5",
        "",
        env=env,
        reactive_spec="off",
        graph_source=source,
        checkpoint_config={"graph": source.record(), "with_synthesis": False},
        **kwargs,
    )


@pytest.mark.asyncio
async def test_each_start_is_written_before_the_node_runs_and_each_end_before_its_dependent(
    tmp_path, monkeypatch, runtime
):
    env, _, _ = _engine_env(tmp_path, monkeypatch)
    env.run.checkpoint_path = tmp_path / "checkpoint.json"
    events: list = []
    _record_writes(monkeypatch, events)
    _record_runs(monkeypatch, events)
    source = _v2_source(tmp_path, [_node("a"), _node("b", ["a"])])

    await _run(env, source)

    a_started = _first(events, _written("a", ("started", 1)))
    a_ran = events.index(("run", "a"))
    a_ended = _first(events, _written("a", ("completed", 1)))
    b_started = _first(events, _written("b", ("started", 1)))
    b_ran = events.index(("run", "b"))
    assert a_started < a_ran < a_ended < b_started < b_ran
    # Each transition is one write: a node's end is written by the end hook alone. The
    # run's last write adds the digests of the response files it wrote and moves no node.
    assert [state for kind, state in events if kind == "write" and state] == [
        {"a": ("started", 1)},
        {"a": ("completed", 1)},
        {"a": ("completed", 1), "b": ("started", 1)},
        {"a": ("completed", 1), "b": ("completed", 1)},
        {"a": ("completed", 1), "b": ("completed", 1)},
    ]
    checkpoint = json.loads(env.run.checkpoint_path.read_text())
    assert all(op[RESPONSE_SHA256_KEY] for op in checkpoint["ops"].values())
    assert checkpoint["version"] == GRAPH_V2_CHECKPOINT_VERSION == 5
    assert {key: (op["status"], op["execution"]) for key, op in checkpoint["ops"].items()} == {
        "a": ("completed", 1),
        "b": ("completed", 1),
    }


@pytest.mark.asyncio
async def test_a_failed_need_skips_the_node_and_both_outcomes_are_recorded(
    tmp_path, monkeypatch, runtime
):
    env, seen, flow_result = _engine_env(tmp_path, monkeypatch, fail="a")
    env.run.checkpoint_path = tmp_path / "checkpoint.json"
    source = _v2_source(tmp_path, [_node("a"), _node("b", ["a"]), _node("c")])

    await _run(env, source)

    assert set(seen) == {"a", "c"}, "the node that needs a failed node ran"
    ops = json.loads(env.run.checkpoint_path.read_text())["ops"]
    assert {key: op["status"] for key, op in ops.items()} == {
        "a": "failed",
        "b": "skipped",
        "c": "completed",
    }
    assert ops["a"]["execution"] == ops["c"]["execution"] == 1
    assert "execution" not in ops["b"], "a node that never started has no execution"
    assert ops["b"]["response"]["reason_code"] == "upstream_failed"
    a_node = list(env.builder.get_graph().internal_nodes)[0]
    assert [origin["id"] for origin in ops["b"]["response"]["failed_operations"]] == [
        str(a_node.id)
    ]
    assert a_node.id in set(flow_result["failed_operations"])


@pytest.mark.asyncio
async def test_a_node_the_executor_failed_after_it_completed_is_recorded_failed(
    tmp_path, monkeypatch, runtime
):
    from lionagi.operations.flow import DependencyAwareExecutor

    env, _, _ = _engine_env(tmp_path, monkeypatch)
    env.run.checkpoint_path = tmp_path / "checkpoint.json"
    emit = DependencyAwareExecutor._emit_terminal_once

    def emit_failing_a(self, operation, branch_name, outcome, *args, **kwargs):
        # An error after the node's own call returned leaves it completed and failed.
        if outcome == "completed" and branch_name == "a":
            raise RuntimeError("a's result could not be handled")
        return emit(self, operation, branch_name, outcome, *args, **kwargs)

    monkeypatch.setattr(DependencyAwareExecutor, "_emit_terminal_once", emit_failing_a)
    source = _v2_source(tmp_path, [_node("a"), _node("c")])

    await _run(env, source)

    ops = json.loads(env.run.checkpoint_path.read_text())["ops"]
    assert {key: (op["status"], op["execution"]) for key, op in ops.items()} == {
        "a": ("failed", 1),
        "c": ("completed", 1),
    }


@pytest.mark.asyncio
async def test_two_ends_written_at_once_are_both_recorded(tmp_path, monkeypatch):
    source = _v2_source(tmp_path, [_node("a"), _node("b")])
    writer = CheckpointWriter(
        path=tmp_path / "checkpoint.json",
        session_id="s",
        prompt="",
        plan=[],
        config={"graph": source.record()},
    )
    assert [await writer.started("a"), await writer.started("b")] == [1, 1]
    real_write = CheckpointWriter._write_locked
    in_write: list[int] = []

    async def write(self, **parts):
        # Yield inside the write, so the other end is waiting on the writer lock when it lands.
        in_write.append(len(in_write))
        await asyncio.sleep(0)
        await real_write(self, **parts)

    monkeypatch.setattr(CheckpointWriter, "_write_locked", write)

    await asyncio.gather(
        writer.record("a", status="completed", response="a out"),
        writer.record("b", status="failed", response="b err"),
    )

    assert len(in_write) == 2
    ops = json.loads(writer.path.read_text())["ops"]
    assert {key: (op["status"], op["execution"], op["response"]) for key, op in ops.items()} == {
        "a": ("completed", 1, "a out"),
        "b": ("failed", 1, "b err"),
    }


def _fail_write(monkeypatch, agent: str, status: str) -> None:
    """Make the checkpoint write that would record *agent* as *status* raise."""
    real_write = CheckpointWriter._write_locked

    async def write(self, **parts):
        if (parts.get("ops") or {}).get(agent, {}).get("status") == status:
            raise OSError(f"no space left to record {agent} {status}")
        await real_write(self, **parts)

    monkeypatch.setattr(CheckpointWriter, "_write_locked", write)


@pytest.mark.asyncio
async def test_a_failed_start_write_stops_the_flow_before_the_node_runs(
    tmp_path, monkeypatch, runtime
):
    env, seen, _ = _engine_env(tmp_path, monkeypatch)
    env.run.checkpoint_path = tmp_path / "checkpoint.json"
    _fail_write(monkeypatch, "a", "started")
    source = _v2_source(tmp_path, [_node("a"), _node("b", ["a"])])

    with pytest.raises(OSError, match="no space left to record a started"):
        await _run(env, source)

    assert list(seen) == [], "a node ran after its start failed to reach the disk"
    assert json.loads(env.run.checkpoint_path.read_text())["ops"] == {}


@pytest.mark.asyncio
async def test_a_failed_end_write_stops_the_flow_before_any_dependent_starts(
    tmp_path, monkeypatch, runtime
):
    env, seen, _ = _engine_env(tmp_path, monkeypatch)
    env.run.checkpoint_path = tmp_path / "checkpoint.json"
    _fail_write(monkeypatch, "a", "completed")
    source = _v2_source(tmp_path, [_node("a"), _node("b", ["a"])])

    with pytest.raises(OSError, match="no space left to record a completed"):
        await _run(env, source)

    assert list(seen) == ["a"], "the node that needs a started after a's end failed to be written"
    ops = json.loads(env.run.checkpoint_path.read_text())["ops"]
    # A resume finds a started and runs it again.
    assert {key: (op["status"], op["execution"]) for key, op in ops.items()} == {
        "a": ("started", 1)
    }


@pytest.mark.asyncio
async def test_a_write_that_fails_leaves_the_writer_as_it_was(tmp_path):
    source = _v2_source(tmp_path, [_node("a"), _node("b")])
    writer = CheckpointWriter(
        path=tmp_path / "checkpoint.json",
        session_id="s",
        prompt="",
        plan=[],
        config={"graph": source.record()},
        flow_context={"k": 0},
    )
    await writer.started("a", settings={"model": "m"})
    await writer.record_spawned("s1", status="completed", response="s1 out", flow_context={"k": 1})
    on_disk = writer.path.read_text()
    nan = float("nan")  # refused at the write, after the new state is built

    with pytest.raises(ValueError):
        await writer.started("b", settings={"model": nan})
    with pytest.raises(ValueError):
        await writer.started("a", settings={"model": nan})
    with pytest.raises(ValueError):
        await writer.record("a", status="completed", response=nan)
    with pytest.raises(ValueError):
        await writer.record("a", status="completed", response="a out", flow_context={"k": nan})
    with pytest.raises(ValueError):
        await writer.record_spawned("s1", status="failed", response=nan)
    with pytest.raises(ValueError):
        await writer.record_spawned("s2", status="completed", response=nan)

    assert writer.path.read_text() == on_disk
    assert writer.ops == {
        "a": {
            "agent_id": "a",
            "status": "started",
            "response": None,
            "execution": 1,
            "settings": {"model": "m"},
        }
    }
    assert [(entry["node_id"], entry["status"]) for entry in writer.spawned] == [
        ("s1", "completed")
    ]
    assert writer.flow_context == {"k": 1}
    # The next write that succeeds carries none of the failed ones.
    assert await writer.started("a") == 2
    ops = json.loads(writer.path.read_text())["ops"]
    assert {key: (op["status"], op["execution"]) for key, op in ops.items()} == {
        "a": ("started", 2)
    }


@pytest.mark.asyncio
async def test_a_resume_reruns_a_node_found_started_under_a_new_execution_number(
    tmp_path, monkeypatch, runtime
):
    source = _v2_source(tmp_path, [_node("a"), _node("b", ["a"])])
    with monkeypatch.context() as first:
        env, _, _ = _engine_env(tmp_path, first)
        env.run.checkpoint_path = tmp_path / "first.json"
        await _run(env, source)
    checkpoint = json.loads(env.run.checkpoint_path.read_text())
    # What a process killed while b ran leaves: b's start on disk and no end.
    checkpoint["ops"]["b"] = {
        "agent_id": "b",
        "status": "started",
        "response": None,
        "execution": 1,
    }

    resumed, seen, _ = _engine_env(tmp_path, monkeypatch)
    resumed.run.checkpoint_path = tmp_path / "resumed.json"
    await _run(resumed, source, resume_checkpoint=checkpoint)

    assert list(seen) == ["b"], "the completed node ran again, or the started one did not"
    ops = json.loads(resumed.run.checkpoint_path.read_text())["ops"]
    assert (ops["a"]["status"], ops["a"]["execution"]) == ("completed", 1)
    assert (ops["b"]["status"], ops["b"]["execution"]) == ("completed", 2)


@pytest.mark.asyncio
async def test_a_cancelled_node_stays_started_and_a_resume_reruns_it(
    tmp_path, monkeypatch, runtime
):
    source = _v2_source(tmp_path, [_node("a"), _node("b", ["a"])])
    with monkeypatch.context() as first:
        env, _, _ = _engine_env(tmp_path, first)
        running = asyncio.Event()

        async def hang(self, **kwargs):
            running.set()
            await asyncio.Event().wait()

        first.setattr(Branch, "operate", hang)
        env.run.checkpoint_path = tmp_path / "first.json"
        run = asyncio.ensure_future(_run(env, source))
        await running.wait()
        run.cancel()  # the run is cancelled while a runs
        with pytest.raises(asyncio.CancelledError):
            await run
    checkpoint = json.loads(env.run.checkpoint_path.read_text())
    # The cancellation is raised past the end hook, so the start is the last word on a.
    assert {key: (op["status"], op.get("execution")) for key, op in checkpoint["ops"].items()} == {
        "a": ("started", 1)
    }, checkpoint["ops"]

    resumed, seen, _ = _engine_env(tmp_path, monkeypatch)
    resumed.run.checkpoint_path = tmp_path / "resumed.json"
    await _run(resumed, source, resume_checkpoint=checkpoint)

    assert list(seen) == ["a", "b"]
    ops = json.loads(resumed.run.checkpoint_path.read_text())["ops"]
    assert (ops["a"]["status"], ops["a"]["execution"]) == ("completed", 2)
    assert (ops["b"]["status"], ops["b"]["execution"]) == ("completed", 1)


@pytest.mark.asyncio
async def test_a_node_whose_call_ends_cancelled_stays_started_and_a_resume_reruns_it(
    tmp_path, monkeypatch, runtime
):
    from lionagi.operations.node import Operation
    from lionagi.protocols.types import EventStatus

    source = _v2_source(tmp_path, [_node("a"), _node("b", ["a"]), _node("c")])
    with monkeypatch.context() as first:
        env, seen, _ = _engine_env(tmp_path, first)
        invoke = Operation.invoke

        async def cancel_a(self):
            # a's call ends cancelled and returns, rather than raising its cancellation.
            if self._branch.name == "a":
                self.execution.status = EventStatus.CANCELLED
                return
            await invoke(self)

        first.setattr(Operation, "invoke", cancel_a)
        env.run.checkpoint_path = tmp_path / "first.json"
        await _run(env, source)
    assert list(seen) == ["c"], "a ran, or b ran after a was cancelled"
    checkpoint = json.loads(env.run.checkpoint_path.read_text())
    assert {key: (op["status"], op.get("execution")) for key, op in checkpoint["ops"].items()} == {
        "a": ("started", 1),
        "b": ("skipped", None),
        "c": ("completed", 1),
    }, checkpoint["ops"]

    resumed, seen, _ = _engine_env(tmp_path, monkeypatch)
    resumed.run.checkpoint_path = tmp_path / "resumed.json"
    await _run(resumed, source, resume_checkpoint=checkpoint)

    assert sorted(seen) == ["a", "b"]
    ops = json.loads(resumed.run.checkpoint_path.read_text())["ops"]
    assert {key: (op["status"], op.get("execution")) for key, op in ops.items()} == {
        "a": ("completed", 2),
        "b": ("completed", 1),
        "c": ("completed", 1),
    }


@pytest.mark.asyncio
async def test_a_resume_refuses_a_planned_node_setting_of_the_wrong_shape(
    tmp_path, monkeypatch, runtime
):
    source = _v2_source(tmp_path, [_node("a")])
    with monkeypatch.context() as first:
        env, _, _ = _engine_env(tmp_path, first)
        env.run.checkpoint_path = tmp_path / "first.json"
        await _run(env, source)
    checkpoint = json.loads(env.run.checkpoint_path.read_text())
    checkpoint["plan"][0]["node"] = {"tools": "all"}

    resumed, seen, _ = _engine_env(tmp_path, monkeypatch)
    resumed.run.checkpoint_path = tmp_path / "resumed.json"
    with pytest.raises(FlowResumeError, match="invalid planned-node setting"):
        await _run(resumed, source, resume_checkpoint=checkpoint)
    assert seen == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [2, None], ids=["version-2", "no-version"])
async def test_only_a_version_2_run_takes_all_success_needs_and_no_shared_context(
    tmp_path, monkeypatch, runtime, version
):
    env, _, _ = _engine_env(tmp_path, monkeypatch)
    env.run.checkpoint_path = tmp_path / "checkpoint.json"
    calls: list[dict] = []
    traced = EngineRun.run_dag

    async def run_dag(self, graph, **kwargs):
        calls.append(kwargs)
        return await traced(self, graph, **kwargs)

    monkeypatch.setattr(EngineRun, "run_dag", run_dag)
    nodes = [_node("a"), _node("b", ["a"])]
    source = _v2_source(tmp_path, nodes) if version == 2 else _source(tmp_path, nodes)

    await _run(env, source)

    (kwargs,) = calls
    v2_options = (
        "needs_all_success",
        "merge_response_context",
        "on_operation_starting",
        "on_operation_ended",
    )
    checkpoint = json.loads(env.run.checkpoint_path.read_text())
    if version == 2:
        assert kwargs["needs_all_success"] is True
        assert kwargs["merge_response_context"] is False
        assert checkpoint["version"] == 5
    else:
        assert not set(v2_options) & set(kwargs)
        assert checkpoint["version"] == GRAPH_CHECKPOINT_VERSION == 4
        assert all("execution" not in op for op in checkpoint["ops"].values())
        assert all("node" not in entry for entry in checkpoint["plan"])


@pytest.mark.asyncio
async def test_each_nodes_settings_reach_its_worker_and_the_checkpoint(tmp_path, monkeypatch):
    asked: dict[str, dict] = {}

    async def build_worker(env, *, agent_id, node_settings=None, **kwargs):
        asked[agent_id] = node_settings
        env.worker_settings[agent_id] = {"model": {"requested": (node_settings or {}).get("model")}}
        branch = Branch(name=agent_id)
        env.session.include_branches(branch)
        return branch, "fake/model", None, False

    env, _, _ = _engine_env(tmp_path, monkeypatch)
    monkeypatch.setattr(flow_module, "build_worker_branch", build_worker)
    env.worker_settings = {}
    env.run.checkpoint_path = tmp_path / "checkpoint.json"
    source = _v2_source(
        tmp_path,
        [_node("a", model="claude_code/opus", effort="low", workload="light"), _node("b", ["a"])],
    )

    await _run(env, source)

    assert asked == {
        "a": {"model": "claude_code/opus", "effort": "low", "workload": "light"},
        "b": None,
    }
    checkpoint = json.loads(env.run.checkpoint_path.read_text())
    plan = {entry["agent_id"]: entry for entry in checkpoint["plan"]}
    assert plan["a"]["node"] == asked["a"]
    assert plan["b"]["node"] == {}
    assert plan["a"]["settings"] == {"model": {"requested": "claude_code/opus"}}
    assert checkpoint["ops"]["a"]["settings"] == plan["a"]["settings"]
    assert checkpoint["ops"]["b"]["settings"] == {"model": {"requested": None}}


@pytest.mark.asyncio
async def test_what_the_real_worker_build_records_is_what_the_checkpoint_holds(
    tmp_path, monkeypatch
):
    from lionhub.orchestration.spawn import AgentProfile

    profile = AgentProfile(
        name="worker",
        model="claude_code/sonnet",
        system_prompt="profile-authored prompt",
        raw_body="profile-authored prompt",
    )
    monkeypatch.setattr(
        "lionhub.serve.cli.orchestrate._orchestration.load_agent_profile", lambda _name: profile
    )

    async def no_planner(*args, **kwargs):
        raise AssertionError("a written graph called the planner")

    monkeypatch.setattr(flow_module, "plan", no_planner)
    monkeypatch.setattr(flow_module, "finalize_orchestration", MagicMock())
    env, seen, _ = _engine_env(tmp_path, monkeypatch)
    env.worker_settings = {}
    env.run.checkpoint_path = tmp_path / "checkpoint.json"
    source = _v2_source(
        tmp_path, [_node("a", model="claude_code/opus", effort="low", workload="light")]
    )

    await _run(env, source)

    assert list(seen) == ["a"]
    checkpoint = json.loads(env.run.checkpoint_path.read_text())
    settings = checkpoint["plan"][0]["settings"]
    assert checkpoint["ops"]["a"]["settings"] == settings
    assert (settings["model"]["resolved"], settings["model"]["layer"]) == (
        "claude_code/opus",
        "node",
    )
    assert settings["model"]["sent"].endswith("/opus")
    assert (settings["effort"]["resolved"], settings["effort"]["layer"]) == ("low", "node")
    assert settings["workload"] == {
        "requested": "light",
        "resolved": "light",
        "layer": "node",
        "sent": "light",
    }


def _l17_env(tmp_path):
    from .test_role_config import _worker_env

    env = _worker_env(tmp_path, None, effort="medium")
    env.worker_settings = {}
    return env


@pytest.mark.asyncio
async def test_two_nodes_with_different_model_and_effort_send_different_values(
    tmp_path, monkeypatch
):
    """L17: each node's own model and effort reach the request, ahead of the run's worker
    routing and effort and of the profile, and the record shows what each sent."""
    from lionhub.orchestration.spawn import AgentProfile
    from lionhub.serve.cli.orchestrate._orchestration import build_worker_branch

    profile = AgentProfile(
        name="worker",
        model="claude_code/sonnet",
        effort="high",
        system_prompt="profile-authored prompt",
        raw_body="profile-authored prompt",
    )
    monkeypatch.setattr(
        "lionhub.serve.cli.orchestrate._orchestration.load_agent_profile", lambda _name: profile
    )
    env = _l17_env(tmp_path)

    first, *_ = await build_worker_branch(
        env,
        agent_id="a",
        role="worker",
        model_override="claude_code/haiku",
        explicit_name="a",
        node_settings={"model": "claude_code/opus", "effort": "low", "workload": "light"},
    )
    second, *_ = await build_worker_branch(
        env,
        agent_id="b",
        role="worker",
        model_override="claude_code/haiku",
        explicit_name="b",
        node_settings={"model": "claude_code/sonnet-xhigh"},
    )

    sent = {
        name: branch.chat_model.endpoint.config.kwargs
        for name, branch in (("a", first), ("b", second))
    }
    assert (sent["a"]["model"], sent["b"]["model"]) == ("opus", "sonnet")
    assert sent["a"]["effort"] != sent["b"]["effort"]
    assert sent["a"]["workload"] == "light"
    assert "workload" not in sent["b"], "the default class is not put on the request"

    a, b = env.worker_settings["a"], env.worker_settings["b"]
    assert a["model"]["requested"] == a["model"]["resolved"] == "claude_code/opus"
    assert a["model"]["layer"] == "node"
    assert a["model"]["sent"].endswith("/opus")
    assert (a["effort"]["requested"], a["effort"]["resolved"]) == ("low", "low")
    assert a["effort"]["layer"] == "node"
    assert a["effort"]["sent"] == sent["a"]["effort"]
    assert a["workload"] == {
        "requested": "light",
        "resolved": "light",
        "layer": "node",
        "sent": "light",
    }
    assert b["model"]["layer"] == "node"
    # The suffix on the node's model is the node's effort, ahead of the run's effort.
    assert (b["effort"]["requested"], b["effort"]["resolved"]) == (None, "xhigh")
    assert b["effort"]["layer"] == "node model"
    assert b["effort"]["sent"] == sent["b"]["effort"]
    assert b["workload"] == {
        "requested": None,
        "resolved": "heavy",
        "layer": "default",
        "sent": "heavy",
    }


@pytest.mark.asyncio
async def test_a_node_that_lowers_a_heavy_profile_builds_a_light_request(tmp_path, monkeypatch):
    from lionhub.orchestration.spawn import AgentProfile
    from lionhub.serve.cli.orchestrate._orchestration import build_worker_branch

    profile = AgentProfile(
        name="worker",
        model="claude_code/sonnet",
        workload="heavy",
        system_prompt="profile-authored prompt",
        raw_body="profile-authored prompt",
    )
    monkeypatch.setattr(
        "lionhub.serve.cli.orchestrate._orchestration.load_agent_profile", lambda _name: profile
    )
    env = _l17_env(tmp_path)

    branch, *_ = await build_worker_branch(
        env,
        agent_id="a",
        role="worker",
        model_override=None,
        explicit_name="a",
        node_settings={"workload": "light"},
    )

    kwargs = branch.chat_model.endpoint.config.kwargs
    assert kwargs["workload"] == "light"
    # The admission class is lowered; the sandbox stays the profile's.
    assert kwargs["confinement"] == "heavy"
    assert env.worker_settings["a"]["workload"] == {
        "requested": "light",
        "resolved": "light",
        "layer": "node",
        "sent": "light",
    }
    # Recorded as the workload is: a profile at the default class gives the default layer.
    assert env.worker_settings["a"]["confinement"] == {
        "requested": None,
        "resolved": "heavy",
        "layer": "default",
        "sent": "heavy",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model", ["claude_code/sonnet", "codex/gpt-5.4", "gemini-cli/gemini-2.5-flash"]
)
async def test_a_node_that_raises_a_light_profile_moves_only_its_admission_class(
    tmp_path, monkeypatch, model
):
    from lionhub.orchestration.spawn import AgentProfile
    from lionhub.serve.cli.orchestrate._orchestration import build_worker_branch

    profile = AgentProfile(
        name="worker",
        model=model,
        workload="light",
        system_prompt="profile-authored prompt",
        raw_body="profile-authored prompt",
    )
    monkeypatch.setattr(
        "lionhub.serve.cli.orchestrate._orchestration.load_agent_profile", lambda _name: profile
    )
    env = _l17_env(tmp_path)

    branch, *_ = await build_worker_branch(
        env,
        agent_id="a",
        role="worker",
        model_override=None,
        explicit_name="a",
        node_settings={"model": model, "workload": "heavy"},
    )

    kwargs = branch.chat_model.endpoint.config.kwargs
    assert kwargs.get("workload", "heavy") == "heavy"
    assert kwargs["confinement"] == "light"
    assert env.worker_settings["a"]["workload"]["sent"] == "heavy"
    assert env.worker_settings["a"]["confinement"] == {
        "requested": None,
        "resolved": "light",
        "layer": "profile",
        "sent": "light",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("workload", ["light", "heavy"])
async def test_a_node_at_its_profiles_class_sends_no_confinement(tmp_path, monkeypatch, workload):
    from lionhub.orchestration.spawn import AgentProfile
    from lionhub.serve.cli.orchestrate._orchestration import build_worker_branch

    profile = AgentProfile(
        name="worker",
        model="claude_code/sonnet",
        workload=workload,
        system_prompt="profile-authored prompt",
        raw_body="profile-authored prompt",
    )
    monkeypatch.setattr(
        "lionhub.serve.cli.orchestrate._orchestration.load_agent_profile", lambda _name: profile
    )
    env = _l17_env(tmp_path)

    branch, *_ = await build_worker_branch(
        env,
        agent_id="a",
        role="worker",
        model_override=None,
        explicit_name="a",
        node_settings={},
    )

    assert "confinement" not in branch.chat_model.endpoint.config.kwargs
    assert env.worker_settings["a"]["confinement"]["sent"] == workload


@pytest.mark.asyncio
async def test_a_profile_without_a_model_is_recorded_as_the_role_name_it_ran_on(
    tmp_path, monkeypatch
):
    from lionhub.orchestration.spawn import AgentProfile
    from lionhub.serve.cli.orchestrate._orchestration import build_worker_branch

    profile = AgentProfile(
        name="worker",
        model=None,
        system_prompt="profile-authored prompt",
        raw_body="profile-authored prompt",
    )
    monkeypatch.setattr(
        "lionhub.serve.cli.orchestrate._orchestration.load_agent_profile", lambda _name: profile
    )
    env = _l17_env(tmp_path)

    await build_worker_branch(env, agent_id="a", role="worker", explicit_name="a")

    model = env.worker_settings["a"]["model"]
    assert (model["resolved"], model["layer"]) == (
        "worker",
        "profile (no effective model; role name used as spec)",
    )


@pytest.mark.asyncio
async def test_a_worker_with_no_node_settings_records_the_layer_that_gave_each(
    tmp_path, monkeypatch
):
    from lionhub.orchestration.spawn import AgentProfile
    from lionhub.serve.cli.orchestrate._orchestration import build_worker_branch

    profile = AgentProfile(
        name="worker",
        model="claude_code/sonnet",
        effort="high",
        workload="light",
        system_prompt="profile-authored prompt",
        raw_body="profile-authored prompt",
    )
    monkeypatch.setattr(
        "lionhub.serve.cli.orchestrate._orchestration.load_agent_profile", lambda _name: profile
    )
    env = _l17_env(tmp_path)

    await build_worker_branch(
        env, agent_id="a", role="worker", model_override="claude_code/haiku", explicit_name="a"
    )

    record = env.worker_settings["a"]
    assert {key: value["layer"] for key, value in record.items()} == {
        "model": "worker override",
        "effort": "orchestration override",
        "workload": "profile",
        "confinement": "profile",
    }
    assert {key: value["requested"] for key, value in record.items()} == dict.fromkeys(
        ("model", "effort", "workload", "confinement")
    )
    assert record["model"]["resolved"] == "claude_code/haiku"
    assert record["effort"]["resolved"] == "medium"


@pytest.mark.asyncio
async def test_each_nodes_availability_at_submit_is_kept_in_its_plan_entry(
    tmp_path, monkeypatch, runtime
):
    """H7: an answer given at submit is recorded with the node, and a resume keeps it."""
    unknown = {"model": "sonnet", "availability": "unknown", "reason": "no list to read"}
    source = replace(
        _v2_source(tmp_path, [_node("a"), _node("b", ["a"])]), availability={"a": unknown}
    )
    with monkeypatch.context() as first:
        env, _, _ = _engine_env(tmp_path, first)
        env.run.checkpoint_path = tmp_path / "first.json"
        await _run(env, source)
    checkpoint = json.loads(env.run.checkpoint_path.read_text())
    plan = {entry["agent_id"]: entry for entry in checkpoint["plan"]}
    assert plan["a"]["availability"] == unknown
    assert "availability" not in plan["b"]

    checkpoint["ops"]["b"] = {
        "agent_id": "b",
        "status": "started",
        "response": None,
        "execution": 1,
    }
    resumed, seen, _ = _engine_env(tmp_path, monkeypatch)
    resumed.run.checkpoint_path = tmp_path / "resumed.json"
    await _run(resumed, replace(source, availability={}), resume_checkpoint=checkpoint)

    assert list(seen) == ["b"]
    resumed_plan = json.loads(resumed.run.checkpoint_path.read_text())["plan"]
    assert resumed_plan[0]["availability"] == unknown


@pytest.mark.asyncio
async def test_a_resume_keeps_the_settings_a_completed_node_ran_with(
    tmp_path, monkeypatch, runtime
):
    """H7: a node the resume restores as completed keeps the settings its own run recorded,
    and a node that runs again records the settings it runs with now."""
    building = ["first run"]

    async def build_worker(env, *, agent_id, **kwargs):
        env.worker_settings[agent_id] = {"model": {"layer": building[0]}}
        branch = Branch(name=agent_id)
        env.session.include_branches(branch)
        return branch, "fake/model", None, False

    monkeypatch.setattr(flow_module, "build_worker_branch", build_worker)
    source = _v2_source(tmp_path, [_node("a"), _node("b", ["a"])])
    with monkeypatch.context() as first:
        env, _, _ = _engine_env(tmp_path, first)
        env.worker_settings = {}
        env.run.checkpoint_path = tmp_path / "first.json"
        await _run(env, source)
    checkpoint = json.loads(env.run.checkpoint_path.read_text())
    checkpoint["ops"]["b"] = {
        "agent_id": "b",
        "status": "started",
        "response": None,
        "execution": 1,
    }

    building[0] = "resume"
    resumed, seen, _ = _engine_env(tmp_path, monkeypatch)
    resumed.worker_settings = {}
    resumed.run.checkpoint_path = tmp_path / "resumed.json"
    await _run(resumed, source, resume_checkpoint=checkpoint)

    assert list(seen) == ["b"]
    resumed_plan = {
        entry["agent_id"]: entry
        for entry in json.loads(resumed.run.checkpoint_path.read_text())["plan"]
    }
    assert resumed_plan["a"]["settings"] == {"model": {"layer": "first run"}}
    assert resumed_plan["b"]["settings"] == {"model": {"layer": "resume"}}


def test_a_second_holder_of_a_run_lease_is_refused(tmp_path):
    with hold_run_lease(tmp_path):
        with pytest.raises(RunLeaseHeldError, match="is running in another process"):
            with hold_run_lease(tmp_path):
                pass
    with hold_run_lease(tmp_path):
        pass


def test_a_killed_holder_leaves_its_run_lease_free_at_once(tmp_path):
    script = (
        "import sys, time\n"
        "from pathlib import Path\n"
        "from lionhub.orchestration.flow.checkpoint import hold_run_lease\n"
        "with hold_run_lease(Path(sys.argv[1])):\n"
        "    print('held', flush=True)\n"
        "    time.sleep(600)\n"
    )
    holder = subprocess.Popen(
        [sys.executable, "-c", script, str(tmp_path)],
        stdout=subprocess.PIPE,
        env=dict(os.environ),
    )
    try:
        assert holder.stdout.readline().strip() == b"held"
        with pytest.raises(RunLeaseHeldError):
            with hold_run_lease(tmp_path):
                pass
    finally:
        holder.kill()
        holder.wait(timeout=30)
        holder.stdout.close()

    # Nothing is cleared by hand: the operating system released it with the process.
    with hold_run_lease(tmp_path):
        pass


def test_a_link_at_the_lease_path_is_refused_never_followed(tmp_path):
    target = tmp_path / "elsewhere"
    target.write_text("")
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / checkpoint_mod.RUN_LEASE_FILENAME).symlink_to(target)

    with pytest.raises(FlowResumeError, match="Cannot take the execution lease"):
        with hold_run_lease(run_dir):
            pass


_RUN_ID = "written-graph-v2-run"


def _v5_run(tmp_path: Path, source) -> Path:
    run_dir = tmp_path / "runs" / _RUN_ID
    run_dir.mkdir(parents=True)
    write_graph_copy(run_dir, source)
    checkpoint = {
        "version": 5,
        "session_id": "prior-session",
        "prompt": "",
        "plan": [],
        "flow_context": {},
        "ops": {},
        "spawned": [],
        "config": {"graph": source.record(), "no_mcp_config": True, "mcp_config": None},
    }
    (run_dir / "checkpoint.json").write_text(json.dumps(checkpoint))
    return run_dir


@pytest.mark.asyncio
async def test_a_resume_is_refused_while_the_runs_lease_is_held(tmp_path, monkeypatch):
    source = _v2_source(tmp_path, [_node("a")])
    run_dir = _v5_run(tmp_path, source)
    monkeypatch.setattr(checkpoint_mod, "RUNS_ROOT", tmp_path / "runs")
    leases: list[bool] = []

    async def resumed(**kwargs):
        # The resume holds the lease of the run it resumes while it runs.
        try:
            with hold_run_lease(run_dir):
                leases.append(False)
        except RunLeaseHeldError:
            leases.append(True)
        return "ok", "completed"

    monkeypatch.setattr(flow_module, "_run_flow", resumed)

    with hold_run_lease(run_dir):
        with pytest.raises(RunLeaseHeldError):
            await flow_module._resume_flow(_RUN_ID)
    assert leases == []

    await flow_module._resume_flow(_RUN_ID)
    assert leases == [True]
    with hold_run_lease(run_dir):
        pass


@pytest.mark.asyncio
async def test_a_resume_reads_the_copy_and_refuses_one_edited_after_submit(tmp_path, monkeypatch):
    source = _v2_source(tmp_path, [_node("a"), _node("b", ["a"])])
    run_dir = _v5_run(tmp_path, source)
    monkeypatch.setattr(checkpoint_mod, "RUNS_ROOT", tmp_path / "runs")
    resumed = AsyncMock(return_value=("ok", "completed"))
    monkeypatch.setattr(flow_module, "_run_flow", resumed)

    # An edited original changes nothing: the resume reads the run's copy.
    Path(source.path).write_text(json.dumps({"version": 2, "nodes": [_node("z")]}))
    await flow_module._resume_flow(_RUN_ID)
    replayed = resumed.call_args.kwargs["graph_source"]
    assert replayed.sha256 == source.sha256
    assert [node.id for node in replayed.nodes] == ["a", "b"]

    # An edited copy refuses the resume.
    (copy,) = (run_dir / GRAPH_SOURCES_DIRNAME).iterdir()
    copy.write_text(json.dumps({"version": 2, "nodes": [_node("other")]}))
    resumed.reset_mock()
    with pytest.raises(FlowResumeError, match="Cannot resume this written-graph run"):
        await flow_module._resume_flow(_RUN_ID)
    resumed.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [2, None], ids=["version-2", "no-version"])
async def test_a_run_holds_its_own_lease_only_for_a_version_2_graph(
    temp_db_path: Path, tmp_path: Path, version
):
    from .test_flow_checkpoint_resume import _env_for_run_flow

    env = _env_for_run_flow(tmp_path)
    state_root = tmp_path / "state"
    state_root.mkdir()
    env.run.state_root = state_root
    nodes = [_node("a")]
    source = _v2_source(tmp_path, nodes) if version == 2 else _source(tmp_path, nodes)
    held: list[bool] = []

    async def inner(*args, **kwargs):
        try:
            with hold_run_lease(state_root):
                held.append(False)
        except RunLeaseHeldError:
            held.append(True)
        return "ok"

    with (
        patch.object(flow_module, "setup_orchestration", AsyncMock(return_value=env)),
        patch.object(flow_module, "_run_flow_inner", inner),
        patch.object(flow_module, "start_live_persist", AsyncMock()),
        patch.object(flow_module, "stop_live_persist", AsyncMock()),
    ):
        await flow_module._run_flow("claude", "", reactive_spec="off", graph_source=source)

    assert held == [version == 2]
    # Released when the run returned.
    with hold_run_lease(state_root):
        pass


@pytest.mark.asyncio
async def test_a_version_5_write_syncs_the_file_and_its_directory(tmp_path, monkeypatch):
    source = _v2_source(tmp_path, [_node("a")])
    events: list[tuple[str, int]] = []
    real_fsync, real_replace = os.fsync, os.replace

    def fsync(fd):
        info = os.fstat(fd)
        events.append(("sync dir" if stat.S_ISDIR(info.st_mode) else "sync file", info.st_ino))
        real_fsync(fd)

    def fake_replace(src, dst):
        real_replace(src, dst)
        events.append(("replace", os.stat(dst).st_ino))

    monkeypatch.setattr(checkpoint_mod.os, "fsync", fsync)
    monkeypatch.setattr(checkpoint_mod.os, "replace", fake_replace)
    v5 = CheckpointWriter(
        path=tmp_path / "v5" / "checkpoint.json",
        session_id="s",
        prompt="",
        plan=[],
        config={"graph": source.record()},
    )
    v2 = CheckpointWriter(
        path=tmp_path / "v2" / "checkpoint.json", session_id="s", prompt="", plan=[], config={}
    )

    await v2.flush()
    assert [kind for kind, _ in events] == ["replace"], "a version 2 write syncs nothing"
    events.clear()
    assert await v5.started("a") == 1
    directory = os.stat(v5.path.parent).st_ino
    # The new file is synced before it replaces the old one, then the directory holding it.
    written = os.stat(v5.path).st_ino
    assert events == [("sync file", written), ("replace", written), ("sync dir", directory)]
    assert json.loads(v5.path.read_text())["ops"]["a"]["status"] == "started"
    events.clear()
    await v5.record("a", status="completed", response="done")
    written = os.stat(v5.path).st_ino
    assert events == [("sync file", written), ("replace", written), ("sync dir", directory)]
    assert json.loads(v5.path.read_text())["ops"]["a"]["execution"] == 1
    assert await v5.started("a") == 2
