# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""An Operation: what it names, what it calls in a flow, and the state of its execution."""

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import get_args
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from pydantic import BaseModel

from lionagi import Branch, Operation, Session
from lionagi.operations.node import BranchOperations
from lionagi.protocols.generic import element
from lionagi.protocols.generic.element import Element
from lionagi.protocols.generic.event import EventStatus, Execution


class OpParams(BaseModel):
    instruction: str
    count: int = 1
    enabled: bool = True


async def succeeds():
    return "ok"


async def fails():
    raise ValueError("boom")


def _session(*functions, **named):
    session = Session()
    for name, function in {f.__name__: f for f in functions}.items() | named.items():
        session.register_operation(name, function)
    return session


def test_every_operation_it_may_name_is_a_method_of_a_new_branch():
    operations = set(get_args(BranchOperations))
    assert {"run", "chat_and_record"} <= operations
    assert [name for name in operations if Branch().get_operation(name) is None] == []


def test_a_new_operation_is_pending_and_has_nothing_yet():
    op = Operation(operation="chat")
    assert isinstance(op, Element) and isinstance(op.execution, Execution)
    assert (op.operation, op.parameters, op.branch_id, op.response) == ("chat", {}, None, None)
    assert op.status == EventStatus.PENDING


def test_its_time_is_when_it_was_made(monkeypatch):
    at = datetime(2024, 6, 1, 12, tzinfo=UTC)
    monkeypatch.setattr(element, "now_utc", lambda: at)
    assert Operation(operation="chat").created_at == at.timestamp()


def test_its_branch_may_be_named_by_text_and_be_taken_away():
    op, uid = Operation(operation="chat"), "12345678-1234-4678-9234-567812345678"
    for given in (uid, UUID(uid), None):
        op.branch_id = given
        assert op.branch_id == (given and UUID(uid))
    assert op.metadata == {}


def test_the_status_setter_takes_a_value_or_its_name_and_refuses_others():
    op = Operation(operation="chat")
    op.status = EventStatus.PROCESSING
    assert op.status == EventStatus.PROCESSING
    op.status = "completed"
    assert op.status == EventStatus.COMPLETED
    for wrong in ("not-a-real-status", 3):
        with pytest.raises(ValueError):
            op.status = wrong


@pytest.mark.parametrize("parameters", [{"instruction": "hi"}, OpParams(instruction="hi")])
def test_it_is_saved_with_its_execution_and_without_its_arguments(parameters):
    execution = Execution(status=EventStatus.FAILED, response={"result": 1}, error="e")
    op = Operation(operation="operate", parameters=parameters, execution=execution)
    assert op.parameters == parameters and type(op.parameters) is type(parameters)
    assert (op.status, op.execution.error) == (EventStatus.FAILED, "e")

    saved = op.model_dump()
    assert saved["operation"] == "operate" and "parameters" not in saved
    assert saved["execution"]["status"] == "failed"
    assert saved["execution"]["response"] == {"result": 1}
    with pytest.raises(NotImplementedError):
        Operation.from_dict(saved)


@pytest.mark.parametrize("own", [True, False], ids=["method-of-the-branch", "registered"])
@pytest.mark.parametrize(
    ("parameters", "called"),
    [
        ({"instruction": "hi"}, {"instruction": "hi"}),
        (OpParams(instruction="hi", count=3), {"instruction": "hi", "count": 3, "enabled": True}),
    ],
    ids=["dict", "model"],
)
async def test_a_flow_calls_what_it_names_with_its_arguments(monkeypatch, own, parameters, called):
    method = AsyncMock(return_value="answer")
    if own:
        monkeypatch.setattr(Branch, "operate", method)
    session = Session() if own else _session(translate=method)
    op = Operation(
        operation="operate" if own else "translate", parameters=parameters, metadata={"mine": 1}
    )
    await session.flow([op])

    method.assert_called_once_with(**called)
    assert (op.status, op.response) == (EventStatus.COMPLETED, "answer")
    assert op.execution.error is None
    assert op.branch_id == session.default_branch.id
    assert op.metadata == {"mine": 1}  # the program's own: the flow writes none


async def test_the_context_of_an_operation_is_joined_with_the_one_of_the_flow():
    async def tells(context):
        return context

    first = Operation(operation="tells", parameters={"context": {"own": 1}})
    second = Operation(operation="tells", depends_on=(first.id,))
    await _session(tells).flow([first, second], context={"shared": 2})
    assert first.response == {"own": 1, "shared": 2}
    assert second.response == {"shared": 2, f"{first.id}_result": first.response}


async def test_what_streams_gives_the_list_of_what_it_gave(monkeypatch):
    async def stream(**given):
        for n in range(3):
            yield f"{given['query']} {n}"

    monkeypatch.setattr(Branch, "ReActStream", staticmethod(stream))
    op = Operation(operation="ReActStream", parameters={"query": "part"})
    await Session().flow([op])
    assert (op.status, op.response) == (EventStatus.COMPLETED, ["part 0", "part 1", "part 2"])


async def test_a_name_that_nothing_has_is_a_failure():
    op = Operation(operation="no_such_operation")
    await Session().flow([op])
    assert op.status == EventStatus.FAILED
    assert "Unsupported operation type" in str(op.execution.error)


async def test_operations_that_wait_for_nothing_run_together():
    inside, all_in = [], asyncio.Event()

    async def meets(n):
        inside.append(op_of[n].status)
        if len(inside) == 5:
            all_in.set()
        await asyncio.wait_for(all_in.wait(), 5)
        return n

    op_of = [Operation(operation="meets", parameters={"n": n}) for n in range(5)]
    await _session(meets).flow(op_of)
    assert inside == [EventStatus.PROCESSING] * 5
    assert [op.response for op in op_of] == list(range(5))


async def test_a_failure_is_the_error_of_the_operation_and_is_not_raised():
    op = Operation(operation="fails")
    await _session(fails).flow([op])
    assert op.status == EventStatus.FAILED and op.response is None
    assert isinstance(op.execution.error, ValueError) and "boom" in str(op.execution.error)
    assert op.execution.duration >= 0


@pytest.mark.parametrize("body", [succeeds, fails])
async def test_it_runs_once_in_however_many_flows(body):
    calls = []

    async def counts():
        calls.append(1)
        return await body()

    session = _session(counts)
    op = Operation(operation="counts")
    await session.flow([op])
    status, duration = op.status, op.execution.duration
    await session.flow([op])
    assert calls == [1]
    assert (op.status, op.execution.duration) == (status, duration)


async def test_the_duration_is_measured_on_the_clock_of_the_flow(monkeypatch):
    clock = iter((100.0, 100.25, 100.25))
    monkeypatch.setattr(
        "lionagi.operations.flow.time", SimpleNamespace(monotonic=lambda: next(clock))
    )
    op = Operation(operation="succeeds")
    await _session(succeeds).flow([op])
    assert op.execution.duration == pytest.approx(0.25)


async def test_a_cancellation_is_recorded_and_raised():
    started = asyncio.Event()

    async def waits():
        started.set()
        await asyncio.Event().wait()

    op = Operation(operation="waits")
    task = asyncio.create_task(_session(waits).flow([op]))
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert op.status == EventStatus.CANCELLED
    assert isinstance(op.execution.error, asyncio.CancelledError)
