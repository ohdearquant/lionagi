# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Reactive flow executor tests — exercised without LLM using registered coroutine operations."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest

from lionagi.operations import Operation, flow
from lionagi.operations.builder import OperationGraphBuilder
from lionagi.operations.node import create_operation
from lionagi.protocols.flow_requests import SpawnRequest
from lionagi.session.session import Session


def _session_with_ops(**ops):
    """A Session whose default branch resolves the given named operations."""
    from lionagi.session.branch import Branch

    session = Session()
    branch = Branch(name="root")
    session.include_branches(branch)
    session.default_branch = branch
    for name, fn in ops.items():
        session.register_operation(name, fn)
    return session


@pytest.mark.asyncio
async def test_spawn_injects_node_into_running_graph():
    """A node that emits a SpawnRequest grows the live DAG by one node."""
    executed: list[str] = []

    async def spawner(**kw):
        executed.append("spawner")
        return SpawnRequest(instruction="follow-up", independent=True)

    async def follow_up(**kw):
        executed.append("follow_up")
        return "did the follow-up work"

    session = _session_with_ops(spawner=spawner, follow_up=follow_up)

    # node_builder maps the spawn request -> a follow_up operation node
    def node_builder(req: SpawnRequest, emitter: Operation) -> Operation:
        return create_operation("follow_up", parameters={})

    builder = OperationGraphBuilder()
    builder.add_operation("spawner")
    graph = builder.get_graph()

    result = await flow(
        session,
        graph,
        reactive=True,
        node_builder=node_builder,
    )

    assert "spawner" in executed
    assert "follow_up" in executed  # injected node actually ran
    assert result["spawned_operations"] == 1
    assert result["dropped_spawns"] == []
    # both the original and injected op are in the results
    assert len(result["completed_operations"]) == 2


@pytest.mark.asyncio
async def test_cancelled_spawn_is_named_in_spawned_ids_roster():
    """An accepted spawn whose EventStatus is already CANCELLED by the time
    the executor gets to run it (e.g. a quiescence/budget cutoff mid-run)
    produces no entry in operation_results, failed_operations, or
    skipped_operations -- ``_execute_operation``'s terminal-status fast path
    just marks the completion event and returns. ``spawned_operations`` (a
    count) still reports it, but a caller reconciling outcomes needs to know
    *which* node that was: ``spawned_ids`` is the accept-time roster that
    answers that, independent of whatever terminal fate the node reached."""

    async def spawner(**kw):
        return SpawnRequest(instruction="follow-up", independent=True)

    session = _session_with_ops(spawner=spawner)

    def node_builder(req: SpawnRequest, emitter: Operation) -> Operation:
        from lionagi.protocols.generic.event import EventStatus

        child = create_operation("follow_up", parameters={})
        # Simulate the child already having reached a terminal CANCELLED
        # status before the executor's own dependency wait/dispatch runs.
        child.execution.status = EventStatus.CANCELLED
        return child

    builder = OperationGraphBuilder()
    builder.add_operation("spawner")
    graph = builder.get_graph()

    result = await flow(session, graph, reactive=True, node_builder=node_builder)

    assert result["spawned_operations"] == 1
    assert len(result["spawned_ids"]) == 1
    cancelled_id = result["spawned_ids"][0]

    # The false-success gap this fix closes: the cancelled child is in none
    # of the outcome sets a naive reconciliation would check.
    assert cancelled_id not in result["operation_results"]
    assert cancelled_id not in result["failed_operations"]
    assert cancelled_id not in result["skipped_operations"]
    assert cancelled_id not in result["escalated_operations"]
    # ...yet it is unambiguously present in the accept-time roster.
    assert cancelled_id in result["spawned_ids"]


@pytest.mark.asyncio
async def test_recursive_spawn_until_condition():
    """A node can spawn a node that spawns again — the DAG grows transitively."""
    counter = {"n": 0}

    async def chain(**kw):
        counter["n"] += 1
        if counter["n"] < 3:
            return SpawnRequest(instruction=f"step {counter['n']}", independent=True)
        return "done"

    session = _session_with_ops(chain=chain)

    def node_builder(req: SpawnRequest, emitter: Operation) -> Operation:
        return create_operation("chain", parameters={})

    builder = OperationGraphBuilder()
    builder.add_operation("chain")
    graph = builder.get_graph()

    result = await flow(session, graph, reactive=True, node_builder=node_builder)

    assert counter["n"] == 3  # 1 initial + 2 spawned, then it stopped
    assert result["spawned_operations"] == 2


