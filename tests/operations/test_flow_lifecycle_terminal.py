# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Lifecycle telemetry corrections: one stable identity across queued/started/
terminal signals, and exactly one terminal on_progress emission after every
"started" across success, failure, cancellation, and abandonment.

Regression guards for the root cause traced in signal_root_cause.md: a node
built without ``reference_id`` was announced under the UUID prefix at queued
time and under the branch name at started time, and a cancelled or otherwise
abandoned operation never reached a terminal on_progress call at all — the
graph rendered it as running forever.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from lionagi.ln.concurrency import CapacityLimiter
from lionagi.operations.flow import DependencyAwareExecutor
from lionagi.operations.node import Operation
from lionagi.protocols.graph.graph import Graph
from lionagi.protocols.types import EventStatus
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


class _ProgressLog:
    """Captures on_progress(op_id, name, status, elapsed) calls in order."""

    def __init__(self):
        self.calls: list[tuple[str, str, str, float]] = []

    def __call__(self, op_id: str, name: str, status: str, elapsed: float) -> None:
        self.calls.append((op_id, name, status, elapsed))

    def statuses_for(self, op_id: str) -> list[str]:
        return [c[2] for c in self.calls if c[0] == op_id]

    def names_for(self, op_id: str) -> list[str]:
        return [c[1] for c in self.calls if c[0] == op_id]


# queued/started identity agreement (reference_id fix)


@pytest.mark.asyncio
async def test_executor_raw_callback_diverges_without_reference_id_pre_fix_symptom():
    """Pins the pre-fix symptom at its source, one layer below the signal bus:
    the raw ``DependencyAwareExecutor.on_progress`` callback itself falls back
    to the UUID prefix at queued time and the branch name at started time when
    no ``reference_id`` is set on the node. This is exactly why an unfixed CLI
    call site (no ``node_id=``) produced two different names — the bus-level
    override in ``flow_signals`` only works because the CLI fix populates
    ``reference_id`` in the first place."""

    async def work(**kw):
        return "ok"

    session = _session_with_ops(work=work)
    graph = Graph()
    op = Operation(operation="work", parameters={})
    graph.add_node(op)

    log = _ProgressLog()
    executor = DependencyAwareExecutor(session=session, graph=graph, max_concurrent=10)
    executor.on_progress = log
    await executor.execute()

    op_id = str(op.id)
    names = log.names_for(op_id)
    assert names[0] == op_id[:8], "queued falls back to the UUID prefix without reference_id"
    assert names[1] == "root", "started falls back to branch.name without reference_id"
    assert names[0] != names[1]


# exactly one terminal signal after every start


@pytest.mark.asyncio
async def test_success_path_emits_exactly_one_terminal_signal():
    async def work(**kw):
        return "ok"

    session = _session_with_ops(work=work)
    graph = Graph()
    op = Operation(operation="work", parameters={})
    graph.add_node(op)

    log = _ProgressLog()
    executor = DependencyAwareExecutor(session=session, graph=graph, max_concurrent=10)
    executor.on_progress = log
    await executor.execute()

    op_id = str(op.id)
    terminal = [s for s in log.statuses_for(op_id) if s in ("completed", "failed")]
    assert terminal == ["completed"]


@pytest.mark.asyncio
async def test_failure_path_emits_exactly_one_terminal_signal():
    async def work(**kw):
        raise RuntimeError("operation-level failure")

    session = _session_with_ops(work=work)
    graph = Graph()
    op = Operation(operation="work", parameters={})
    graph.add_node(op)

    log = _ProgressLog()
    executor = DependencyAwareExecutor(session=session, graph=graph, max_concurrent=10)
    executor.on_progress = log
    await executor.execute()

    op_id = str(op.id)
    terminal = [s for s in log.statuses_for(op_id) if s in ("completed", "failed")]
    assert terminal == ["failed"]


