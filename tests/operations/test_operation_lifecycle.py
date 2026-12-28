# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""The execution state an Operation keeps: `invoke` runs its `_invoke` once and records how it went."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest

from lionagi.operations.node import Operation
from lionagi.protocols.generic import element as element_mod
from lionagi.protocols.generic.event import EventStatus, Execution


class _Succeeds(Operation):
    operation: str = "succeeds"

    async def _invoke(self):
        return "ok"


class _Fails(Operation):
    operation: str = "fails"

    async def _invoke(self) -> None:
        raise ValueError("boom")


class _Waits(Operation):
    operation: str = "waits"

    async def _invoke(self):
        await asyncio.sleep(10)


def test_a_new_operation_is_pending_with_no_response():
    op = Operation(operation="chat")
    assert op.status == EventStatus.PENDING
    assert op.response is None
    assert isinstance(op.execution, Execution)


def test_the_status_setter_takes_a_value_or_its_name_and_refuses_others():
    op = Operation(operation="chat")
    op.status = EventStatus.PROCESSING
    assert op.status == EventStatus.PROCESSING
    op.status = "completed"
    assert op.status == EventStatus.COMPLETED
    with pytest.raises(ValueError):
        op.status = "not-a-real-status"
    with pytest.raises(ValueError):
        op.status = 3


def test_the_execution_is_saved_as_a_dict():
    op = Operation(operation="chat")
    op.execution.status = EventStatus.COMPLETED
    op.execution.response = {"result": "success"}
    saved = op.model_dump()
    assert saved["execution"]["status"] == "completed"
    assert saved["execution"]["response"] == {"result": "success"}


def test_an_operation_given_a_failed_execution_reads_as_failed():
    op = Operation(operation="chat", execution=Execution(status=EventStatus.FAILED, error="e"))
    assert op.status == EventStatus.FAILED
    assert op.execution.error == "e"


def test_an_operation_is_not_made_again_from_a_dict():
    with pytest.raises(NotImplementedError):
        Operation.from_dict({})


async def test_success_moves_pending_to_completed_and_keeps_the_response():
    op = _Succeeds()
    await op.invoke()
    assert op.status == EventStatus.COMPLETED
    assert op.response == "ok"
    assert op.execution.error is None


async def test_the_body_runs_while_the_status_is_processing():
    seen = []

    class _Looks(Operation):
        operation: str = "looks"

        async def _invoke(self):
            seen.append(self.status)

    await _Looks().invoke()
    assert seen == [EventStatus.PROCESSING]


async def test_a_failure_is_the_error_of_the_operation_and_is_not_raised():
    op = _Fails()
    await op.invoke()
    assert op.status == EventStatus.FAILED
    assert isinstance(op.execution.error, ValueError)
    assert "boom" in str(op.execution.error)
    assert op.execution.duration >= 0


@pytest.mark.parametrize("kind", [_Succeeds, _Fails])
async def test_invoke_runs_the_body_once(kind):
    calls = []

    class _Counts(kind):
        async def _invoke(self):
            calls.append(1)
            return await super()._invoke()

    op = _Counts()
    await op.invoke()
    status, duration = op.status, op.execution.duration
    await op.invoke()
    assert calls == [1]
    assert (op.status, op.execution.duration) == (status, duration)


async def test_the_duration_is_measured_on_the_clock_of_the_operation(monkeypatch):
    clock = iter((100.0, 100.05))
    monkeypatch.setattr(
        "lionagi.operations.node.ln.now_utc",
        lambda: datetime.fromtimestamp(next(clock), tz=UTC),
    )
    op = _Succeeds()
    await op.invoke()
    assert op.execution.duration == pytest.approx(0.05)


async def test_a_cancellation_is_recorded_and_raised():
    op = _Waits()
    task = asyncio.create_task(op.invoke())
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert op.status == EventStatus.CANCELLED
    assert isinstance(op.execution.error, asyncio.CancelledError)


@pytest.mark.parametrize(
    "status",
    [
        EventStatus.COMPLETED,
        EventStatus.FAILED,
        EventStatus.CANCELLED,
        EventStatus.ABORTED,
        EventStatus.SKIPPED,
    ],
)
async def test_the_completion_event_is_set_by_every_ending(status):
    op = Operation(operation="chat")
    waiting = op.completion_event
    assert not waiting.is_set()
    op.status = status
    assert waiting.is_set()


async def test_the_completion_event_asked_for_after_the_end_is_already_set():
    op = _Succeeds()
    await op.invoke()
    assert op.completion_event.is_set()


async def test_the_completion_event_is_not_set_while_running():
    op = Operation(operation="chat")
    op.status = EventStatus.PROCESSING
    assert not op.completion_event.is_set()


def test_created_at_is_stamped_when_the_operation_is_made(monkeypatch):
    t0 = datetime(2024, 6, 1, 12, 0, 0, tzinfo=UTC)
    t1 = datetime(2024, 6, 1, 12, 0, 5, tzinfo=UTC)
    monkeypatch.setattr(element_mod, "now_utc", lambda: t0)
    first = Operation(operation="chat")
    monkeypatch.setattr(element_mod, "now_utc", lambda: t1)
    second = Operation(operation="chat")
    assert (first.created_at, second.created_at) == (t0.timestamp(), t1.timestamp())
