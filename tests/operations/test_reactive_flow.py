# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Reactive flow tests — exercised without LLM using registered coroutine operations."""

from __future__ import annotations

import asyncio

import pytest

from lionagi import Branch, Builder, Operation, Session
from lionagi.protocols.flow_requests import EscalationRequest, SpawnRequest
from lionagi.protocols.generic.event import EventStatus


def _session_with_ops(**ops):
    """A Session whose default branch resolves the given named operations."""
    session = Session()
    branch = Branch(name="root")
    session.include_branches(branch)
    session.default_branch = branch
    for name, fn in ops.items():
        session.register_operation(name, fn)
    return session


@pytest.mark.asyncio
async def test_spawn_injects_node_into_running_graph():
    """A node that emits a SpawnRequest adds one operation to the running flow."""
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
        return Operation(operation="follow_up")

    builder = Builder()
    builder.add_operation("spawner")
    graph = builder.get_graph()

    result = await session.flow(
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
    the flow gets to run it (e.g. a quiescence/budget cutoff mid-run)
    produces no entry in operation_results, failed_operations, or
    skipped_operations. ``spawned_operations`` (a count) still reports it, but
    a caller reconciling outcomes needs to know *which* node that was:
    ``spawned_ids`` is the accept-time roster that answers that, independent
    of whatever terminal fate the node reached."""

    async def spawner(**kw):
        return SpawnRequest(instruction="follow-up", independent=True)

    session = _session_with_ops(spawner=spawner)

    def node_builder(req: SpawnRequest, emitter: Operation) -> Operation:
        child = Operation(operation="follow_up")
        # Simulate the child already having reached a terminal CANCELLED
        # status before the flow's own dependency wait and dispatch run.
        child.execution.status = EventStatus.CANCELLED
        return child

    builder = Builder()
    builder.add_operation("spawner")
    graph = builder.get_graph()

    result = await session.flow(graph, reactive=True, node_builder=node_builder)

    assert result["spawned_operations"] == 1
    assert len(result["spawned_ids"]) == 1
    cancelled_id = result["spawned_ids"][0]

    # The cancelled child is in none of the outcome sets a naive
    # reconciliation would check.
    assert cancelled_id not in result["operation_results"]
    assert cancelled_id not in result["failed_operations"]
    assert cancelled_id not in result["skipped_operations"]
    assert cancelled_id not in result["escalated_operations"]
    # ...yet it is unambiguously present in the accept-time roster.
    assert cancelled_id in result["spawned_ids"]


@pytest.mark.asyncio
async def test_recursive_spawn_until_condition():
    """A node can spawn a node that spawns again — what is added grows transitively."""
    counter = {"n": 0}

    async def chain(**kw):
        counter["n"] += 1
        if counter["n"] < 3:
            return SpawnRequest(instruction=f"step {counter['n']}", independent=True)
        return "done"

    session = _session_with_ops(chain=chain)

    def node_builder(req: SpawnRequest, emitter: Operation) -> Operation:
        return Operation(operation="chain")

    builder = Builder()
    builder.add_operation("chain")
    graph = builder.get_graph()

    result = await session.flow(graph, reactive=True, node_builder=node_builder)

    assert counter["n"] == 3  # 1 initial + 2 spawned, then it stopped
    assert result["spawned_operations"] == 2


@pytest.mark.asyncio
async def test_spawn_cap_enforced():
    """An endlessly-spawning node is bounded by max_spawn (no runaway)."""

    async def forever(**kw):
        return SpawnRequest(instruction="more", independent=True)

    session = _session_with_ops(forever=forever)

    def node_builder(req: SpawnRequest, emitter: Operation) -> Operation:
        return Operation(operation="forever")

    builder = Builder()
    builder.add_operation("forever")
    graph = builder.get_graph()

    result = await session.flow(graph, reactive=True, node_builder=node_builder, max_spawn=5)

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
        return Operation(operation="downstream")

    builder = Builder()
    builder.add_operation("lead")
    graph = builder.get_graph()

    result = await session.flow(graph, reactive=True, node_builder=node_builder)

    assert order == ["lead", "downstream"]
    assert result["spawned_operations"] == 1


@pytest.mark.asyncio
async def test_spawn_branch_setup_fires_with_operation_and_cloned_branch():
    """A program hears of an added operation and of its cloned Branch before it starts, in time to set the
    Branch up. What it put on the operation's metadata is there."""
    order: list[str] = []

    async def spawner(**kw):
        return SpawnRequest(instruction="follow-up", independent=True)

    async def follow_up(**kw):
        order.append("follow_up")
        return "did the follow-up work"

    session = _session_with_ops(spawner=spawner, follow_up=follow_up)
    added: dict[str, Operation] = {}

    def node_builder(req: SpawnRequest, emitter: Operation) -> Operation:
        op = Operation(operation="follow_up", metadata={"spawn_id": "spawn-1"})
        added[str(op.id)] = op
        return op

    seen: list[tuple[str | None, Branch]] = []

    @session.on("flow.operation.queued")
    def set_up(event):
        if (operation := added.get(event.payload["operation"])) is not None:
            order.append("set up")
            branch = session.get_branch(event.payload["branch"])
            seen.append((operation.metadata.get("spawn_id"), branch))

    builder = Builder()
    builder.add_operation("spawner")

    result = await session.flow(builder.get_graph(), reactive=True, node_builder=node_builder)

    assert result["spawned_operations"] == 1
    assert order == ["set up", "follow_up"]
    assert len(seen) == 1
    spawn_id, branch = seen[0]
    assert spawn_id == "spawn-1"
    assert isinstance(branch, Branch)
    assert branch is not session.default_branch


@pytest.mark.asyncio
async def test_reactive_flow_notifies_for_preallocated_clone():
    """A branch clone made before the flow starts is told of exactly once."""

    async def dependent_step(**kw):
        return "done"

    session = _session_with_ops(dependent_step=dependent_step)
    builder = Builder()
    first = builder.add_operation("dependent_step")
    second = builder.add_operation("dependent_step", depends_on=[first])
    before = len(session.branches)

    await session.flow(builder.get_graph(), reactive=True)

    own = str(session.default_branch.id)
    queued = session.bus.events("flow.operation.queued")
    (cloned,) = [e for e in queued if e.payload["branch"] != own]
    assert cloned.payload["operation"] == str(second)
    assert len(session.branches) == before + 1


@pytest.mark.asyncio
async def test_reactive_flow_notifies_for_injected_clone():
    """The branch clone of an added operation is told of exactly once."""

    async def spawner(**kw):
        return SpawnRequest(instruction="follow-up", independent=True)

    async def follow_up(**kw):
        return "did the follow-up work"

    session = _session_with_ops(spawner=spawner, follow_up=follow_up)

    def node_builder(req: SpawnRequest, emitter: Operation) -> Operation:
        return Operation(operation="follow_up")

    builder = Builder()
    builder.add_operation("spawner")
    before = len(session.branches)

    result = await session.flow(builder.get_graph(), reactive=True, node_builder=node_builder)

    own = str(session.default_branch.id)
    queued = session.bus.events("flow.operation.queued")
    (cloned,) = [e for e in queued if e.payload["branch"] != own]
    assert cloned.payload["operation"] == str(result["spawned_ids"][0])
    assert len(session.branches) == before + 1


@pytest.mark.asyncio
async def test_a_completion_handler_that_raises_does_not_break_the_flow():
    """What one that listens raises is kept in `session.bus.errors` and stops nothing."""

    async def alice_turn(**kw):
        return "ok"

    session = _session_with_ops(alice_turn=alice_turn)
    builder = Builder()
    builder.add_operation("alice_turn")

    @session.on("flow.operation.completed")
    def breaks(event):
        raise RuntimeError("boom in a handler")

    result = await session.flow(builder.get_graph(), reactive=True)

    assert len(result["completed_operations"]) == 1
    (error,) = session.bus.errors
    assert "boom in a handler" in str(error)


@pytest.mark.asyncio
async def test_an_operation_already_in_the_flow_is_not_counted_as_added():
    """A node_builder that hands back an operation the flow already has adds nothing."""
    ran = []

    async def spawner(**kw):
        ran.append(True)
        return SpawnRequest(instruction="again", independent=True)

    session = _session_with_ops(spawner=spawner)
    initial = Operation(operation="spawner")

    result = await session.flow([initial], reactive=True, node_builder=lambda req, emitter: initial)

    assert ran == [True]
    assert result["spawned_operations"] == 0
    assert initial.id not in result["spawned_ids"]
    (dropped,) = result["dropped_spawns"]
    assert dropped["reason"] == "duplicate"


@pytest.mark.asyncio
async def test_builder_error_recorded_as_dropped_spawn():
    """A node_builder exception is recorded with reason + error, not just logged."""

    async def spawner(**kw):
        return SpawnRequest(instruction="x", assignee="ghost")

    def raising_builder(req: SpawnRequest, emitter: Operation) -> Operation:
        raise ValueError("unknown assignee: ghost")

    session = _session_with_ops(spawner=spawner)
    op = Operation(operation="spawner")

    result = await session.flow([op], reactive=True, node_builder=raising_builder)

    assert result["spawned_operations"] == 0
    assert result["dropped_spawns"] == [
        {
            "reason": "builder_error",
            "assignee": "ghost",
            "emitter_id": op.id,
            "error": "unknown assignee: ghost",
        }
    ]


@pytest.mark.asyncio
async def test_null_child_recorded_as_dropped_spawn():
    """A node_builder returning None is recorded, no op_id (no child was built)."""

    async def spawner(**kw):
        return SpawnRequest(instruction="x")

    session = _session_with_ops(spawner=spawner)
    op = Operation(operation="spawner")

    result = await session.flow([op], reactive=True, node_builder=lambda req, emitter: None)

    assert result["spawned_operations"] == 0
    assert result["dropped_spawns"] == [
        {"reason": "null_child", "assignee": None, "emitter_id": op.id}
    ]


@pytest.mark.asyncio
async def test_duplicate_request_recorded_as_dropped_spawn():
    """The same SpawnRequest object seen twice: first succeeds, second is a de-dup."""
    request = SpawnRequest(instruction="x", independent=True)

    async def spawner(**kw):
        return [request, request]

    async def op(**kw):
        return "ok"

    session = _session_with_ops(spawner=spawner, op=op)

    result = await session.flow(
        [Operation(operation="spawner")],
        reactive=True,
        node_builder=lambda req, emitter: Operation(operation="op"),
    )

    assert result["spawned_operations"] == 1
    dropped = [d for d in result["dropped_spawns"] if d["reason"] == "duplicate"]
    assert len(dropped) == 1
    assert "op_id" not in dropped[0]  # dropped before a child was built
    assert set(dropped[0]) == {"reason", "assignee", "emitter_id"}


@pytest.mark.parametrize("independent", [False, True])
@pytest.mark.asyncio
async def test_a_spawn_is_cloned_from_its_emitters_branch_unless_it_is_independent(independent):
    """A dependent spawn continues the branch of the node that asked for it, and an
    independent one starts from the flow's branch, here the session's default one."""

    async def asks(**kw):
        return SpawnRequest(instruction="x", independent=independent)

    async def op(**kw):
        return "ok"

    session = _session_with_ops(asks=asks, op=op)
    emitter_branch = Branch(name="emitter")
    session.include_branches(emitter_branch)

    result = await session.flow(
        [Operation(operation="asks", branch_id=emitter_branch.id)],
        reactive=True,
        node_builder=lambda req, emitter: Operation(operation="op"),
    )

    (child_id,) = result["spawned_ids"]
    clone = session.get_branch(result["operation_branches"][child_id])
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

    builder = Builder()
    builder.add_operation("plain")
    graph = builder.get_graph()

    result = await session.flow(graph, reactive=True)

    assert ran == ["plain"]
    assert result["spawned_operations"] == 0
    assert len(result["completed_operations"]) == 1


# What the bus of the Session is told of an operation that was added


@pytest.mark.asyncio
async def test_an_added_operation_is_told_once():
    async def spawner(**kw):
        return SpawnRequest(instruction="follow-up", independent=True)

    async def follow_up(**kw):
        return "done"

    session = _session_with_ops(spawner=spawner, follow_up=follow_up)

    def node_builder(req: SpawnRequest, emitter: Operation) -> Operation:
        return Operation(operation="follow_up")

    builder = Builder()
    builder.add_operation("spawner")
    graph = builder.get_graph()

    result = await session.flow(graph, reactive=True, node_builder=node_builder)

    assert result["spawned_operations"] == 1
    (told,) = session.bus.events("flow.operation.spawned")
    assert told.payload["independent"] is True
    (added,) = result["spawned_ids"]
    assert told.payload["operation"] == str(added)
    assert added not in [node.id for node in graph]  # the program's builder is left as it was


@pytest.mark.asyncio
async def test_a_handler_that_raises_changes_nothing_of_the_flow():
    async def spawner(**kw):
        return SpawnRequest(instruction="follow-up", independent=True)

    async def follow_up(**kw):
        return "done"

    session = _session_with_ops(spawner=spawner, follow_up=follow_up)

    @session.on("flow.operation.")
    async def breaks(event):
        raise RuntimeError("handler boom")

    def node_builder(req: SpawnRequest, emitter: Operation) -> Operation:
        return Operation(operation="follow_up")

    builder = Builder()
    builder.add_operation("spawner")
    graph = builder.get_graph()

    result = await session.flow(graph, reactive=True, node_builder=node_builder)

    assert result["spawned_operations"] == 1
    assert len(result["completed_operations"]) == 2
    assert len(session.bus.errors) == len(session.bus.events("flow.operation."))


# An operation added while a flow runs may not ask to inherit a conversation.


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
        child = Operation(operation="follow_up")
        if inherit:
            child.inherit_context = True
        return child

    builder = Builder()
    builder.add_operation("spawner")
    result = await asyncio.wait_for(
        session.flow(builder.get_graph(), reactive=True, node_builder=node_builder), timeout=5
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


@pytest.mark.asyncio
async def test_a_spawn_that_names_a_branch_and_asks_to_inherit_context_is_refused():
    """Refused and never scheduled, also when the operation names a branch of its own."""
    ran = []

    async def spawner(**kw):
        return SpawnRequest(instruction="follow-up", independent=True)

    async def follow_up(**kw):
        ran.append(True)

    session = _session_with_ops(spawner=spawner, follow_up=follow_up)
    named = session.new_branch(name="named")
    child = Operation(operation="follow_up", inherit_context=True, branch_id=named.id)
    emitter = Operation(operation="spawner")

    result = await session.flow([emitter], reactive=True, node_builder=lambda req, by: child)

    assert ran == []
    assert result["spawned_operations"] == 0
    assert child.id not in result["spawned_ids"]
    assert child.id not in result["operation_branches"]
    queued = session.bus.events("flow.operation.queued")
    assert [e.payload["operation"] for e in queued] == [str(emitter.id)]
    assert result["dropped_spawns"] == [
        {
            "reason": "inherit_context",
            "assignee": None,
            "emitter_id": emitter.id,
            "op_id": str(child.id),
        }
    ]


@pytest.mark.asyncio
async def test_an_escalation_retry_of_an_emitter_that_inherits_context_runs():
    """An escalation retry does not take its emitter's inherit_context, so it is not refused."""
    executed: list[str] = []

    async def cheap(instruction: str = "", **kw):
        executed.append(instruction)
        if instruction.startswith("[escalation]"):
            return "done by higher tier"
        return EscalationRequest(reason="too hard", context={"route": "higher_tier"})

    session = _session_with_ops(cheap=cheap)
    builder = Builder()
    builder.add_operation("cheap", instruction="original request")
    graph = builder.get_graph()
    (emitter,) = graph
    emitter.inherit_context = True

    result = await asyncio.wait_for(session.flow(graph, reactive=True), timeout=5)

    assert executed == ["original request", "[escalation] too hard\nOriginal: original request"]
    assert result["dropped_spawns"] == []
    assert "done by higher tier" in result["operation_results"].values()
    assert result["spawned_ids"] == [emitter.retry.id]
    assert emitter.retry.retry is None
    assert emitter.retry.inherit_context is False


@pytest.mark.parametrize("streamed", [False, True])
async def test_an_operation_added_while_a_flow_ends_is_told_cancelled(streamed):
    """One operation cancelled itself, and another asks for work as it is cancelled with it."""
    ran = []
    late = Operation(operation="late")

    async def cancels_itself(**kw):
        await asyncio.sleep(0.01)
        raise asyncio.CancelledError

    async def adds(**kw):
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            return SpawnRequest(instruction="late", independent=True)

    async def runs(**kw):
        ran.append(True)

    session = _session_with_ops(cancels_itself=cancels_itself, adds=adds, late=runs)
    graph = [
        # on one branch they would take turns
        Operation(operation=name, branch_id=session.new_branch().id)
        for name in ("cancels_itself", "adds")
    ]

    def node_builder(req: SpawnRequest, emitter: Operation) -> Operation:
        return late

    async def drive():
        if not streamed:
            await session.flow(graph, reactive=True, node_builder=node_builder)
            return
        async for _ in session.flow_stream(graph, node_builder=node_builder):
            pass

    await asyncio.wait_for(drive(), timeout=5)
    assert ran == []
    for kind in ("queued", "cancelled"):
        told = session.bus.events(f"flow.operation.{kind}")
        assert [e.payload["operation"] for e in told].count(str(late.id)) == 1
    assert late.execution.status == EventStatus.CANCELLED
