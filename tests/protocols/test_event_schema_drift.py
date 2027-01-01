# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""``EventStatus`` (``lionagi.protocols.generic.event``) and a flow's ``FlowEvent``
(``lionagi.operations.node``) keep their shape: a field renamed or removed, or an enum member
dropped, is a deliberate edit of the tables here (ADR-0003)."""

from __future__ import annotations

import dataclasses

import pytest

from lionagi import Operation, Session
from lionagi.operations.node import FlowEvent
from lionagi.protocols.generic.event import EventStatus

# 1. EventStatus vocabulary (ADR-0003)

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
