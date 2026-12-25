# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Recover withheld reactive assignments and their branch and dependency constraints."""

from __future__ import annotations

import asyncio
import copy
import json
import time
from importlib import import_module
from types import SimpleNamespace
from uuid import UUID, uuid4

import anyio
import pytest

from lionagi._errors import TimeoutError as LionTimeoutError
from lionagi.operations.node import Operation
from lionagi.protocols.flow_requests import EscalationRequest, SpawnRequest
from lionhub.agent.casts.emission import TaskAssignment
from lionhub.orchestration.flow import checkpoint
from lionhub.serve.cli.orchestrate import flow
from tests._state_path_fixtures import temp_db_path_without_url as temp_db_path_without_url

from .test_flow_planner_deadline import _checkpoint, _env
from .test_flow_planner_deadline import run_root as run_root

core = import_module("lionagi.operations.flow")


def _pair():
    saved = _checkpoint()
    saved["config"]["reactive_spec"] = "all"
    saved["plan"].append(
        {
            "task": "read",
            "assignee": "beta",
            "agent_id": "beta",
            "depends_on": ["1"],
            "dep_indices": [0],
        }
    )
    return saved


@pytest.fixture
def replay(run_root, monkeypatch):
    snapshot = checkpoint.CheckpointWriter._write_locked
    engine = core.ReactiveExecutor.execute
    phase = flow._persist_session_phase

    async def observe(writer, *args, **kwargs):
        await snapshot(writer, *args, **kwargs)
        replay.writes.append(json.loads(writer.path.read_bytes()))

    async def execute(executor):
        replay.executor = executor
        return await engine(executor)

    async def planning(*args, **kwargs):
        assert replay.fresh
        return [
            TaskAssignment(task="emit", assignee="alpha"),
            TaskAssignment(task="read", assignee="beta", depends_on=["1"]),
        ]

    async def check_phase(env, name, *args, **kwargs):
        await phase(env, name, *args, **kwargs)
        if name == "executing" and replay.defer_all:
            replay.expired = True

    async def finish(node):
        # Count actual invocations, including the executor's admission and gate checks.
        if node._branch is replay.env.orc_branch:
            replay.syntheses += 1
            return "synthesis"
        replay.calls.append(node)
        await node._branch.msgs.a_add_message(assistant_response="answer")
        return replay.response(node)

    def clock():
        return replay.deadline if replay.expired else anyio.current_time()

    async def replay(
        saved=None, *, response=lambda op: "answer", retry=False, timed=False, defer_all=False
    ):
        replay.env = _env(run_root)
        replay.calls = []
        replay.writes = []
        replay.fresh = saved is None
        replay.response = response
        replay.expired = False
        replay.defer_all = defer_all
        replay.syntheses = 0
        replay.deadline = anyio.current_time() + 60
        if timed:
            replay.env.budget_deadline_epoch = time.time() + 60
        await asyncio.wait_for(
            flow._run_flow_inner(
                "test/model",
                "work",
                env=replay.env,
                reactive_spec="all",
                max_concurrent=1,
                resume_checkpoint=saved,
                retry_failed=retry,
                checkpoint_config=_pair()["config"],
                admission_deadline=replay.deadline if timed else None,
            ),
            timeout=10,
        )
        return checkpoint.load_checkpoint(replay.env.run.checkpoint_path)

    monkeypatch.setattr(checkpoint.CheckpointWriter, "_write_locked", observe)
    monkeypatch.setattr(core.ReactiveExecutor, "execute", execute)
    # Move only the two admission clocks at the point the operation returns.
    monkeypatch.setattr(
        core, "anyio", SimpleNamespace(current_time=clock, CancelScope=anyio.CancelScope)
    )
    monkeypatch.setattr(flow, "current_time", clock)
    monkeypatch.setattr(flow, "_persist_session_phase", check_phase)
    monkeypatch.setattr(flow, "plan", planning)
    monkeypatch.setattr(flow, "_finalize_flow", lambda *args, **kwargs: "done")
    monkeypatch.setattr(Operation, "_invoke", finish)
    return replay


