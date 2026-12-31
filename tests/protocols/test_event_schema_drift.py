# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""``EventStatus`` (``lionagi.protocols.generic.event``) and a flow's ``FlowEvent``
(``lionagi.operations.flow``) keep their shape: a field renamed or removed, or an enum member
dropped, is a deliberate edit of the tables here (ADR-0003)."""

from __future__ import annotations

import dataclasses

import pytest

from lionagi import Operation, Session
from lionagi.operations.flow import FlowEvent
from lionagi.protocols.generic.event import EventStatus

# 1. EventStatus vocabulary + transition invariants (ADR-0003)

EXPECTED_EVENT_STATUS_VALUES = (
    "pending",
    "processing",
    "completed",
    "failed",
    "skipped",
    "cancelled",
    "aborted",
)

EXPECTED_EVENT_STATUS_TERMINAL = frozenset(
    {"completed", "failed", "cancelled", "aborted", "skipped"}
)


def test_event_status_vocabulary_golden():
    assert tuple(EventStatus.allowed()) == EXPECTED_EVENT_STATUS_VALUES


async def _answers() -> str:
    return "ok"


def _session(function) -> Session:
    session = Session()
    session.register_operation("test", function)
    return session


@pytest.mark.asyncio
async def test_event_status_terminal_set_golden():
    """A flow runs no operation that is in a terminal state, and each in any other."""
    session = _session(_answers)
    not_run = set()
    for status in EventStatus:
        ev = Operation(operation="test")
        ev.status = status
        await session.flow([ev])
        if ev.response != "ok":
            not_run.add(status.value)
    assert not_run == EXPECTED_EVENT_STATUS_TERMINAL


@pytest.mark.asyncio
async def test_event_status_transition_pending_to_processing_to_completed():
    seen = []

    async def body():
        # Observed from inside the running body: the flow must have already
        # flipped PENDING -> PROCESSING before calling it.
        seen.append(ev.status)
        return "ok"

    ev = Operation(operation="test")
    assert ev.status == EventStatus.PENDING
    await _session(body).flow([ev])
    assert seen == [EventStatus.PROCESSING]
    assert ev.status == EventStatus.COMPLETED
    assert ev.response == "ok"


@pytest.mark.asyncio
async def test_event_status_transition_pending_to_processing_to_failed():
    async def body():
        raise RuntimeError("boom")

    ev = Operation(operation="test")
    await _session(body).flow([ev])
    assert ev.status == EventStatus.FAILED
    assert ev.execution.error is not None


@pytest.mark.asyncio
async def test_event_invoke_is_noop_once_non_pending():
    """An operation that has run is not run again, whichever flow it is given to. Pinning this so
    a refactor that drops the guard (e.g. allowing silent re-execution / re-emission of terminal
    signals) is caught here."""
    calls = []

    async def body():
        calls.append(1)
        return "first"

    session = _session(body)
    ev = Operation(operation="test")
    await session.flow([ev])
    await session.flow([ev])
    assert len(calls) == 1
    assert ev.status == EventStatus.COMPLETED


def test_event_status_setter_rejects_unknown_value():
    ev = Operation(operation="test")
    with pytest.raises(ValueError):
        ev.status = "not-a-real-status"


# 2. FlowEvent shape (lionagi/operations/flow.py)

EXPECTED_FLOW_EVENT_FIELDS = ("operation_id", "name", "status", "result", "spawned")
EXPECTED_FLOW_EVENT_STATUS_VALUES = frozenset({"completed", "failed", "skipped", "cancelled"})


def test_flow_event_field_set_golden():
    assert dataclasses.is_dataclass(FlowEvent)
    actual = tuple(f.name for f in dataclasses.fields(FlowEvent))
    assert actual == EXPECTED_FLOW_EVENT_FIELDS


@pytest.mark.parametrize("status", sorted(EXPECTED_FLOW_EVENT_STATUS_VALUES))
def test_flow_event_constructible_per_documented_status(status):
    ev = FlowEvent(operation_id="op-1", name="op", status=status, result=None)
    assert ev.status == status
    assert ev.ok == (status == "completed")
