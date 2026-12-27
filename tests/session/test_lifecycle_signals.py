# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Tests for the per-node lifecycle signal contract (ADR-0033): lane_for projection, new signal types, engine bridge, reactive injection."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest import mock

import pytest

from lionagi.session.signal import (
    GateDenied,
    MessageAdded,
    NodeAwaitingApproval,
    NodeCancelled,
    NodeCompleted,
    NodeEscalated,
    NodeFailed,
    NodePaused,
    NodeQueued,
    NodeSkipped,
    NodeStarted,
    RunEnd,
    RunFailed,
    RunStart,
    Signal,
    StructuredOutput,
    lane_for,
)

# lane_for unit tests


def test_lane_for_empty_stream():
    assert lane_for([]) == "queued"


def test_lane_for_non_state_bearing_only():
    assert lane_for([GateDenied(), MessageAdded()]) == "queued"


def test_lane_for_queued():
    assert lane_for([NodeQueued(op_id="a", name="a")]) == "queued"


def test_lane_for_running_via_node_started():
    assert lane_for([NodeStarted(op_id="a", name="a")]) == "running"


def test_lane_for_running_via_run_start():
    assert lane_for([RunStart()]) == "running"


def test_lane_for_awaiting_approval():
    assert lane_for([NodeStarted(), NodeAwaitingApproval()]) == "awaiting_approval"


def test_lane_for_paused():
    assert lane_for([NodeStarted(), NodePaused()]) == "paused"


def test_lane_for_paused_resets_to_running_on_node_started():
    """NodeStarted after NodePaused resets the lane to running (resume + execution began)."""
    signals = [NodeStarted(), NodePaused(), NodeStarted()]
    assert lane_for(signals) == "running"


def test_lane_for_succeeded_via_node_completed():
    assert lane_for([NodeStarted(), NodeCompleted()]) == "succeeded"


def test_lane_for_succeeded_via_run_end():
    assert lane_for([RunStart(), RunEnd()]) == "succeeded"


def test_lane_for_failed_via_node_failed():
    assert lane_for([NodeStarted(), NodeFailed()]) == "failed"


def test_lane_for_failed_via_run_failed():
    assert lane_for([RunStart(), RunFailed()]) == "failed"


def test_lane_for_escalated_via_node_escalated():
    sig = NodeEscalated(op_id="x", name="x", reason="out of depth", route="give_up")
    assert lane_for([NodeStarted(), sig]) == "escalated"


def test_lane_for_escalated_via_structured_output():
    """StructuredOutput carrying an EscalationRequest projects to 'escalated'."""
    from lionagi.protocols.flow_requests import EscalationRequest

    req = EscalationRequest(reason="too hard")
    so = StructuredOutput(data=req)
    assert lane_for([NodeStarted(), so]) == "escalated"


def test_lane_for_fyi_help_signal_via_node_escalated_is_not_terminal():
    """A soft ('fyi') help signal is informational only — it must not pin
    the node into the terminal 'escalated' lane (urgency reconciliation:
    urgency='blocked' is the only urgency that projects to 'escalated')."""
    from lionagi.protocols.flow_requests import EscalationRequest

    req = EscalationRequest(reason="fyi", urgency="fyi")
    sig = NodeEscalated(op_id="x", name="x", reason="fyi", route="notify", escalation_request=req)
    # lane stays at the last real state ('running'), not pinned to 'escalated'.
    assert lane_for([NodeStarted(), sig]) == "running"


def test_lane_for_fyi_help_signal_via_structured_output_is_not_terminal():
    from lionagi.protocols.flow_requests import EscalationRequest

    req = EscalationRequest(reason="fyi", urgency="fyi")
    so = StructuredOutput(data=req)
    # lane stays at the last real state ('running'), not pinned to 'escalated'.
    assert lane_for([NodeStarted(), so]) == "running"