def _check_retry(saved, status):
    first, second = saved["plan"]
    emitter = first["node_id"]
    (retry,) = saved["spawned"]
    assert retry["parent_id"] == retry["escalated_from"] == emitter
    assert retry["status"] == status and retry["node_id"] != emitter
    assert UUID(second["node_id"]) != UUID(emitter)
    return retry["node_id"]


@pytest.mark.parametrize("legacy", [False, True])
async def test_untimed_splice_is_guarded_at_every_write(replay, legacy):
    def respond(node):
        if len(replay.calls) == 1:
            return EscalationRequest(reason="verify")
        return "answer"

    saved = await replay(_pair() if legacy else None, response=respond)
    assert len(replay.calls) == 3
    retry = _check_retry(saved, "completed")
    assert retry == str(replay.calls[1].id)
    assert all("node_id" not in row for row in replay.writes[0]["plan"])
    promoted = False
    for frame in replay.writes:
        if frame["spawned"] or promoted:
            promoted = True
            assert _check_retry(frame, "completed") == retry
            assert frame["ops"]["alpha"]["status"] == "completed"
    assert promoted
    with pytest.raises(ValueError):
        TaskAssignment(
            **{k: v for k, v in saved["plan"][0].items() if k not in ("agent_id", "dep_indices")}
        )
    again = await replay(saved)
    assert not replay.calls and _check_retry(again, "completed") == retry
    assert again["plan"][0]["node_id"] != saved["plan"][0]["node_id"]


async def test_a_child_is_saved_only_after_its_slow_parent(replay, monkeypatch):
    record = checkpoint.CheckpointWriter.record
    child_ended = asyncio.Event()
    held = []

    async def slow(writer, agent_id, **fields):
        if agent_id == "alpha":
            await child_ended.wait()
            # Give a child's save that does not wait every chance to be written first.
            for _ in range(50):
                await asyncio.sleep(0)
            held.append([dict(row) for row in writer.spawned])
        await record(writer, agent_id, **fields)

    def respond(node):
        if len(replay.calls) == 1:
            return EscalationRequest(reason="verify")
        if len(replay.calls) == 3:
            # The successor starts only once the retry has ended.
            child_ended.set()
        return "answer"

    monkeypatch.setattr(checkpoint.CheckpointWriter, "record", slow)
    saved = await replay(response=respond)
    assert held == [[]]
    _check_retry(saved, "completed")
    shown = [frame for frame in replay.writes if frame["spawned"]]
    assert shown and all(frame["ops"]["alpha"]["status"] == "completed" for frame in shown)


async def test_a_deferred_operation_missing_from_the_graph_is_not_saved(replay, monkeypatch):
    engine = core.ReactiveExecutor.execute
    missed = []

    async def execute(executor):
        result = await engine(executor)
        nodes = type(executor.graph.internal_nodes)
        get = nodes.get

        def lose(pile, key, *default):
            if key in executor._admission.deferred and pile is executor.graph.internal_nodes:
                missed.append(key)
                return None
            return get(pile, key, *default)

        monkeypatch.setattr(nodes, "get", lose)
        return result

    def request(node):
        replay.expired = True
        return EscalationRequest(reason="more evidence")

    monkeypatch.setattr(core.ReactiveExecutor, "execute", execute)
    with pytest.raises(flow.FlowPlanError, match="Could not save a pending") as refused:
        await replay(response=request, timed=True)
    assert "missing deferred operation" in str(refused.value.__cause__)
    assert missed and all(not frame["spawned"] for frame in replay.writes)


