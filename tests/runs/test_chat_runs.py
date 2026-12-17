# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Each counted call on a Branch that is not part of another is one Run (ADR-0123 Amendment 2).

A flow is one such call on its root Branch, so the operations it dispatches there borrow its
Run.
"""

from __future__ import annotations

import asyncio
import importlib
import warnings
from unittest.mock import AsyncMock

import pytest

from lionagi._runs.chat import ChatRuns
from lionagi._runs.memory import InMemoryRunRepository
from lionagi.operations.flow import flow, flow_stream
from lionagi.operations.node import Operation
from lionagi.protocols.graph.graph import Graph
from lionagi.session.session import Session
from lionagi.testing import TestBranch as ScriptedBranch

STREAMS = ("run", "ReActStream")
FLOWS = ("flow", "Session.flow", "flow_stream", "Session.flow_stream")


class _Recorded(InMemoryRunRepository):
    """An in-memory repository that remembers the Runs it created, in order."""

    def __init__(self) -> None:
        super().__init__()
        self.created: list[str] = []
        self.finalize_error: BaseException | None = None

    async def create(self, spec):
        record = await super().create(spec)
        self.created.append(record.run_id)
        return record

    async def finalize(self, terminal):
        if self.finalize_error is not None:
            raise self.finalize_error
        return await super().finalize(terminal)

    async def records(self):
        return [await self.get(run_id) for run_id in self.created]


def _branch(*texts: str):
    branch = ScriptedBranch.from_text(list(texts) or ["hello"])
    repository = _Recorded()
    branch._chat_runs = ChatRuns(repository)
    return branch, repository


def _chat_operation(monkeypatch, operation) -> None:
    module = importlib.import_module("lionagi.operations.chat.chat")
    monkeypatch.setattr(module, "chat", operation)


def _streams(monkeypatch, error: BaseException | None = None) -> None:
    react = importlib.import_module("lionagi.operations.ReAct.ReAct")
    run = importlib.import_module("lionagi.operations.run.run")

    async def steps(branch, *_, **__):
        yield "first"
        yield "second"
        if error is not None:
            raise error

    monkeypatch.setattr(react, "ReActStream", steps)
    monkeypatch.setattr(react, "prepare_react_kw", lambda branch, instruct, **_: {})
    monkeypatch.setattr(run, "run", steps)


def _ending(record) -> tuple[str, str, str, str]:
    outcome = record.outcome
    return (record.status, outcome.acceptance, outcome.quality, outcome.reason_code)


async def _until(predicate) -> None:
    for _ in range(10_000):
        if predicate():
            return
        await asyncio.sleep(0)
    raise AssertionError("the condition never held")


async def test_a_returned_chat_is_one_completed_run():
    branch, repository = _branch("hello")
    assert await branch.chat("go") == "hello"
    (record,) = await repository.records()
    assert _ending(record) == ("completed", "not_applicable", "full", "chat_returned")
    assert record.created_at <= record.started_at <= record.ended_at
    assert record.outcome.evidence_refs == ()


async def test_each_independent_chat_is_a_new_run_with_its_own_invocation():
    branch, repository = _branch("one", "two")
    await branch.chat("first")
    await branch.chat("second")
    first, second = await repository.records()
    assert first.run_id != second.run_id
    assert first.invocation_id != second.invocation_id
    assert first.status == second.status == "completed"


@pytest.mark.parametrize("name", ["chat_and_record", "communicate", "operate"])
async def test_calls_made_inside_an_admitted_chat_borrow_its_run(name):
    branch, repository = _branch("hello", "unused")
    kwargs: dict = {"instruction": "go"}
    if name in ("communicate", "operate"):
        kwargs["skip_validation"] = True
    await getattr(branch, name)(**kwargs)
    (record,) = await repository.records()
    assert record.status == "completed"


async def test_a_branch_binds_its_own_in_memory_repository_at_its_first_chat():
    branch = ScriptedBranch.from_text(["hello"])
    other = ScriptedBranch.from_text(["hello"])
    assert branch._chat_runs is None
    await branch.chat("go")
    await other.chat("go")
    repository = branch._chat_runs.repository
    assert type(repository) is InMemoryRunRepository
    assert repository.durable is False
    assert other._chat_runs.repository is not repository


@pytest.mark.parametrize(
    ("error", "ending"),
    [
        (ValueError("provider down"), ("failed", "chat_raised")),
        (TimeoutError("deadline passed"), ("timed_out", "chat_timed_out")),
    ],
)
async def test_a_chat_that_raises_ends_its_run_and_raises_the_same_error(
    monkeypatch, error, ending
):
    async def raising(*_, **__):
        raise error

    _chat_operation(monkeypatch, raising)
    branch, repository = _branch()
    with pytest.raises(type(error)) as raised:
        await branch.chat("go")
    assert raised.value is error
    (record,) = await repository.records()
    assert _ending(record) == (ending[0], "not_applicable", "indeterminate", ending[1])
    assert branch._running_calls == 0


async def test_a_cancelled_chat_ends_its_run_cancelled(monkeypatch):
    started = asyncio.Event()

    async def held(*_, **__):
        started.set()
        await asyncio.Event().wait()

    _chat_operation(monkeypatch, held)
    branch, repository = _branch()
    task = asyncio.create_task(branch.chat("go"))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    (record,) = await repository.records()
    assert _ending(record) == ("cancelled", "not_applicable", "indeterminate", "chat_cancelled")
    assert branch._running_calls == 0


async def test_a_run_that_cannot_be_created_stops_the_chat_before_any_work(monkeypatch):
    calls: list[str] = []

    async def operation(*_, **__):
        calls.append("chat")
        return "hello"

    async def refuse(spec):
        raise OSError("store unavailable")

    _chat_operation(monkeypatch, operation)
    branch, repository = _branch()
    repository.create = refuse
    with pytest.raises(OSError, match="store unavailable"):
        await branch.chat("go")
    assert calls == []
    assert branch._running_calls == 0


async def test_a_failed_terminal_write_never_replaces_the_chat_error(monkeypatch):
    error = ValueError("provider down")

    async def raising(*_, **__):
        raise error

    _chat_operation(monkeypatch, raising)
    branch, repository = _branch()
    repository.finalize_error = RuntimeError("store lost")
    with pytest.raises(ValueError) as raised:
        await branch.chat("go")
    assert raised.value is error
    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None
    assert getattr(raised.value, "__notes__", None) is None
    assert branch._running_calls == 0


async def test_a_failed_terminal_write_after_a_returned_chat_is_raised():
    branch, repository = _branch("hello")
    repository.finalize_error = RuntimeError("store lost")
    with pytest.raises(RuntimeError, match="store lost"):
        await branch.chat("go")
    assert branch._running_calls == 0


async def test_an_overlap_refused_as_an_error_creates_no_run(monkeypatch):
    gate = asyncio.Event()

    async def held(*_, **__):
        await gate.wait()
        return "hello"

    _chat_operation(monkeypatch, held)
    branch, repository = _branch()
    running = asyncio.create_task(branch.chat("first"))
    await _until(lambda: len(repository.created) == 1)
    with warnings.catch_warnings():
        warnings.simplefilter("error", FutureWarning)
        with pytest.raises(FutureWarning, match="one at a time"):
            await branch.chat("second")
    assert len(repository.created) == 1
    gate.set()
    await running


@pytest.mark.parametrize("name", STREAMS)
async def test_a_stream_is_one_run_from_its_first_step_until_it_is_exhausted(monkeypatch, name):
    _streams(monkeypatch)
    branch, repository = _branch()
    stream = getattr(branch, name)(instruction="go")
    assert repository.created == []
    assert [item async for item in stream] == ["first", "second"]
    (record,) = await repository.records()
    assert _ending(record) == ("completed", "not_applicable", "full", "chat_returned")


@pytest.mark.parametrize("name", STREAMS)
async def test_a_stream_that_raises_ends_its_run_failed(monkeypatch, name):
    error = ValueError("stream broke")
    _streams(monkeypatch, error)
    branch, repository = _branch()
    with pytest.raises(ValueError) as raised:
        async for _ in getattr(branch, name)(instruction="go"):
            pass
    assert raised.value is error
    (record,) = await repository.records()
    assert _ending(record) == ("failed", "not_applicable", "indeterminate", "chat_raised")


@pytest.mark.parametrize("name", STREAMS)
async def test_a_stream_closed_before_it_is_exhausted_ends_its_run_cancelled(monkeypatch, name):
    _streams(monkeypatch)
    branch, repository = _branch()
    stream = getattr(branch, name)(instruction="go")
    assert await stream.__anext__() == "first"
    await stream.aclose()
    (record,) = await repository.records()
    assert _ending(record) == ("cancelled", "not_applicable", "indeterminate", "stream_closed")
    assert branch._running_calls == 0


@pytest.mark.parametrize("name", STREAMS)
async def test_gap_an_abandoned_stream_keeps_its_run_running_until_it_is_closed(monkeypatch, name):
    """Known gap: a stream that took a step and is then neither exhausted nor closed keeps
    its Run ``running``. Nothing ends it until the stream is closed or finalized."""
    _streams(monkeypatch)
    branch, repository = _branch()
    stream = getattr(branch, name)(instruction="go")
    await stream.__anext__()
    for _ in range(10):
        await asyncio.sleep(0)
    (record,) = await repository.records()
    assert record.status == "running"
    await stream.aclose()
    (record,) = await repository.records()
    assert record.status == "cancelled"


@pytest.mark.parametrize("name", STREAMS)
def test_a_stream_left_open_ends_its_run_when_its_loop_shuts_down(monkeypatch, name):
    _streams(monkeypatch)
    branch, repository = _branch()
    kept = []

    async def take_one_step() -> None:
        stream = getattr(branch, name)(instruction="go")
        kept.append(stream)
        await stream.__anext__()

    asyncio.run(take_one_step())
    (record,) = asyncio.run(repository.records())
    assert _ending(record) == ("cancelled", "not_applicable", "indeterminate", "stream_closed")
    assert branch._running_calls == 0


def _two_root_operations() -> Graph:
    graph = Graph()
    for number in range(2):
        graph.add_node(Operation(operation="chat", parameters={"instruction": f"task {number}"}))
    return graph


async def _flow(session: Session, graph: Graph, entry: str):
    if entry == "flow":
        return await flow(session, graph, parallel=True)
    if entry == "Session.flow":
        return await session.flow(graph, parallel=True)
    stream = flow_stream(session, graph) if entry == "flow_stream" else session.flow_stream(graph)
    return [event async for event in stream]


@pytest.mark.parametrize("entry", FLOWS)
async def test_a_flow_with_two_root_operations_is_one_run_and_a_chat_inside_writes_none(entry):
    branch, repository = _branch(*["hello"] * 4)
    reply = branch.chat_model.invoke
    inside: list[str] = []

    async def invoke(*args, **kwargs):
        if not inside:
            inside.append("started")
            inside.append(await branch.chat("a chat inside the first operation"))
        return await reply(*args, **kwargs)

    branch.chat_model.invoke = AsyncMock(side_effect=invoke)
    await _flow(Session(default_branch=branch), _two_root_operations(), entry)
    assert inside == ["started", "hello"]
    assert branch.chat_model.invoke.await_count == 3
    (record,) = await repository.records()
    assert _ending(record) == ("completed", "not_applicable", "full", "chat_returned")
    assert branch._running_calls == 0

    await branch.chat("after the flow")
    first, after = await repository.records()
    assert first.run_id == record.run_id
    assert after.status == "completed"