@pytest.mark.asyncio
async def test_spawn_cap_enforced():
    """An endlessly-spawning node is bounded by max_spawn (no runaway)."""

    async def forever(**kw):
        return SpawnRequest(instruction="more", independent=True)

    session = _session_with_ops(forever=forever)

    def node_builder(req: SpawnRequest, emitter: Operation) -> Operation:
        return create_operation("forever", parameters={})

    builder = OperationGraphBuilder()
    builder.add_operation("forever")
    graph = builder.get_graph()

    result = await flow(session, graph, reactive=True, node_builder=node_builder, max_spawn=5)

    # exactly the cap is honored — 1 initial + 5 injected, then refused
    assert result["spawned_operations"] == 5
    dropped = [d for d in result["dropped_spawns"] if d["reason"] == "max_spawn_exceeded"]
    assert len(dropped) == 1
    assert dropped[0]["op_id"]  # the rejected child's id is traceable
    # pin the exact entry shape so a regression dropping/adding a key is caught
    assert set(dropped[0]) == {"reason", "assignee", "emitter_id", "op_id"}


@pytest.mark.asyncio
async def test_dependent_spawn_runs_after_emitter():
    """A non-independent spawn depends on its emitter (runs after it)."""
    order: list[str] = []

    async def lead(**kw):
        order.append("lead")
        return SpawnRequest(instruction="downstream", independent=False)

    async def downstream(**kw):
        order.append("downstream")
        return "ok"

    session = _session_with_ops(lead=lead, downstream=downstream)

    def node_builder(req: SpawnRequest, emitter: Operation) -> Operation:
        return create_operation("downstream", parameters={})

    builder = OperationGraphBuilder()
    builder.add_operation("lead")
    graph = builder.get_graph()

    result = await flow(session, graph, reactive=True, node_builder=node_builder)

    assert order == ["lead", "downstream"]
    assert result["spawned_operations"] == 1


@pytest.mark.asyncio
async def test_spawn_branch_setup_fires_with_operation_and_cloned_branch():
    """spawn_branch_setup(operation, cloned_branch) must run for every reactively-spawned node right after its branch clone is created -- the seam cli/orchestrate/flow.py uses to retarget a CLI-backed chat_model's writable workspace to the spawn's own artifact dir. The stamped spawn_id must already be on the operation's metadata by the time the callback fires."""
    from lionagi.session.branch import Branch

    async def spawner(**kw):
        return SpawnRequest(instruction="follow-up", independent=True)

    async def follow_up(**kw):
        return "did the follow-up work"

    session = _session_with_ops(spawner=spawner, follow_up=follow_up)

    def node_builder(req: SpawnRequest, emitter: Operation) -> Operation:
        op = create_operation("follow_up", parameters={})
        op.metadata["spawn_id"] = "spawn-1"
        return op

    seen: list[tuple[str | None, Branch]] = []

    def spawn_branch_setup(operation: Operation, branch: Branch) -> None:
        seen.append((operation.metadata.get("spawn_id"), branch))

    builder = OperationGraphBuilder()
    builder.add_operation("spawner")
    graph = builder.get_graph()

    result = await flow(
        session,
        graph,
        reactive=True,
        node_builder=node_builder,
        spawn_branch_setup=spawn_branch_setup,
    )

    assert result["spawned_operations"] == 1
    assert len(seen) == 1
    spawn_id, branch = seen[0]
    assert spawn_id == "spawn-1"
    assert isinstance(branch, Branch)


