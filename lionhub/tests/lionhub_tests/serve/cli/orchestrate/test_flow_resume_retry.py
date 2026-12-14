# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""A flow retry must preserve the reconstructed graph through the next resume."""

from uuid import uuid4

import pytest

from lionagi import Branch, Session
from lionagi.operations.builder import OperationGraphBuilder
from lionagi.operations.node import Operation
from lionagi.protocols.types import EventStatus
from lionhub.orchestration.engines.engine import EngineRun
from lionhub.orchestration.flow.checkpoint import load_checkpoint
from lionhub.orchestration.runs import RunDir
from lionhub.serve.cli.orchestrate import flow
from lionhub.serve.cli.orchestrate._orchestration import OrchestrationEnv


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "superseded,replace_child",
    [(False, False), (True, False), (True, True)],
    ids=["control", "child", "replacement"],
)
async def test_retry_then_resume_spawned_parent(tmp_path, monkeypatch, superseded, replace_child):
    monkeypatch.chdir(tmp_path)
    parent, sibling, child = uuid4(), uuid4(), uuid4()

    def spawn(node_id, ordinal, *, status="completed", source=None):
        return {
            "node_id": str(node_id),
            "status": status,
            "response": "old-" + str(ordinal),
            "operation": "operate",
            "assignee": "worker",
            "instruction": "follow up",
            "parent_id": str(source) if source else None,
            "spawn_id": f"spawn-{ordinal}",
            "context": None,
        }

    rows = [spawn(parent, 1, status="failed"), spawn(sibling, 3)]
    if superseded:
        # Leave an ordinal gap so counting the entries cannot give the next name.
        rows.append(spawn(child, 9, source=parent))
    config = {"model_spec": "test/model"}
    cp = {
        "version": 2,
        "prompt": "work",
        "plan": [{"task": "task", "assignee": "worker", "agent_id": "worker", "dep_indices": []}],
        "ops": {"worker": {"status": "completed", "response": "planned"}},
        "spawned": rows,
        "config": config,
    }
    invoked, graphs, first_writes, capacities, starts = [], [], [], [], []

    async def never_plan(*args, **kwargs):
        pytest.fail("a resume called the planner")

    async def worker(environment, *, agent_id, **kwargs):
        branch = Branch(name=agent_id)
        environment.session.include_branches(branch)
        return branch, "test/model", None, False

    async def no_synthesis(*args, **kwargs):
        return None

    async def finish(self):
        invoked.append(self.id)
        if replace_child and self.id == parent:
            return flow.SpawnRequest(
                instruction="replacement", assignee="worker", independent=False
            )
        await self._branch.msgs.a_add_message(assistant_response="fresh")
        return "fresh"

    build = flow.role_node_builder

    def record_start(*args, **kwargs):
        starts.append(kwargs["start"])
        return build(*args, **kwargs)

    def by_id(checkpoint):
        return {row["spawn_id"]: row for row in checkpoint["spawned"]}

    run_dag = EngineRun.run_dag

    async def inspect(self, graph, **kwargs):
        first_writes.append(by_id(load_checkpoint(run.checkpoint_path)))
        capacities.append(kwargs["max_spawn"])
        graphs.append(
            {
                key: graph.internal_nodes[key].execution.status
                for key in (parent, sibling, child)
                if key in graph.internal_nodes
            }
        )
        return await run_dag(self, graph, **kwargs)

    monkeypatch.setattr(flow, "plan", never_plan)
    monkeypatch.setattr(flow, "available_roles", lambda: ["worker"])
    monkeypatch.setattr(flow, "build_worker_branch", worker)
    monkeypatch.setattr(flow, "_synthesize", no_synthesis)
    monkeypatch.setattr(flow, "_finalize_flow", lambda *a, **kw: "done")
    monkeypatch.setattr(flow, "role_node_builder", record_start)
    monkeypatch.setattr(Operation, "_invoke", finish)
    monkeypatch.setattr(EngineRun, "run_dag", inspect)
    for attempt in (1, 2):
        state = tmp_path / str(attempt)
        run = RunDir(
            run_id="run-" + str(attempt),
            state_root=state,
            artifact_root=state / "artifacts",
            cwd=tmp_path,
        )
        run.ensure_state_dirs()
        run.ensure_artifact_root()
        leader = Branch(name="orchestrator")
        env = OrchestrationEnv(
            run=run,
            session=Session(default_branch=leader),
            orc_branch=leader,
            builder=OperationGraphBuilder(),
            orc_profile=None,
            orc_profile_name=None,
            default_model_spec="claude",
            bare=True,
            effort=None,
            theme=None,
            yolo=False,
            bypass=False,
            verbose=False,
            fast=False,
            cwd=str(tmp_path),
        )
        await flow._run_flow_inner(
            "test/model",
            "work",
            env=env,
            max_ops=6,
            max_concurrent=1,
            checkpoint_config=config,
            resume_checkpoint=cp,
            retry_failed=attempt == 1,
            reactive_spec="all",
        )
        cp = load_checkpoint(run.checkpoint_path)
        saved = by_id(cp)
        assert cp["version"] == 2 and "node_id" not in cp["plan"][0]
        assert saved["spawn-1"]["status"] == "completed"
        assert saved["spawn-3"]["response"] == "old-3"
        assert graphs[-1][sibling] == EventStatus.COMPLETED
        if replace_child:
            replacement = saved["spawn-10"]
            assert replacement["parent_id"] == str(parent)
            assert replacement["status"] == "completed" and replacement["response"] == "fresh"
            assert len(invoked) == 2 and invoked[0] == parent and invoked[1] != child
            assert replacement["node_id"] == str(invoked[1])
        else:
            assert saved["spawn-1"]["response"] == "fresh"
            assert invoked == [parent]
        if attempt == 1:
            assert graphs[-1][parent] == EventStatus.PENDING
            assert child not in graphs[-1]
            assert capacities[0] == 5 - len(rows)
            assert starts[0] == (10 if superseded else 4)
            first_result = saved
        else:
            assert graphs[-1][parent] == EventStatus.COMPLETED
    assert child not in graphs[1], "second resume restored a child superseded during retry"
    expected = {"spawn-1", "spawn-3"}
    assert set(first_writes[0]) == expected
    if replace_child:
        expected.add("spawn-10")
    for snapshot in [first_result, first_writes[1], saved]:
        assert set(snapshot) == expected
    # The retry reserves all incoming rows, including spawn-9. The next
    # resume counts the retained rows and any replacement, with no spawn-9.
    assert capacities[1] == (2 if replace_child else 3)
    assert starts[1] == (11 if replace_child else 4)