async def test_pending_retry_fails_and_still_gates_its_successor(replay):
    def request(node):
        replay.expired = True
        return EscalationRequest(reason="more evidence")

    with pytest.raises(LionTimeoutError):
        await replay(response=request, timed=True)
    assert len(replay.calls) == 1 and not replay.syntheses
    pending = replay.writes[-1]
    retry = _check_retry(pending, "pending")
    assert set(pending["ops"]) == {"alpha"} and pending["spawned"][0]["response"] is None

    def fail(node):
        raise ValueError("held")

    failed = await replay(pending, response=fail)
    assert [str(op.id) for op in replay.calls] == [retry]
    assert _check_retry(failed, "failed") == retry and "beta" not in failed["ops"]
    with pytest.raises(flow.FlowResumeError, match="--retry-failed"):
        await replay(failed)
    assert not replay.calls
    with pytest.raises(LionTimeoutError):
        await replay(failed, retry=True, timed=True, defer_all=True)
    assert not replay.calls and _check_retry(replay.writes[-1], "failed") == retry

    done = await replay(replay.writes[-1], retry=True)
    assert _check_retry(done, "completed") == retry
    assert [str(op.id) for op in replay.calls] == [retry, done["plan"][1]["node_id"]]
    for frame in replay.writes:
        assert _check_retry(frame, frame["spawned"][0]["status"]) == retry
    assert replay.calls[0].metadata["escalated_from"] == done["plan"][0]["node_id"]
    assert done["ops"]["beta"]["status"] == "completed"


async def test_two_retries_then_another_from_the_original_emitter(replay):
    def first_two(node):
        replay.expired = True
        return [EscalationRequest(reason="one"), EscalationRequest(reason="two")]

    with pytest.raises(LionTimeoutError):
        await replay(response=first_two, timed=True)
    saved = replay.writes[-1]
    r1, r2 = saved["spawned"]
    assert r2["parent_id"] == r1["node_id"] and r1["status"] == r2["status"] == "pending"
    saved["spawned"].reverse()

    def third(node):
        if str(node.id) == r2["node_id"]:
            origin = replay.executor.graph.internal_nodes[UUID(node.metadata["escalated_from"])]
            replay.executor._schedule_escalation(EscalationRequest(reason="three"), emitter=origin)
        return "answer"

    done = await replay(saved, response=third)
    a, b = (row["node_id"] for row in done["plan"])
    r3 = done["spawned"][-1]
    chain = [a, r1["node_id"], r2["node_id"], r3["node_id"], b]
    assert [str(node.id) for node in replay.calls] == chain[1:]
    assert {row["escalated_from"] for row in done["spawned"]} == {a}
    assert r3["parent_id"] == r2["node_id"]
    final = await replay(done)
    assert not replay.calls
    chain[0], chain[-1] = [row["node_id"] for row in final["plan"]]
    for left, right in zip(chain, chain[1:], strict=False):
        graph = replay.executor.graph
        assert graph.predecessor_ids(UUID(right)) == (UUID(left),)
        if right != chain[-1]:
            metadata = graph.internal_nodes[UUID(right)].metadata
            assert metadata["parent_id"] == left
            assert metadata["escalated_from"] == chain[0]
    assert replay.executor._escalated_ids == {UUID(chain[0])}


def _pending():
    saved = _pair()
    for item in saved["plan"]:
        item["node_id"] = str(uuid4())
    saved["ops"]["alpha"] = {"status": "completed", "response": "ready"}
    saved["spawned"] = [
        {
            "node_id": str(uuid4()),
            "status": "pending",
            "response": None,
            "parent_id": saved["plan"][0]["node_id"],
            "operation": "operate",
            "instruction": "verify",
            "context": None,
            "assignee": "alpha",
            "spawn_id": "spawn-1",
            "emitter_workload": None,
            "emitter_confinement": None,
            "emitter_contains_user_settings": False,
            "profile_mcp_disabled": False,
        }
    ]
    return saved


