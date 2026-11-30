"""Profile MCP containment survives checkpointing a failed reactive spawn."""

import json
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from lionagi import Branch, iModel
from lionagi._errors import CLIInputRefusedError
from lionagi.operations.builder import OperationGraphBuilder
from lionagi.protocols.types import EventStatus
from lionhub.agent.casts.emission import TaskAssignment
from lionhub.orchestration.flow.checkpoint import CheckpointWriter
from lionhub.serve.cli.orchestrate import flow


@pytest.mark.asyncio
async def test_checkpoint_records_profile_mcp_disable_only_when_set(tmp_path):
    writer = CheckpointWriter(tmp_path / "checkpoint.json", "session", "prompt", [], {})
    await writer.record_spawned(
        "restricted", status="failed", response=None, profile_mcp_disabled=True
    )
    await writer.record_spawned("legacy", status="failed", response=None)
    assert writer.spawned[0]["profile_mcp_disabled"] is True
    assert "profile_mcp_disabled" not in writer.spawned[1]
    assert json.loads(writer.path.read_text())["spawned"] == writer.spawned


@pytest.mark.asyncio
@pytest.mark.parametrize("restricted", [True, False])
@pytest.mark.parametrize("assigned", [True, False])
async def test_failed_spawn_resume_restores_profile_mcp_containment(
    tmp_path, monkeypatch, restricted, assigned
):
    builder = OperationGraphBuilder()
    role = Branch(name="worker", chat_model=iModel(provider="claude_code", model="sonnet"))
    parent_id = builder.add_operation("operate", branch=role, instruction="do it")
    branches = []
    env = SimpleNamespace(
        builder=builder,
        orc_branch=role,
        session=SimpleNamespace(include_branches=branches.append),
        mcp_config_explicit=False,
        mcp_launch_dir=None,
    )
    dag = flow._DagState(
        node_ids=[parent_id],
        known_nodes={parent_id},
        deps_by_node={},
        reactive=True,
        spawn_roles=None,
        role_base={"worker": role},
        worker_models=[],
    )
    plan = flow._PlanResult(
        assignments=[TaskAssignment(task="do it", assignee="worker")],
        agent_ids=["worker"],
        dep_indices=[[]],
        pool=[],
        budget_preambles={},
    )
    child_id = str(uuid4())
    writer = CheckpointWriter(tmp_path / "checkpoint.json", "session", "prompt", [], {})
    await writer.record_spawned(
        child_id,
        status="failed",
        response=None,
        operation="operate",
        assignee="worker" if assigned else None,
        instruction="follow up",
        parent_id=str(parent_id),
        spawn_id="spawn-1",
        profile_mcp_disabled=restricted,
    )
    [entry] = json.loads(writer.path.read_text())["spawned"]
    assert ("profile_mcp_disabled" in entry) is restricted
    handed = []
    real_hand_off = flow._hand_mcp_servers

    def record_hand_off(model, servers, **kw):
        handed.append((servers, kw["exclusive"]))
        real_hand_off(model, servers, **kw)

    monkeypatch.setattr(flow, "_hand_mcp_servers", record_hand_off)
    if restricted:
        env.mcp_config_explicit = True
        with pytest.raises(CLIInputRefusedError) as refused:
            flow._reconstruct_spawned_nodes(
                env, plan, dag, {"worker": {"status": "completed"}}, [entry], retry_failed=True
            )
        assert not branches
        assert not handed
        assert (
            str(refused.value)
            == "resume refused: The profile mcp: none choice cannot be combined with --mcp-config."
        )
        env.mcp_config_explicit = False
    flow._reconstruct_spawned_nodes(
        env, plan, dag, {"worker": {"status": "completed"}}, [entry], retry_failed=True
    )
    node = builder.get_graph().internal_nodes[UUID(child_id)]
    assert node.execution.status == EventStatus.PENDING
    if restricted:
        assert handed == [({}, True)]
        assert len(branches) == 1
        assert node.branch_id == branches[0].id
        assert branches[0].metadata["mcp_launch"] == {
            "mcp_config": None,
            "no_mcp_config": True,
            "no_mcp_config_source": "profile",
            "launch_dir": str(Path.cwd().resolve()),
        }
        assert node.metadata["profile_mcp_disabled"] is True
        assert branches[0].chat_model.endpoint.config.kwargs["mcp_servers"] == {}
        assert branches[0].chat_model.endpoint.config.kwargs["strict_mcp_config"] is True
    else:
        assert handed == []
        assert branches == []
        assert node.branch_id == (role.id if assigned else None)
        assert "profile_mcp_disabled" not in node.metadata