@pytest.mark.asyncio
async def test_reactive_flow_notifies_for_preallocated_clone():
    """A preallocated branch clone fires on_branch_created exactly once."""

    # A dependent two-node graph — the second node has no explicit branch, so
    # the executor preallocates a clone of the default branch.
    async def dependent_step(**kw):
        return "done"

    dep_session = _session_with_ops(dependent_step=dependent_step)
    dep_builder = OperationGraphBuilder()
    n1 = dep_builder.add_operation("dependent_step")
    dep_builder.add_operation("dependent_step", depends_on=[n1])
    dep_graph = dep_builder.get_graph()

    preallocated_created: list = []
    await flow(dep_session, dep_graph, reactive=True, on_branch_created=preallocated_created.append)

    assert len(preallocated_created) == 1


@pytest.mark.asyncio
async def test_reactive_flow_notifies_for_injected_clone():
    """A reactively injected branch clone fires on_branch_created exactly once."""

    # A spawner node injects a follow-up node via SpawnRequest — the injected
    # node's branch is cloned by _assign_injected_branch.
    async def spawner(**kw):
        return SpawnRequest(instruction="follow-up", independent=True)

    async def follow_up(**kw):
        return "did the follow-up work"

    inj_session = _session_with_ops(spawner=spawner, follow_up=follow_up)

    def node_builder(req: SpawnRequest, emitter: Operation) -> Operation:
        return create_operation("follow_up", parameters={})

    inj_builder = OperationGraphBuilder()
    inj_builder.add_operation("spawner")
    inj_graph = inj_builder.get_graph()

    injected_created: list = []
    await flow(
        inj_session,
        inj_graph,
        reactive=True,
        node_builder=node_builder,
        on_branch_created=injected_created.append,
    )

    assert len(injected_created) == 1


@pytest.mark.asyncio
async def test_on_op_complete_can_inject_before_task_group_closes():
    """A single-node graph finishing in one turn (no sleep) still gets its
    on_op_complete-driven follow-up injected and run — a poll loop
    checking on a later tick would lose this race."""
    ran: list[str] = []

    async def alice_turn(**kw):
        ran.append("alice_turn")
        return "done fast"

    async def alice_followup(**kw):
        ran.append("alice_followup")
        return "followup ran"

    session = _session_with_ops(alice_turn=alice_turn, alice_followup=alice_followup)
    builder = OperationGraphBuilder()
    builder.add_operation("alice_turn")
    graph = builder.get_graph()

    executor_ref: dict[str, Any] = {}
    injected_once = {"done": False}

    def on_op_complete(node):
        if injected_once["done"]:
            return
        injected_once["done"] = True
        followup = create_operation("alice_followup", parameters={})
        assert executor_ref["executor"].inject(followup, independent=True) is True

    result = await flow(
        session,
        graph,
        reactive=True,
        executor_ref=executor_ref,
        on_op_complete=on_op_complete,
    )

    assert ran == ["alice_turn", "alice_followup"]
    assert len(result["completed_operations"]) == 2


@pytest.mark.asyncio
async def test_on_op_complete_exception_does_not_break_the_flow(caplog):
    """A raising on_op_complete callback must not take down the run."""

    async def alice_turn(**kw):
        return "ok"

    session = _session_with_ops(alice_turn=alice_turn)
    builder = OperationGraphBuilder()
    builder.add_operation("alice_turn")
    graph = builder.get_graph()

    def on_op_complete(node):
        raise RuntimeError("boom")

    with caplog.at_level(logging.WARNING):
        result = await flow(session, graph, reactive=True, on_op_complete=on_op_complete)

    assert len(result["completed_operations"]) == 1
    assert "on_op_complete" in caplog.text


def test_inject_rejected_when_not_running():
    """inject() is a no-op (returns False) outside an active flow."""
    from lionagi.operations.flow import ReactiveExecutor
    from lionagi.protocols.graph.graph import Graph

    session = _session_with_ops()
    executor = ReactiveExecutor(session, Graph())
    node = create_operation("noop", parameters={})
    assert executor.inject(node) is False


