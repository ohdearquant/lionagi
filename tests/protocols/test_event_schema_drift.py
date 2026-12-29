# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""``EventStatus`` (``lionagi.protocols.generic.event``) and the flow executor's ``FlowEvent``
(``lionagi.operations.flow``) keep their shape: a field renamed or removed, or an enum member
dropped, is a deliberate edit of the tables here (ADR-0003)."""

from __future__ import annotations

import dataclasses

import pytest

from lionagi.operations.flow import FlowEvent
from lionagi.operations.node import Operation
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


def test_event_status_terminal_set_golden():
    actual = frozenset(s.value for s in Operation._TERMINAL_STATUSES)
    assert actual == EXPECTED_EVENT_STATUS_TERMINAL


class _DummyEvent(Operation):
    operation: str = "test"

    async def _invoke(self):
        # Observed from inside the running body: invoke() must have already
        # flipped PENDING -> PROCESSING before dispatching to _invoke().
        assert self.status == EventStatus.PROCESSING
        return "ok"


class _FailingEvent(Operation):
    operation: str = "test"

    async def _invoke(self):
        raise RuntimeError("boom")


@pytest.mark.asyncio
async def test_event_status_transition_pending_to_processing_to_completed():
    ev = _DummyEvent()
    assert ev.status == EventStatus.PENDING
    await ev.invoke()
    assert ev.status == EventStatus.COMPLETED
    assert ev.response == "ok"


@pytest.mark.asyncio
async def test_event_status_transition_pending_to_processing_to_failed():
    ev = _FailingEvent()
    await ev.invoke()
    assert ev.status == EventStatus.FAILED
    assert ev.execution.error is not None


@pytest.mark.asyncio
async def test_event_invoke_is_noop_once_non_pending():
    """The transition rule enforced in Operation.invoke() --
    `if self.execution.status != PENDING: return` -- means invoke() only
    runs _invoke() once. Pinning this so a refactor that drops the guard
    (e.g. allowing silent re-execution / re-emission of terminal signals)
    is caught here."""
    calls = []

    class _CountingEvent(Operation):
        operation: str = "test"

        async def _invoke(self):
            calls.append(1)
            return "first"

    ev = _CountingEvent()
    await ev.invoke()
    await ev.invoke()
    assert len(calls) == 1
    assert ev.status == EventStatus.COMPLETED


def test_event_status_setter_rejects_unknown_value():
    ev = _DummyEvent()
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
