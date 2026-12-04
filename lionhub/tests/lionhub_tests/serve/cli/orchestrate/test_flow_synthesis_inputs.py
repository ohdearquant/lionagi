# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Synthesis reads only the output of operations that completed. A failed or skipped
operation is named to it as work not done; with no final operation completed, or when the
executor skips the synthesis node, no synthesis is returned."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from lionhub.agent.casts.emission import TaskAssignment
from lionhub.orchestration.engines import PlanningEngine
from lionhub.serve.cli.orchestrate.flow import (
    _DagState,
    _ExecResult,
    _execute_dag,
    _flow_header_fn,
    _PlanResult,
    _synthesize,
)

from .test_flow_phases import _asyncio_coro, _make_env


def _plan(deps: list[list[int]]) -> tuple[_PlanResult, _DagState]:
    count = len(deps)
    node_ids = [f"op-{i}" for i in range(count)]
    plan = _PlanResult(
        assignments=[TaskAssignment(task=f"part {i}", assignee="researcher") for i in range(count)],
        agent_ids=[f"agent-{i}" for i in range(count)],
        dep_indices=deps,
        pool=[],
        budget_preambles={},
    )
    dag = _DagState(
        node_ids=node_ids,
        known_nodes=set(node_ids),
        deps_by_node={node_ids[i]: [node_ids[j] for j in deps[i]] for i in range(count)},
        reactive=False,
        spawn_roles=None,
        role_base={},
        worker_models=["codex/gpt-5.5"] * count,
    )
    return plan, dag


def _result(index: int, status: str, response: object) -> dict:
    agent = f"agent-{index}"
    return {"id": agent, "agent_id": agent, "name": agent, "response": response, "status": status}


def _recorded_operations(env) -> list[dict]:
    calls: list[dict] = []
    add_operation = env.builder.add_operation

    def recording(op_type, **kwargs):
        calls.append(kwargs)
        return add_operation(op_type, **kwargs)

    env.builder.add_operation = recording
    return calls


async def _run(env, plan, dag, agent_results, run_dag):
    exec_result = _ExecResult(
        agent_results=agent_results,
        n_spawned=0,
        t_exec_elapsed=1.0,
        engine_run=SimpleNamespace(run_dag=run_dag),
        drain_observer_writes=AsyncMock(),
    )
    return await _synthesize(
        env,
        "task",
        plan,
        dag,
        exec_result,
        synthesis_model=None,
        model_spec="codex/gpt-5.5",
    )


@pytest.mark.asyncio
async def test_execute_dag_records_what_each_operation_came_to(tmp_path):
    env = _make_env(tmp_path)
    plan, dag = _plan([[], [], [], []])
    dag_result = {
        "operation_results": {
            "op-0": "the findings",
            "op-1": {"error": "RuntimeError: boom"},
            "op-2": {"skipped": True, "reason_code": "upstream_failed"},
        },
        "failed_operations": ["op-1"],
        "skipped_operations": ["op-2"],
        "spawned_operations": 0,
    }
    engine_run = SimpleNamespace(run_dag=lambda *args, **kwargs: _asyncio_coro(dag_result))

    with patch.object(PlanningEngine, "new_run", return_value=engine_run):
        exec_result = await _execute_dag(env, plan, dag, max_concurrent=1, max_ops=0)

    statuses = {r["id"]: r["status"] for r in exec_result.agent_results}
    assert statuses == {
        "agent-0": "completed",
        "agent-1": "failed",
        "agent-2": "skipped",
        "agent-3": "no_result",
    }


def test_the_flow_header_marks_an_operation_that_did_not_complete():
    row = {"id": "agent-1", "name": "agent-1", "model": "codex/gpt-5.5"}

    assert _flow_header_fn({**row, "status": "completed"}, 0, 1) == [
        "  agent-1 (agent-1)  [codex/gpt-5.5]"
    ]
    assert _flow_header_fn({**row, "status": "failed"}, 0, 1) == [
        "  agent-1 (agent-1)  [failed]  [codex/gpt-5.5]"
    ]


@pytest.mark.asyncio
async def test_synthesis_reads_completed_output_and_names_the_rest_as_not_done(tmp_path):
    env = _make_env(tmp_path)
    calls = _recorded_operations(env)
    # op-0 and op-1 are independent; op-2 depends on op-1, so op-0 and op-2 are the leaves.
    plan, dag = _plan([[], [], [1]])
    agent_results = [
        _result(0, "completed", "the findings"),
        _result(1, "failed", "RuntimeError: boom"),
        _result(2, "skipped", {"skipped": True, "reason_code": "upstream_failed"}),
    ]

    async def run_dag(graph, **kwargs):
        return {"operation_results": {next(iter(graph.internal_nodes)): "the synthesis"}}

    result = await _run(env, plan, dag, agent_results, run_dag)

    assert result is not None
    assert result["response"] == "the synthesis"
    (synthesis,) = calls
    assert synthesis["context"] == ["[agent-0 via agent-0]: the findings"]
    instruction = synthesis["instruction"]
    assert f"ARTIFACT CHAIN: Read ALL files in: {tmp_path / 'agent-0'}." in instruction
    assert str(tmp_path / "agent-1") not in instruction
    assert str(tmp_path / "agent-2") not in instruction
    assert "NOT DONE" in instruction
    assert "agent-1 (failed), agent-2 (skipped)" in instruction
    assert "boom" not in instruction


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("deps", "statuses"),
    [
        ([[], [0]], ["completed", "failed"]),
        ([[], [0]], ["completed", "skipped"]),
        ([[], []], ["failed", "skipped"]),
    ],
    ids=["leaf-failed", "leaf-skipped", "nothing-completed"],
)
async def test_no_synthesis_without_a_completed_final_operation(tmp_path, deps, statuses):
    env = _make_env(tmp_path)
    calls = _recorded_operations(env)
    plan, dag = _plan(deps)
    agent_results = [_result(i, status, f"output {i}") for i, status in enumerate(statuses)]
    run_dag = AsyncMock()

    result = await _run(env, plan, dag, agent_results, run_dag)

    assert result is None
    assert calls == []
    run_dag.assert_not_awaited()


@pytest.mark.asyncio
async def test_no_synthesis_when_the_executor_skips_the_synthesis_node(tmp_path):
    env = _make_env(tmp_path)
    plan, dag = _plan([[]])
    skip_payload = {"skipped": True, "reason_code": "upstream_gate_reject"}

    async def run_dag(graph, **kwargs):
        synth = next(iter(graph.internal_nodes))
        return {"operation_results": {synth: skip_payload}, "skipped_operations": [synth]}

    result = await _run(env, plan, dag, [_result(0, "completed", "output")], run_dag)

    assert result is None