def test_cycle_injection_rejected():
    """A back-edge injection that would close a cycle is rejected, not run."""
    from lionagi.operations.flow import ReactiveExecutor
    from lionagi.protocols.graph.edge import Edge
    from lionagi.protocols.graph.graph import Graph

    session = _session_with_ops()
    graph = Graph()
    a = create_operation("op", parameters={})
    b = create_operation("op", parameters={})
    graph.add_node(a)
    graph.add_node(b)
    graph.add_edge(Edge(head=a.id, tail=b.id))  # a -> b

    executor = ReactiveExecutor(session, graph)
    executor._running = True

    class _DummyTG:
        def start_soon(self, *a, **k):
            raise AssertionError("rejected injection must not be scheduled")

    executor._tg = _DummyTG()

    # inject existing node `a` after `b` => edge b -> a, closing a<->b cycle
    assert executor.inject(a, after=b, independent=False) is False
    assert graph.is_acyclic()  # graph left clean (edge reverted)

    dropped = [d for d in executor._dropped_spawns if d["reason"] == "cycle"]
    assert len(dropped) == 1
    assert dropped[0]["op_id"] == str(a.id)
    assert set(dropped[0]) == {"reason", "assignee", "emitter_id", "op_id"}


def test_reinjecting_existing_node_does_not_pollute_spawned_ids():
    """Re-injecting a node that is already in the graph (e.g. a caller
    re-submitting a cancelled initial op via the public inject() API) must
    not read as a new spawn. ``_accept_node`` only adds the node to the
    graph when it is not already present (``newly_added``), but used to bump
    the spawn counter and add the node's id to ``_spawned_ids``
    unconditionally -- landing an initial plan node's own id in the
    spawned-node roster with no result/failed/skipped/escalated outcome to
    show for it."""
    from lionagi.operations.flow import ReactiveExecutor
    from lionagi.protocols.graph.graph import Graph

    session = _session_with_ops()
    graph = Graph()
    initial = create_operation("op", parameters={})
    graph.add_node(initial)

    executor = ReactiveExecutor(session, graph)
    executor._running = True

    class _DummyTG:
        def start_soon(self, *a, **k):
            pass

    executor._tg = _DummyTG()

    # `initial` is already a node in the graph -- inject() re-accepts it
    # (returns True, same as a genuinely new spawn) but must not count or
    # roster it as one.
    assert executor.inject(initial, independent=True) is True
    assert executor._spawn_count == 0
    assert initial.id not in executor._spawned_ids


def test_builder_error_recorded_as_dropped_spawn():
    """A node_builder exception is recorded with reason + error, not just logged."""
    from lionagi.operations.flow import ReactiveExecutor
    from lionagi.protocols.graph.graph import Graph

    def raising_builder(req: SpawnRequest, emitter: Operation) -> Operation:
        raise ValueError("unknown assignee: ghost")

    session = _session_with_ops()
    executor = ReactiveExecutor(session, Graph(), node_builder=raising_builder)
    req = SpawnRequest(instruction="x", assignee="ghost")

    assert executor._inject_request(req, emitter=None) is False
    assert executor._dropped_spawns == [
        {
            "reason": "builder_error",
            "assignee": "ghost",
            "emitter_id": None,
            "error": "unknown assignee: ghost",
        }
    ]


def test_null_child_recorded_as_dropped_spawn():
    """A node_builder returning None is recorded, no op_id (no child was built)."""
    from lionagi.operations.flow import ReactiveExecutor
    from lionagi.protocols.graph.graph import Graph

    def none_builder(req: SpawnRequest, emitter: Operation) -> Operation | None:
        return None

    session = _session_with_ops()
    executor = ReactiveExecutor(session, Graph(), node_builder=none_builder)
    req = SpawnRequest(instruction="x")

    assert executor._inject_request(req, emitter=None) is False
    assert executor._dropped_spawns == [
        {"reason": "null_child", "assignee": None, "emitter_id": None}
    ]


def test_duplicate_request_recorded_as_dropped_spawn():
    """The same SpawnRequest object seen twice: first succeeds, second is a de-dup."""
    from lionagi.operations.flow import ReactiveExecutor
    from lionagi.protocols.graph.graph import Graph

    class _DummyTG:
        def start_soon(self, *a, **k):
            pass

    def node_builder(req: SpawnRequest, emitter: Operation) -> Operation:
        return create_operation("op", parameters={})

    session = _session_with_ops()
    executor = ReactiveExecutor(session, Graph(), node_builder=node_builder)
    executor._running = True
    executor._tg = _DummyTG()
    req = SpawnRequest(instruction="x", independent=True)

    assert executor._inject_request(req, emitter=None) is True
    assert executor._inject_request(req, emitter=None) is False  # same object: duplicate

    dropped = [d for d in executor._dropped_spawns if d["reason"] == "duplicate"]
    assert len(dropped) == 1
    assert "op_id" not in dropped[0]  # dropped before a child was built
    assert set(dropped[0]) == {"reason", "assignee", "emitter_id"}