def test_lane_for_blocked_help_signal_via_node_escalated_is_terminal():
    """urgency='blocked' (explicit or default) still projects to 'escalated' —
    this preserves the original give_up/higher_tier behavior exactly."""
    from lionagi.protocols.flow_requests import EscalationRequest

    req = EscalationRequest(reason="blocked", urgency="blocked")
    sig = NodeEscalated(
        op_id="x", name="x", reason="blocked", route="give_up", escalation_request=req
    )
    assert lane_for([NodeStarted(), sig]) == "escalated"


def test_lane_for_terminal_sticky_succeeded():
    signals = [NodeStarted(), NodeCompleted(), NodeFailed()]
    assert lane_for(signals) == "succeeded"


def test_lane_for_terminal_sticky_failed():
    signals = [NodeStarted(), NodeFailed(), NodeCompleted()]
    assert lane_for(signals) == "failed"


def test_lane_for_terminal_sticky_escalated():
    esc = NodeEscalated(op_id="x", name="x", reason="r", route="give_up")
    signals = [NodeStarted(), esc, NodeAwaitingApproval()]
    assert lane_for(signals) == "escalated"


def test_lane_for_terminal_sticky_ignores_paused():
    """A stray NodePaused after a terminal state (e.g. a late-arriving signal) is ignored."""
    signals = [NodeStarted(), NodeCompleted(), NodePaused()]
    assert lane_for(signals) == "succeeded"


def test_lane_for_retry_reset_from_succeeded():
    signals = [NodeStarted(), NodeCompleted(), NodeQueued()]
    assert lane_for(signals) == "queued"


def test_lane_for_retry_reset_from_failed_via_node_started():
    signals = [NodeStarted(), NodeFailed(), NodeStarted()]
    assert lane_for(signals) == "running"


def test_lane_for_latest_wins_in_non_terminal():
    signals = [NodeQueued(), NodeStarted(), NodeAwaitingApproval()]
    assert lane_for(signals) == "awaiting_approval"


def test_lane_for_full_happy_path_sequence():
    """queued → running → succeeded sequence."""
    signals = [NodeQueued(), NodeStarted(), NodeCompleted()]
    for i, (sig, expected) in enumerate(
        zip(
            [signals[:1], signals[:2], signals[:3]],
            ["queued", "running", "succeeded"],
        )
    ):
        assert lane_for(sig) == expected, f"step {i}"


# New signal type tests


def test_node_queued_fields():
    sig = NodeQueued(op_id="abc", name="myop")
    assert sig.op_id == "abc"
    assert sig.name == "myop"
    assert sig.elapsed == 0.0


def test_node_awaiting_approval_fields():
    sig = NodeAwaitingApproval(op_id="x", name="gate-op", reason="human review required")
    assert sig.reason == "human review required"


def test_node_paused_fields():
    sig = NodePaused(op_id="z", name="blocked-op")
    assert sig.op_id == "z"
    assert sig.name == "blocked-op"


def test_node_escalated_fields():
    sig = NodeEscalated(op_id="y", name="op", reason="too hard", route="higher_tier")
    assert sig.route == "higher_tier"
    assert sig.escalation_request is None  # optional


def test_node_escalated_with_request():
    from lionagi.protocols.flow_requests import EscalationRequest

    req = EscalationRequest(reason="no capacity")
    sig = NodeEscalated(
        op_id="y", name="op", reason="no capacity", route="give_up", escalation_request=req
    )
    assert sig.escalation_request is req


def test_node_escalated_request_not_payload_matched():
    """escalation_request in a named field must NOT re-trigger the bus handler.

    The observer matches on Signal.data (the generic payload field). Storing
    the EscalationRequest in a separate named field prevents re-fire.
    """
    from lionagi.protocols.flow_requests import EscalationRequest

    req = EscalationRequest(reason="test")
    sig = NodeEscalated(op_id="z", name="z", reason="test", route="give_up", escalation_request=req)
    # Signal.data must NOT be an EscalationRequest — that would re-match the handler.
    assert not isinstance(sig.data, EscalationRequest)