@pytest.mark.parametrize(
    "change",
    [
        {"response": "unexpected"},
        {"assignee": "missing"},
        {"operation": "bad"},
        {"spawn_id": None},
        {"assignee": None, "emitter_workload": "light"},
        {"assignee": None, "emitter_confinement": "light"},
        {"assignee": None, "emitter_contains_user_settings": True},
        {"profile_mcp_disabled": "false"},
        {"actions": True},
        {"parent_id": str(uuid4())},
        {"escalated_from": None},
        {"escalated_from": str(uuid4())},
        "profile_mcp_disabled",
        "emitter_contains_user_settings",
        "emitter_workload",
        "emitter_confinement",
        "parent_id",
        "assignee",
        "response",
    ],
)
async def test_refuse_unfaithful_pending_execution_before_any_start(replay, change):
    saved = _pending()
    row = saved["spawned"][0]
    if isinstance(change, str):
        del row[change]
    else:
        row.update(change)
    with pytest.raises(flow.FlowResumeError):
        await replay(saved)
    assert not replay.calls and not replay.writes


async def test_recover_a_late_spawn_after_two_more_deferrals(replay):
    def request(node):
        replay.expired = True
        return SpawnRequest(instruction="verify", assignee="alpha")

    with pytest.raises(LionTimeoutError):
        await replay(timed=True, response=request)
    saved = replay.writes[-1]
    assert not replay.syntheses and len(replay.calls) == 1
    (intent,) = saved["spawned"]
    assert intent["status"] == "pending" and intent["parent_id"] == saved["plan"][0]["node_id"]
    assert intent["assignee"] == "alpha" and "escalated_from" not in intent
    intent["profile_mcp_disabled"] = True
    for _ in range(2):
        prior = copy.deepcopy(saved)
        with pytest.raises(LionTimeoutError):
            await replay(saved, timed=True, defer_all=True)
        assert not replay.calls and prior == saved
        saved = replay.writes[-1]
        for frame in replay.writes:
            assert frame["spawned"] == [{**intent, "parent_id": frame["plan"][0]["node_id"]}]
    done = await replay(saved)
    (completed,) = done["spawned"]
    assert completed["profile_mcp_disabled"] and completed["status"] == "completed"
    assert completed["parent_id"] == done["plan"][0]["node_id"]
    assert "escalated_from" not in completed
    (child,) = [op for op in replay.calls if str(op.id) == intent["node_id"]]
    assert child.metadata["profile_mcp_disabled"]
    assert flow._profile_mcp.branch_disables_mcp(child._branch)
    assert child._branch is not replay.env.orc_branch


async def test_pending_retry_cannot_lose_its_splice_on_replacement(run_root):
    saved = _pending()
    (row,) = saved["spawned"]
    row.update(
        escalated_from=row["parent_id"],
        assignee=None,
        spawn_id=None,
        emitter_contains_user_settings=True,
        profile_mcp_disabled=True,
    )
    path = run_root / "checkpoint.json"
    writer = checkpoint.CheckpointWriter(
        path, "s", "p", saved["plan"], saved["config"], spawned=[row]
    )
    await writer.flush()
    for status in ("failed", "completed"):
        await writer.record_spawned(
            row["node_id"],
            status=status,
            response="result",
            operation="operate",
            instruction="verify",
        )
        (stored,) = checkpoint.load_checkpoint(path)["spawned"]
        assert stored["status"] == status
        assert stored["escalated_from"] == stored["parent_id"] == row["parent_id"]
        assert stored["emitter_contains_user_settings"] and stored["profile_mcp_disabled"]