@pytest.mark.parametrize("independent", [False, True])
def test_a_spawn_is_cloned_from_its_emitters_branch_unless_it_is_independent(independent):
    """A dependent spawn continues the branch of the node that asked for it, and an
    independent one starts from the session's default branch."""
    from lionagi.operations.flow import ReactiveExecutor
    from lionagi.protocols.graph.graph import Graph
    from lionagi.session.branch import Branch

    class _DummyTG:
        def start_soon(self, *a, **k):
            pass

    session = _session_with_ops()
    emitter_branch = Branch(name="emitter")
    session.include_branches(emitter_branch)
    emitter = create_operation("op", parameters={})
    graph = Graph()
    graph.add_node(emitter)
    executor = ReactiveExecutor(
        session, graph, node_builder=lambda req, emitter: create_operation("op", parameters={})
    )
    executor._running = True
    executor._tg = _DummyTG()
    executor.operation_branches[emitter.id] = emitter_branch

    assert executor._inject_request(
        SpawnRequest(instruction="x", independent=independent), emitter=emitter
    )

    (child_id,) = executor._spawned_ids
    clone = executor.operation_branches[child_id]
    assert clone.metadata["clone_from"] is (
        session.default_branch if independent else emitter_branch
    )


@pytest.mark.asyncio
async def test_no_spawn_behaves_like_normal_flow():
    """With no SpawnRequest emitted, reactive flow == normal flow."""
    ran: list[str] = []

    async def plain(**kw):
        ran.append("plain")
        return "result"

    session = _session_with_ops(plain=plain)

    builder = OperationGraphBuilder()
    builder.add_operation("plain")
    graph = builder.get_graph()

    result = await flow(session, graph, reactive=True)

    assert ran == ["plain"]
    assert result["spawned_operations"] == 0
    assert len(result["completed_operations"]) == 1


# Regression: execute() must subscribe via the public observer property


@pytest.mark.asyncio
async def test_execute_subscribes_via_public_observer_not_private():
    """ReactiveExecutor.execute() must reach the bus via session.observer (the public property), not the private `_observer` attr: after construction, `_observer` is forced back to None to simulate an uninitialized private attr -- if execute() used `getattr(session, '_observer', None)` it would see None and silently drop SpawnRequests, whereas the property re-creates the observer and the spawn is received."""
    executed: list[str] = []

    async def spawner(**kw):
        executed.append("spawner")
        return SpawnRequest(instruction="follow-up", independent=True)

    async def follow_up(**kw):
        executed.append("follow_up")
        return "done"

    session = _session_with_ops(spawner=spawner, follow_up=follow_up)

    # Forcibly clear the private attr to simulate the fragile pre-fix state.
    # After this, getattr(session, '_observer', None) returns None,
    # but session.observer (the property) will lazily recreate it.
    session._observer = None

    def node_builder(req: SpawnRequest, emitter: Operation) -> Operation:
        return create_operation("follow_up", parameters={})

    builder = OperationGraphBuilder()
    builder.add_operation("spawner")
    graph = builder.get_graph()

    result = await flow(session, graph, reactive=True, node_builder=node_builder)

    # Without the fix, follow_up would never be scheduled (spawn silently dropped).
    assert "follow_up" in executed, (
        "follow_up did not run — execute() did not subscribe via the public observer property"
    )
    assert result["spawned_operations"] == 1