# Engine bridge: NodeQueued emitted via run_dag


# End-to-end projection: collect signals, project lanes, assert sequence


# Reactive injection: injected children also get NodeQueued


# Skipped nodes project to 'failed' lane


# execute_stream subscribes via the public observer property


@pytest.mark.asyncio
async def test_execute_stream_subscribes_spawn_via_public_observer(monkeypatch):
    """execute_stream receives SpawnRequests even when _observer was None before run.

    The public observer property is a lazy-init that always returns a SessionObserver.
    If execute_stream used the private _observer attribute it would return None when
    the session was built without prior observer access, silently dropping reactive
    spawns. This test verifies the spawn is received via a behavioral check.
    """
    from lionagi.operations import flow_stream
    from lionagi.operations.builder import OperationGraphBuilder
    from lionagi.operations.node import Operation, create_operation
    from lionagi.protocols.flow_requests import SpawnRequest
    from lionagi.session.branch import Branch
    from lionagi.session.session import Session

    executed: list[str] = []

    async def spawner(**kw):
        executed.append("spawner")
        return SpawnRequest(instruction="follow-up", independent=True)

    async def follow_up(**kw):
        executed.append("follow_up")
        return "done"

    session = Session()
    branch = Branch(name="root")
    session.include_branches(branch)
    session.default_branch = branch
    session.register_operation("spawner", spawner)
    session.register_operation("follow_up", follow_up)

    # Forcibly clear _observer to simulate an uninitialised private attr.
    # getattr(session, '_observer', None) would return None here; but
    # session.observer (the property) lazily recreates it — the correct path.
    session._observer = None

    def node_builder(req: SpawnRequest, emitter: Operation) -> Operation:
        return create_operation("follow_up", parameters={})

    builder = OperationGraphBuilder()
    builder.add_operation("spawner")
    graph = builder.get_graph()

    events = []
    async for ev in flow_stream(session, graph, node_builder=node_builder):
        events.append(ev)

    assert "follow_up" in executed, (
        "execute_stream did not receive the SpawnRequest — "
        "it may have fallen back to _observer (None) instead of the public property"
    )
    assert any(e.spawned for e in events)


# Export contract


def test_session_package_exports_new_symbols():
    """New symbols are re-exported from lionagi.session."""
    import lionagi.session as sess

    for name in (
        "NodeQueued",
        "NodeCancelled",
        "NodeAwaitingApproval",
        "NodeEscalated",
        "NodeLifecycleState",
        "lane_for",
    ):
        assert hasattr(sess, name), f"lionagi.session missing {name}"


def test_lane_for_skipped():
    """A gated-off node is terminal but not an error."""
    assert (
        lane_for([NodeQueued(op_id="a", name="a"), NodeSkipped(op_id="a", name="a")]) == "skipped"
    )


def test_lane_for_skipped_is_sticky():
    """Terminal lanes are sticky: a stray later signal must not un-skip a node."""
    assert (
        lane_for([NodeSkipped(op_id="a", name="a"), NodeCompleted(op_id="a", name="a")])
        == "skipped"
    )


def test_lane_for_skipped_resets_on_a_genuine_retry():
    """...but an explicit re-queue/re-start does reset it, same as every other terminal."""
    assert (
        lane_for([NodeSkipped(op_id="a", name="a"), NodeStarted(op_id="a", name="a")]) == "running"
    )


def test_lane_for_cancelled_is_distinct_terminal_and_retryable():
    cancelled = NodeCancelled(op_id="a", name="a")
    assert lane_for([NodeQueued(op_id="a", name="a"), cancelled]) == "cancelled"
    assert lane_for([cancelled, NodeCompleted(op_id="a", name="a")]) == "cancelled"
    assert lane_for([cancelled, NodeStarted(op_id="a", name="a")]) == "running"


# A second pass over an already-run graph must not replay its terminal events