@pytest.mark.parametrize("assigned", [False, True])
def test_failed_spawn_resume_contains_a_clone_without_dropping_role_grants(monkeypatch, assigned):
    hooked = []
    monkeypatch.setattr(
        flow, "register_branch_hook", lambda ctx, branch: hooked.append((ctx, branch))
    )
    persisting = {"session_id": "run"}
    orchestrator = Branch(
        name="coordinator",
        chat_model=iModel(provider="codex", model="gpt-5.5", account_connectors=["github"]),
    )
    role = Branch(
        name="specialist",
        chat_model=iModel(provider="codex", model="gpt-5.5", account_connectors=["gmail"]),
    )
    original_kwargs = dict(orchestrator.chat_model.endpoint.config.kwargs)
    role_kwargs = dict(role.chat_model.endpoint.config.kwargs)
    builder = OperationGraphBuilder()
    parent_id = builder.add_operation("operate", branch=role, instruction="do it")
    branches = []
    env = SimpleNamespace(
        builder=builder,
        orc_branch=orchestrator,
        session=SimpleNamespace(include_branches=branches.append),
        mcp_config_explicit=False,
        mcp_launch_dir=None,
        _live_persist=persisting,
    )
    dag = flow._DagState(
        node_ids=[parent_id],
        known_nodes={parent_id},
        deps_by_node={},
        reactive=True,
        spawn_roles=None,
        role_base={"specialist": role},
        worker_models=[],
    )
    plan = flow._PlanResult(
        assignments=[TaskAssignment(task="do it", assignee="specialist")],
        agent_ids=["specialist"],
        dep_indices=[[]],
        pool=[],
        budget_preambles={},
    )
    child_id = str(uuid4())
    entry = {
        "node_id": child_id,
        "status": "failed",
        "operation": "operate",
        "assignee": "specialist" if assigned else None,
        "instruction": "follow up",
        "parent_id": str(parent_id),
        "spawn_id": "spawn-2",
        "profile_mcp_disabled": True,
    }

    flow._reconstruct_spawned_nodes(
        env, plan, dag, {"specialist": {"status": "completed"}}, [entry], retry_failed=True
    )

    node = builder.get_graph().internal_nodes[UUID(child_id)]
    retried = branches[0]
    kwargs = retried.chat_model.endpoint.config.kwargs
    assert orchestrator.chat_model.endpoint.config.kwargs == original_kwargs
    # The executor skips a node that already has a branch, so the copy is
    # registered with the run's persistence here.
    assert hooked == [(persisting, retried)]
    if assigned:
        assert node.branch_id == retried.id
        assert role.chat_model.endpoint.config.kwargs == role_kwargs
        assert kwargs["account_connectors"] == ["gmail"]
        assert "contain_account_integrations" not in kwargs
    else:
        assert "account_connectors" not in kwargs
        assert kwargs["contain_account_integrations"] is True


@pytest.mark.parametrize(
    ("status", "retry_failed"), [("failed", True), ("failed", False), ("completed", True)]
)
def test_retried_spawn_with_no_role_runs_on_a_copy_without_the_connector_grant(
    monkeypatch, status, retry_failed
):
    hooked = []
    monkeypatch.setattr(
        flow, "register_branch_hook", lambda ctx, branch: hooked.append((ctx, branch))
    )
    persisting = {"session_id": "run"}
    orchestrator = Branch(
        name="coordinator",
        chat_model=iModel(provider="codex", model="gpt-5.5", account_connectors=["github"]),
    )
    original_kwargs = dict(orchestrator.chat_model.endpoint.config.kwargs)
    builder = OperationGraphBuilder()
    parent_id = builder.add_operation("operate", branch=orchestrator, instruction="do it")
    branches = []
    env = SimpleNamespace(
        builder=builder,
        orc_branch=orchestrator,
        session=SimpleNamespace(include_branches=branches.append),
        mcp_config_explicit=False,
        mcp_launch_dir=None,
        _live_persist=persisting,
    )
    dag = flow._DagState(
        node_ids=[parent_id],
        known_nodes={parent_id},
        deps_by_node={},
        reactive=True,
        spawn_roles=None,
        role_base={},
        worker_models=[],
    )
    plan = flow._PlanResult(
        assignments=[TaskAssignment(task="do it", assignee="coordinator")],
        agent_ids=["coordinator"],
        dep_indices=[[]],
        pool=[],
        budget_preambles={},
    )
    child_id = str(uuid4())
    entry = {
        "node_id": child_id,
        "status": status,
        "operation": "operate",
        "assignee": None,
        "instruction": "follow up",
        "parent_id": str(parent_id),
        "spawn_id": "spawn-3",
    }

    flow._reconstruct_spawned_nodes(
        env, plan, dag, {"coordinator": {"status": "completed"}}, [entry], retry_failed=retry_failed
    )

    node = builder.get_graph().internal_nodes[UUID(child_id)]
    assert orchestrator.chat_model.endpoint.config.kwargs == original_kwargs
    if status == "completed" or not retry_failed:
        # A node that does not run again needs no branch of its own.
        assert branches == []
        assert hooked == []
        assert node.branch_id is None
        return
    assert node.execution.status == EventStatus.PENDING
    assert len(branches) == 1
    assert node.branch_id == branches[0].id
    assert hooked == [(persisting, branches[0])]
    kwargs = branches[0].chat_model.endpoint.config.kwargs
    assert "account_connectors" not in kwargs
    assert kwargs["contain_account_integrations"] is True