@pytest.mark.asyncio
async def test_execute_stream_subscribes_via_public_observer_not_private():
    """flow_stream() must also subscribe via session.observer when _observer is None."""
    from lionagi.operations import flow_stream

    executed: list[str] = []

    async def spawner(**kw):
        executed.append("spawner")
        return SpawnRequest(instruction="follow-up", independent=True)

    async def follow_up(**kw):
        executed.append("follow_up")
        return "done"

    session = _session_with_ops(spawner=spawner, follow_up=follow_up)
    session._observer = None  # simulate uninitialised private attr

    def node_builder(req: SpawnRequest, emitter: Operation) -> Operation:
        return create_operation("follow_up", parameters={})

    builder = OperationGraphBuilder()
    builder.add_operation("spawner")
    graph = builder.get_graph()

    events = []
    async for event in flow_stream(session, graph, node_builder=node_builder):
        events.append(event)

    assert "follow_up" in executed, (
        "follow_up did not run — execute_stream() did not subscribe via the public observer property"
    )
    assert any(e.spawned for e in events)


# NodeSpawned signal: exactly one emission per accepted spawn, correct payload


@pytest.mark.asyncio
async def test_node_spawned_emitted_once_with_matching_payload():
    from lionagi.session.signal import NodeSpawned

    async def spawner(**kw):
        return SpawnRequest(instruction="follow-up", independent=True)

    async def follow_up(**kw):
        return "done"

    session = _session_with_ops(spawner=spawner, follow_up=follow_up)
    spawned_signals: list[NodeSpawned] = []
    session.observe(NodeSpawned, handler=lambda s, _ctx: spawned_signals.append(s))

    def node_builder(req: SpawnRequest, emitter: Operation) -> Operation:
        return create_operation("follow_up", parameters={})

    builder = OperationGraphBuilder()
    builder.add_operation("spawner")
    graph = builder.get_graph()

    result = await flow(session, graph, reactive=True, node_builder=node_builder)
    await asyncio.sleep(0)

    assert result["spawned_operations"] == 1
    assert len(spawned_signals) == 1
    sig = spawned_signals[0]
    assert sig.independent is True
    assert sig.op_id  # traceable to the injected child operation


# Fire-and-forget signal delivery: observer failure never changes the flow
# result, and the executor's detached-task set drains after the run.


@pytest.mark.asyncio
async def test_spawn_observer_failure_does_not_change_flow_result(caplog, monkeypatch):
    """A raising session.emit() (NodeSpawned observer) is consumed and logged;
    the spawn/injection outcome is unaffected."""

    async def failing_emit(self, event):
        raise RuntimeError("observer boom")

    async def spawner(**kw):
        return SpawnRequest(instruction="follow-up", independent=True)

    async def follow_up(**kw):
        return "done"

    session = _session_with_ops(spawner=spawner, follow_up=follow_up)
    monkeypatch.setattr(Session, "emit", failing_emit)

    def node_builder(req: SpawnRequest, emitter: Operation) -> Operation:
        return create_operation("follow_up", parameters={})

    builder = OperationGraphBuilder()
    builder.add_operation("spawner")
    graph = builder.get_graph()

    executor_ref: dict[str, Any] = {}
    with caplog.at_level(logging.WARNING, logger="lionagi.operations.flow"):
        result = await flow(
            session,
            graph,
            reactive=True,
            node_builder=node_builder,
            executor_ref=executor_ref,
        )
        for _ in range(50):
            if not executor_ref["executor"]._signal_tasks:
                break
            await asyncio.sleep(0.01)

    assert result["spawned_operations"] == 1
    assert len(result["completed_operations"]) == 2
    assert executor_ref["executor"]._signal_tasks == set()
    assert any("emission failed" in r.message for r in caplog.records)


# An operation added to a running graph cannot ask to inherit conversation (ADR-0023
# Amendment 3): nothing preallocates its branch, so the flag would be dropped in silence.