@pytest.mark.parametrize("version", [1, 2, 3])
async def test_no_unguarded_splice_or_unsupported_journal(replay, run_root, version):
    saved = _pending()
    saved["version"] = version
    row = saved["spawned"][0]
    row.update(escalated_from=row["parent_id"], status="completed", response="answer")
    for item in saved["plan"]:
        del item["node_id"]
    if version == 1:
        with pytest.raises(flow.FlowResumeError):
            await replay(saved)
        assert not replay.calls
    else:
        path = run_root / "checkpoint.json"
        path.write_text(json.dumps(saved))
        with pytest.raises(checkpoint.UnsupportedFlowCheckpointVersionError):
            checkpoint.load_checkpoint(path)


def _team_round(replay, monkeypatch, *, bound, rebound):
    from lionhub.serve.cli import team
    from lionhub.serve.cli.orchestrate import _orchestration

    build = flow._build_dag
    make = _orchestration.make_team_lifecycle_coordinator
    message = {"from": "beta", "content": "one addition"}

    async def roster(env, *args, **kwargs):
        dag = await build(env, *args, **kwargs)
        dag.messenger_bound["alpha"] = bound if replay.fresh else rebound
        if replay.fresh:
            env.team_data = {"id": "test-team", "messages": []}
            env.messenger = SimpleNamespace(on=lambda *args: None)
        return dag

    def coordinator(*args, **kwargs):
        active = make(*args, **kwargs)

        def more(self):
            return SimpleNamespace(should_continue=self.rounds_run == 0, pending_targets={"alpha"})

        monkeypatch.setattr(type(active), "check_round", more)
        return active

    monkeypatch.setattr(flow, "_build_dag", roster)
    monkeypatch.setattr(_orchestration, "make_team_lifecycle_coordinator", coordinator)
    monkeypatch.setattr(team, "pop_unread_messages", lambda *args: [message])
    monkeypatch.setattr(team, "post_wakeup_signal", lambda *args, **kwargs: None)
    return message


async def test_pending_team_followup_retains_messages_and_bound_actions(replay, monkeypatch):
    message = _team_round(replay, monkeypatch, bound=True, rebound=True)

    def late(node):
        replay.expired = True
        return "done"

    with pytest.raises(LionTimeoutError):
        await replay(timed=True, response=late)
    saved = replay.writes[-1]
    (intent,) = saved["spawned"]
    assert intent["spawn_id"] == "alpha-round1" and intent["status"] == "pending"
    assert intent["context"][1]["prior_team_messages"]["messages"] == [message]
    assert intent["actions"] and not replay.syntheses
    done = await replay(saved)
    (child,) = [node for node in replay.calls if str(node.id) == intent["node_id"]]
    assert child.parameters["actions"] is True
    assert message in child.parameters["context"][1]["prior_team_messages"]["messages"]
    assert done["spawned"][0]["status"] == "completed"


@pytest.mark.parametrize(
    "bound,rebound",
    [(False, False), (False, True), (True, True), (True, False)],
    ids=["plain", "no-upgrade", "messenger", "lost-binding"],
)
async def test_retry_failed_team_followup_preserves_actions(replay, monkeypatch, bound, rebound):
    _team_round(replay, monkeypatch, bound=bound, rebound=rebound)
    calls = []

    def fail_round(node):
        if node.metadata.get("spawn_id") == "alpha-round1":
            calls.append((str(node.id), node.parameters.get("actions")))
            raise ValueError("first follow-up fails")
        return "answer"

    saved = await replay(response=fail_round)
    (failed,) = saved["spawned"]
    assert failed["spawn_id"] == "alpha-round1" and failed["status"] == "failed"
    assert not failed.get("escalated_from")
    assert calls == [(failed["node_id"], True if bound else None)]

    if bound and not rebound:
        with pytest.raises(flow.FlowResumeError, match="Missing team messenger binding"):
            await replay(saved, retry=True)
        assert not replay.calls
        return

    done = await replay(saved, retry=True)
    (retried,) = replay.calls
    assert done["spawned"][0]["status"] == "completed"
    assert (str(retried.id), retried.parameters.get("actions")) == calls[0]
    assert failed.get("actions") is calls[0][1]
