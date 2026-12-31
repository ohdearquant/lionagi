# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""What the events of a flow say of an operation: one name from beginning to end, and exactly one ending
after it was told as queued, across success, failure, skipping and cancellation."""

from __future__ import annotations

import asyncio

import pytest

from lionagi import Branch, Operation, Session
from lionagi.protocols.generic.event import EventStatus
from lionagi.runtime.runstore import StoreError
from lionagi.testing import TestBranch


def _session_with_ops(**ops):
    """A Session whose default branch resolves the given named operations."""
    session = Session()
    branch = Branch(name="root")
    session.include_branches(branch)
    session.default_branch = branch
    for name, fn in ops.items():
        session.register_operation(name, fn)
    return session


def _events_of(session, operation):
    events = session.bus.events("flow.operation.")
    return [e for e in events if e.payload["operation"] == str(operation.id)]


def _statuses(session, operation) -> list[str]:
    return [e.kind.removeprefix("flow.operation.") for e in _events_of(session, operation)]


# one identity from queued to the end


@pytest.mark.asyncio
async def test_an_operation_without_a_name_keeps_the_beginning_of_its_id_in_every_event():
    async def work(**kw):
        return "ok"

    session = _session_with_ops(work=work)
    op = Operation(operation="work")

    await session.flow([op])

    events = _events_of(session, op)
    assert [e.payload["name"] for e in events] == [str(op.id)[:8]] * 3
    assert {e.payload["branch"] for e in events[1:]} == {str(session.default_branch.id)}


# exactly one terminal event after every start


@pytest.mark.asyncio
async def test_success_path_emits_exactly_one_terminal_signal():
    async def work(**kw):
        return "ok"

    session = _session_with_ops(work=work)
    op = Operation(operation="work")

    await session.flow([op])

    terminal = [s for s in _statuses(session, op) if s in ("completed", "failed")]
    assert terminal == ["completed"]


@pytest.mark.asyncio
async def test_failure_path_emits_exactly_one_terminal_signal():
    async def work(**kw):
        raise RuntimeError("operation-level failure")

    session = _session_with_ops(work=work)
    op = Operation(operation="work")

    await session.flow([op])

    terminal = [s for s in _statuses(session, op) if s in ("completed", "failed")]
    assert terminal == ["failed"]


@pytest.mark.asyncio
async def test_cancelled_after_start_emits_exactly_one_cancelled_signal():
    """A CancelledError from the operation closes what was started as cancelled, rather than borrowing
    failed or leaving it running."""

    async def work(**kw):
        raise asyncio.CancelledError

    session = _session_with_ops(work=work)
    op = Operation(operation="work")

    await asyncio.wait_for(session.flow([op]), timeout=5)

    assert _statuses(session, op) == ["queued", "started", "cancelled"]
    assert op.status == EventStatus.CANCELLED


@pytest.mark.asyncio
async def test_abandonment_unexpected_flow_error_after_start_emits_one_terminal():
    """An error of the flow's own after "started", here an operation the Branch does not have, closes what
    was started with exactly one "failed", and does not come out of the flow."""
    session = _session_with_ops()
    op = Operation(operation="no_such_operation")

    result = await asyncio.wait_for(session.flow([op]), timeout=5)

    assert _statuses(session, op) == ["queued", "started", "failed"]
    assert op.id in result["operation_results"]


@pytest.mark.asyncio
async def test_an_operation_that_never_started_is_not_told_as_failed_when_the_flow_fails(
    monkeypatch,
):
    session = Session(default_branch=TestBranch.from_text("ok", name="worker"))
    one = Operation(operation="communicate", parameters={"instruction": "one"})
    two = Operation(
        operation="communicate", parameters={"instruction": "two"}, depends_on=(one.id,)
    )

    async def full(run, **how):
        raise StoreError("the disk is full", "invalid")

    monkeypatch.setattr(session.store, "open", full)

    with pytest.raises(StoreError, match="the disk is full"):
        await asyncio.wait_for(session.flow([one, two]), timeout=5)

    assert _statuses(session, two) == ["queued", "cancelled"]
    assert two.status == EventStatus.CANCELLED


async def _cancel_while_one_waits(session, graph, started):
    task = asyncio.create_task(session.flow(graph))
    await asyncio.wait_for(started.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_op_cancelled_before_it_starts_still_emits_a_cancelled_terminal():
    """An operation that waits for another when the flow is cancelled has not started, and is still told as
    over."""
    started = asyncio.Event()

    async def holds(**kw):
        started.set()
        await asyncio.Event().wait()

    async def work(**kw):  # pragma: no cover - it never starts
        raise AssertionError("must not run")

    session = _session_with_ops(holds=holds, work=work)
    first = Operation(operation="holds")
    op = Operation(operation="work", depends_on=(first.id,))

    await _cancel_while_one_waits(session, [first, op], started)

    assert _statuses(session, op) == ["queued", "cancelled"]
    assert op.execution.status == EventStatus.CANCELLED


@pytest.mark.asyncio
async def test_an_operation_that_is_over_is_not_told_again_when_the_flow_is_cancelled():
    started = asyncio.Event()

    async def work(**kw):
        return "ok"

    async def holds(**kw):
        started.set()
        await asyncio.Event().wait()

    session = _session_with_ops(holds=holds, work=work)
    op = Operation(operation="work")
    then = Operation(operation="holds", depends_on=(op.id,))

    await _cancel_while_one_waits(session, [op, then], started)

    assert _statuses(session, op) == ["queued", "started", "completed"]
    assert _statuses(session, then) == ["queued", "started", "cancelled"]


# skipped is its own terminal outcome, not a failure


@pytest.mark.asyncio
async def test_gate_skipped_node_emits_skipped_not_failed_on_progress():
    """An operation whose condition says no is told as skipped, and the events agree with what the flow
    returns."""

    async def first(**kw):
        return "first ok"

    async def never(**kw):  # pragma: no cover - the point is that it never runs
        raise AssertionError("gated node must not execute")

    session = _session_with_ops(first=first, never=never)
    ran = Operation(operation="first")
    gated = Operation(operation="never", depends_on=(ran.id,), when=lambda results, context: False)

    result = await session.flow([ran, gated], parallel=False)

    statuses = _statuses(session, gated)
    assert "skipped" in statuses, f"gated node was never announced as skipped: {statuses}"
    assert "failed" not in statuses, (
        f"a node a condition passed over must not be announced as failed: {statuses}"
    )
    assert gated.id in result["skipped_operations"]
    assert gated.id not in result["failed_operations"]


# an operation already terminal on arrival must still be answered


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
    """An operation that is already over when a flow is given it gets an ending that carries the outcome it
    holds. Every operation is told as queued, so one that is passed over in silence would read as pending
    for good."""

    async def work(**kw):  # pragma: no cover - a terminal op must not re-execute
        raise AssertionError("an already-terminal operation must not run again")

    session = _session_with_ops(work=work)
    op = Operation(operation="work")
    op.execution.status = status

    await session.flow([op], parallel=False)

    statuses = _statuses(session, op)
    assert statuses == ["queued", expected], (
        f"a pre-{expected} operation was announced {statuses}; it must be "
        f'answered with "{expected}" rather than left sitting at "queued"'
    )


@pytest.mark.asyncio
async def test_preterminal_cancelled_is_announced_with_its_own_outcome():
    async def work(**kw):  # pragma: no cover - a terminal op must not re-execute
        raise AssertionError("an already-terminal operation must not run again")

    session = _session_with_ops(work=work)
    op = Operation(operation="work")
    op.execution.status = EventStatus.CANCELLED

    await session.flow([op], parallel=False)

    statuses = _statuses(session, op)
    assert statuses == ["queued", "cancelled"], (
        f"cancelled must leave the queued lane under its own word, got {statuses}"
    )


@pytest.mark.asyncio
async def test_run_cancelled_before_any_operation_task_exists_still_settles_every_node():
    """The flow is cancelled once its operations are told as queued and before any of their tasks has had
    a turn. Each is still told as over."""
    ran = []

    async def work(**kw):
        ran.append(True)

    session = _session_with_ops(work=work)
    ops = [Operation(operation="work") for _ in range(3)]

    @session.on("flow.operation.queued")
    def cancel_the_flow(event):
        if event.payload["operation"] == str(ops[-1].id):
            asyncio.current_task().cancel()

    task = asyncio.create_task(session.flow(ops))
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=5)

    assert ran == []
    for op in ops:
        assert _statuses(session, op) == ["queued", "cancelled"], (
            f"node {str(op.id)[:8]} was left at {_statuses(session, op)} with nothing further coming"
        )