@pytest.mark.asyncio
@pytest.mark.parametrize("independent", [False, True])
@pytest.mark.parametrize("inherit", [True, False])
async def test_a_spawn_that_asks_to_inherit_context_is_refused(inherit, independent):
    """Refused with reason inherit_context and never run; the same spawn without the flag runs."""
    ran: list[str] = []

    async def spawner(**kw):
        return SpawnRequest(instruction="follow-up", independent=independent)

    async def follow_up(**kw):
        ran.append("follow_up")
        return "done"

    session = _session_with_ops(spawner=spawner, follow_up=follow_up)

    def node_builder(req: SpawnRequest, emitter: Operation) -> Operation:
        child = create_operation("follow_up", parameters={})
        if inherit:
            child.metadata["inherit_context"] = True
        return child

    builder = OperationGraphBuilder()
    builder.add_operation("spawner")
    result = await asyncio.wait_for(
        flow(session, builder.get_graph(), reactive=True, node_builder=node_builder), timeout=5
    )

    if not inherit:
        assert ran == ["follow_up"]
        assert result["spawned_operations"] == 1
        assert result["dropped_spawns"] == []
        return
    assert ran == []
    assert result["spawned_operations"] == 0
    assert len(result["completed_operations"]) == 1
    (dropped,) = result["dropped_spawns"]
    assert dropped["reason"] == "inherit_context"
    assert set(dropped) == {"reason", "assignee", "emitter_id", "op_id"}


@pytest.mark.parametrize("own_branch", [False, True])
def test_inject_refuses_an_operation_that_asks_to_inherit_context(own_branch):
    """inject() returns False before the graph changes, records why and schedules nothing,
    whether or not the operation names a branch of its own."""
    from lionagi.operations.flow import ReactiveExecutor
    from lionagi.protocols.graph.graph import Graph
    from lionagi.session.branch import Branch

    class _DummyTG:
        def start_soon(self, *a, **k):
            raise AssertionError("a refused operation must not be scheduled")

    session = _session_with_ops()
    graph = Graph()
    executor = ReactiveExecutor(session, graph)
    executor._running = True
    executor._tg = _DummyTG()
    node = create_operation("op", parameters={})
    node.metadata["inherit_context"] = True
    if own_branch:
        named = Branch(name="named")
        session.include_branches(named)
        node.branch_id = named.id

    assert executor.inject(node, independent=True) is False
    assert graph.internal_nodes.get(node.id, None) is None
    assert node.id not in executor.completion_events
    assert node.id not in executor.operation_branches
    assert executor._spawn_count == 0
    assert executor._dropped_spawns == [
        {
            "reason": "inherit_context",
            "assignee": None,
            "emitter_id": None,
            "op_id": str(node.id),
        }
    ]


def test_reinjecting_a_graph_node_that_inherits_context_is_not_refused():
    """A node already in the graph is not an operation added to the running graph, so
    injecting it again with inherit_context set is not refused."""
    from lionagi.operations.flow import ReactiveExecutor
    from lionagi.protocols.graph.graph import Graph

    scheduled: list[Any] = []

    class _DummyTG:
        def start_soon(self, fn, *a, **k):
            scheduled.append(a)

    session = _session_with_ops()
    graph = Graph()
    initial = create_operation("op", parameters={})
    initial.metadata["inherit_context"] = True
    graph.add_node(initial)
    executor = ReactiveExecutor(session, graph)
    executor._running = True
    executor._tg = _DummyTG()

    assert executor.inject(initial, independent=True) is True
    assert scheduled == [(initial,)]
    assert executor._dropped_spawns == []


@pytest.mark.asyncio
async def test_an_escalation_retry_of_an_emitter_that_inherits_context_runs():
    """An escalation retry is built without its emitter's metadata, so the emitter's
    inherit_context never reaches the retry and the retry is not refused."""
    from lionagi.protocols.flow_requests import EscalationRequest

    executed: list[str] = []

    async def cheap(instruction: str = "", **kw):
        executed.append(instruction)
        if instruction.startswith("[escalation]"):
            return "done by higher tier"
        return EscalationRequest(reason="too hard", context={"route": "higher_tier"})

    session = _session_with_ops(cheap=cheap)
    builder = OperationGraphBuilder()
    builder.add_operation("cheap", instruction="original request")
    graph = builder.get_graph()
    (emitter,) = graph.internal_nodes.values()
    emitter.metadata["inherit_context"] = True

    result = await asyncio.wait_for(flow(session, graph, reactive=True), timeout=5)

    assert executed == ["original request", "[escalation] too hard\nOriginal: original request"]
    assert result["dropped_spawns"] == []
    assert "done by higher tier" in result["operation_results"].values()
    retries = [node for node in graph.internal_nodes.values() if node is not emitter]
    assert len(retries) == 1
    assert "inherit_context" not in retries[0].metadata