@pytest.mark.asyncio
async def test_cancelled_after_start_emits_exactly_one_cancelled_signal():
    """CancelledError during invoke() closes the started identity as
    cancelled, rather than borrowing failed or leaving the node running."""

    async def work(**kw):
        return "unused"

    session = _session_with_ops(work=work)
    graph = Graph()
    op = Operation(operation="work", parameters={})
    graph.add_node(op)

    log = _ProgressLog()
    executor = DependencyAwareExecutor(session=session, graph=graph, max_concurrent=10)
    executor.on_progress = log
    executor.operation_branches[op.id] = session.default_branch

    object.__setattr__(op, "invoke", AsyncMock(side_effect=asyncio.CancelledError()))
    limiter = CapacityLimiter(10)

    with pytest.raises(asyncio.CancelledError):
        await executor._execute_operation(op, limiter)

    op_id = str(op.id)
    assert log.statuses_for(op_id) == ["started", "cancelled"]
    assert executor.completion_events[op.id].is_set()


@pytest.mark.asyncio
async def test_operation_returning_cancelled_status_emits_cancelled_signal():
    """An operation can settle as CANCELLED without raising out of invoke().

    That normal-return path still owes the graph a terminal cancellation.
    """

    async def work(**kw):
        return "unused"

    session = _session_with_ops(work=work)
    graph = Graph()
    op = Operation(operation="work", parameters={})
    graph.add_node(op)

    log = _ProgressLog()
    executor = DependencyAwareExecutor(session=session, graph=graph, max_concurrent=10)
    executor.on_progress = log
    executor.operation_branches[op.id] = session.default_branch

    async def cancel_without_raising():
        op.execution.status = EventStatus.CANCELLED

    object.__setattr__(op, "invoke", AsyncMock(side_effect=cancel_without_raising))
    await executor._execute_operation(op, CapacityLimiter(10))

    assert log.statuses_for(str(op.id)) == ["started", "cancelled"]


@pytest.mark.asyncio
async def test_abandonment_unexpected_flow_error_after_start_emits_one_terminal():
    """An unexpected flow-level error after "started" (not an operation-level
    failure — those are caught inside Event.invoke() and become the normal
    FAILED path) must still close the started identity with exactly one
    terminal "failed" signal, and must not propagate out of
    _execute_operation (matching the existing defensive-net contract)."""

    async def work(**kw):
        return "unused"

    session = _session_with_ops(work=work)
    graph = Graph()
    op = Operation(operation="work", parameters={})
    graph.add_node(op)

    log = _ProgressLog()
    executor = DependencyAwareExecutor(session=session, graph=graph, max_concurrent=10)
    executor.on_progress = log
    executor.operation_branches[op.id] = session.default_branch

    object.__setattr__(
        op, "invoke", AsyncMock(side_effect=RuntimeError("unexpected flow-level bug"))
    )
    limiter = CapacityLimiter(10)

    await executor._execute_operation(op, limiter)  # must not raise

    op_id = str(op.id)
    assert log.statuses_for(op_id) == ["started", "failed"]
    assert executor.completion_events[op.id].is_set()
    assert op.id in executor.results


@pytest.mark.asyncio
async def test_never_started_op_gets_no_failed_terminal_from_safety_net():
    """The abandonment safety net must not report a *failure* for an operation
    that never reached "started", so an unexpected flow-level error never
    fabricates an outcome for work that never began. Cancellation is the
    deliberate exception and passes ``require_started=False``: see
    test_op_cancelled_before_it_starts_still_emits_a_cancelled_terminal."""

    async def work(**kw):
        return "ok"

    session = _session_with_ops(work=work)
    graph = Graph()
    op = Operation(operation="work", parameters={})
    graph.add_node(op)

    log = _ProgressLog()
    executor = DependencyAwareExecutor(session=session, graph=graph, max_concurrent=10)
    executor.on_progress = log

    assert op.id not in executor._started_ops
    executor._emit_abandoned_terminal(op)

    assert log.calls == []


@pytest.mark.asyncio
async def test_op_cancelled_before_it_starts_still_emits_a_cancelled_terminal():
    """An operation cancelled while parked on the pause gate has not started,
    and used to get no terminal at all.

    That leaves it showing whatever it last reported for the rest of the run.
    Here it reported "paused", so a reader watching the graph sees a node
    holding a live state it is no longer in, with nothing further coming. The
    op is held at the gate rather than at the limiter or a dependency wait
    because all three are the same pre-start window and this is the one whose
    consequence is directly observable: it announces itself first.
    """

    async def work(**kw):
        return "ok"

    session = _session_with_ops(work=work)
    graph = Graph()
    op = Operation(operation="work", parameters={})
    graph.add_node(op)

    log = _ProgressLog()
    executor = DependencyAwareExecutor(session=session, graph=graph, max_concurrent=10)
    executor.on_progress = log
    executor.operation_branches[op.id] = session.default_branch

    paused = asyncio.Event()
    original_emit_paused = executor._emit_paused

    def _emit_paused_and_signal(operation):
        original_emit_paused(operation)
        paused.set()

    executor._emit_paused = _emit_paused_and_signal
    executor.pause()

    limiter = CapacityLimiter(10)
    task = asyncio.create_task(executor._execute_operation(op, limiter))

    # Wait for the op to actually reach the gate. Cancelling before it parks
    # would test a different window and could pass without the fix.
    await asyncio.wait_for(paused.wait(), timeout=5)
    assert op.id not in executor._started_ops, "the op must not have started"

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    op_id = str(op.id)
    assert log.statuses_for(op_id) == ["cancelled"], (
        f"expected one cancelled terminal, got {log.statuses_for(op_id)}"
    )
    assert op.execution.status == EventStatus.CANCELLED


@pytest.mark.asyncio
async def test_emit_terminal_once_is_idempotent_across_call_sites():
    """Two independent exit paths racing to close out the same operation
    (e.g. the normal FAILED branch and a safety net) must produce exactly
    one terminal on_progress call — the first one wins."""

    async def work(**kw):
        return "ok"

    session = _session_with_ops(work=work)
    graph = Graph()
    op = Operation(operation="work", parameters={})
    graph.add_node(op)

    log = _ProgressLog()
    executor = DependencyAwareExecutor(session=session, graph=graph, max_concurrent=10)
    executor.on_progress = log

    executor._emit_terminal_once(op, "analyst", "completed", 1.0, False)
    executor._emit_terminal_once(op, "analyst", "failed", 2.0, False)

    op_id = str(op.id)
    assert log.statuses_for(op_id) == ["completed"]


# skipped is its own terminal outcome, not a failure


def _skip_graph():
    """A two-node graph whose second node is gated off by a false edge condition."""
    from lionagi.operations.node import Operation
    from lionagi.protocols.graph.edge import Edge, EdgeCondition

    class AlwaysFalseCondition(EdgeCondition):
        async def apply(self, context: dict) -> bool:
            return False

    ran = Operation(operation="first", parameters={})
    gated = Operation(operation="never", parameters={})
    graph = Graph()
    graph.add_node(ran)
    graph.add_node(gated)
    graph.add_edge(Edge(head=ran.id, tail=gated.id, condition=AlwaysFalseCondition()))
    return graph, ran, gated


@pytest.mark.asyncio
async def test_gate_skipped_node_emits_skipped_not_failed_on_progress():
    """The raw executor callback must announce a gated-off node as "skipped".

    The rollup already told these apart (skipped_operations vs
    failed_operations), but the on_progress stream did not: the skip path had
    no "skipped" status to pass, so it passed "failed" and every consumer
    reading the callback saw a deliberate skip as an error.
    """
    from lionagi.operations.flow import flow

    async def first(**kw):
        return "first ok"

    async def never(**kw):  # pragma: no cover - the point is that it never runs
        raise AssertionError("gated node must not execute")

    session = _session_with_ops(first=first, never=never)
    graph, _ran, gated = _skip_graph()
    log = _ProgressLog()

    result = await flow(session, graph, parallel=False, verbose=False, on_progress=log)

    gated_id = str(gated.id)
    statuses = log.statuses_for(gated_id)
    assert "skipped" in statuses, f"gated node was never announced as skipped: {statuses}"
    assert "failed" not in statuses, (
        f"a node an edge condition passed over must not be announced as failed: {statuses}"
    )
    # The rollup and the callback must agree about the same node.
    assert gated.id in result["skipped_operations"]
    assert gated.id not in result["failed_operations"]


# an operation already terminal on arrival must still be answered


def _one_op_graph(status):
    """A single-node graph whose only operation is already terminal on arrival.

    This is the shape a resumed run replays: work an earlier attempt finished
    arrives carrying its outcome, so the executor short-circuits it.
    """
    op = Operation(operation="work", parameters={})
    op.execution.status = status
    graph = Graph()
    graph.add_node(op)
    return graph, op


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (EventStatus.COMPLETED, "completed"),
        (EventStatus.FAILED, "failed"),
        (EventStatus.SKIPPED, "skipped"),
    ],
)
@pytest.mark.asyncio
async def test_preterminal_op_is_announced_with_its_own_outcome(status, expected):
    """An operation that is already terminal when the flow reaches it gets a
    terminal announcement carrying the outcome it actually holds.

    Every node is announced "queued" up front, so short-circuiting without an
    announcement leaves the node announced and never answered — it reads as
    still-pending work forever. That is a different defect from announcing the
    wrong word, and it is not fixed by adding vocabulary, because the emitter
    on this path was never reached at all.
    """
    from lionagi.operations.flow import flow

    async def work(**kw):  # pragma: no cover - a terminal op must not re-execute
        raise AssertionError("an already-terminal operation must not run again")

    session = _session_with_ops(work=work)
    graph, op = _one_op_graph(status)
    log = _ProgressLog()

    await flow(session, graph, parallel=False, verbose=False, on_progress=log)

    statuses = log.statuses_for(str(op.id))
    assert statuses == ["queued", expected], (
        f"a pre-{expected} operation was announced {statuses}; it must be "
        f'answered with "{expected}" rather than left sitting at "queued"'
    )


@pytest.mark.asyncio
async def test_preterminal_cancelled_is_announced_with_its_own_outcome():
    """A resumed CANCELLED node answers its earlier queued announcement with
    its real terminal outcome, without being misreported as failed/skipped."""
    from lionagi.operations.flow import flow

    async def work(**kw):  # pragma: no cover - a terminal op must not re-execute
        raise AssertionError("an already-terminal operation must not run again")

    session = _session_with_ops(work=work)
    graph, op = _one_op_graph(EventStatus.CANCELLED)
    log = _ProgressLog()

    await flow(session, graph, parallel=False, verbose=False, on_progress=log)

    statuses = log.statuses_for(str(op.id))
    assert statuses == ["queued", "cancelled"], (
        f"cancelled must leave the queued lane under its own word, got {statuses}"
    )


@pytest.mark.asyncio
async def test_run_cancelled_before_any_operation_task_exists_still_settles_every_node():
    """Cancelling the run itself, in the window after nodes are announced and
    before the executor creates their tasks.

    The per-operation cancellation handler lives inside ``_execute_operation``,
    so a cancellation that lands before any operation task exists reaches none
    of them. Every node had already been announced "queued", so each one holds
    that state for the rest of the run with nothing further coming.

    The window is held open by replacing the fan-out with one that never
    creates operation tasks. That is exactly the condition under test -- the
    run is cancelled while no operation has been reached -- and it is the only
    way to hold it open deterministically, since the real fan-out closes it
    as fast as the scheduler allows.
    """

    async def work(**kw):
        return "ok"

    session = _session_with_ops(work=work)
    graph = Graph()
    ops = [Operation(operation="work", parameters={}) for _ in range(3)]
    for op in ops:
        graph.add_node(op)

    log = _ProgressLog()
    executor = DependencyAwareExecutor(session=session, graph=graph, max_concurrent=10)
    executor.on_progress = log
    for op in ops:
        executor.operation_branches[op.id] = session.default_branch

    fanned_out = asyncio.Event()

    async def _never_starts_anything(_nodes, _fn, **_kw):
        fanned_out.set()
        await asyncio.sleep(30)

    executor._alcall = _never_starts_anything

    task = asyncio.create_task(executor.execute())
    await asyncio.wait_for(fanned_out.wait(), timeout=5)
    # Control: the nodes really were announced, and really did not start, so
    # the assertions below are about the cancellation and not about a run that
    # never got going.
    for op in ops:
        assert log.statuses_for(str(op.id)) == ["queued"]
        assert op.id not in executor._started_ops

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    for op in ops:
        assert log.statuses_for(str(op.id)) == ["queued", "cancelled"], (
            f"node {str(op.id)[:8]} was left at "
            f"{log.statuses_for(str(op.id))} with nothing further coming"
        )
