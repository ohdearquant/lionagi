# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""A call that starts on a Branch while another is still running on it warns.

lionagi 2.0.0 runs the independent calls on one Branch one at a time. Until then the second
of two overlapping calls emits a FutureWarning that names the line which started it. A call
made inside a running call on the same Branch is part of that call and never warns.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import warnings
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from lionagi.operations._overlap import _OVERLAP_WARNING
from lionagi.operations.flow import flow, flow_stream
from lionagi.operations.node import Operation
from lionagi.protocols.graph.graph import Graph
from lionagi.session.branch import Branch
from lionagi.session.session import Session
from lionagi.testing import TestBranch as ScriptedBranch

OVERLAP_TEXT = (
    "A chat started on a Branch while another was still running on it. lionagi 2.0.0 runs "
    "chats on one Branch one at a time; await the first call, or use a separate Branch for "
    "concurrent work."
)

COUNTED = ("chat", "chat_and_record", "communicate", "operate", "ReAct", "run", "ReActStream")
STREAMS = ("run", "ReActStream")


def _line(marker: str) -> int:
    lines = Path(__file__).read_text(encoding="utf-8").splitlines()
    hits = [number for number, text in enumerate(lines, 1) if text.rstrip().endswith(marker)]
    assert len(hits) == 1, (marker, hits)
    return hits[0]


class _Rig:
    """Holds every model call and faked operation on its Branches until ``gate`` is set.

    chat, chat_and_record, communicate and operate run their real code down to a mocked model
    whose call waits on the gate; ReAct, ReActStream, run and act are replaced by fakes that
    wait on it the same way.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.gate = asyncio.Event()
        self.entered = 0
        self.fail: BaseException | None = None
        self.inside: Callable[[Branch], Awaitable[Any]] | None = None

        react = importlib.import_module("lionagi.operations.ReAct.ReAct")
        run = importlib.import_module("lionagi.operations.run.run")
        act = importlib.import_module("lionagi.operations.act.act")

        async def fake_react(branch, instruct, return_analysis=False, **_):
            await self.hold(branch)
            return "react"

        async def fake_stream(branch, *_, **__):
            await self.hold(branch)
            yield "first"
            await self.hold(branch)
            yield "second"

        async def fake_act(branch, **_):
            await self.hold(branch)
            return []

        monkeypatch.setattr(react, "ReAct", fake_react)
        monkeypatch.setattr(react, "ReActStream", fake_stream)
        monkeypatch.setattr(react, "prepare_react_kw", lambda branch, instruct, **_: {})
        monkeypatch.setattr(run, "run", fake_stream)
        monkeypatch.setattr(act, "act", fake_act)
        monkeypatch.setattr(act, "prepare_act_kw", lambda branch, **_: {})

    async def hold(self, branch: Branch) -> None:
        self.entered += 1
        inside, self.inside = self.inside, None
        if inside is not None:
            await inside(branch)
        if self.fail is not None:
            raise self.fail
        await self.gate.wait()

    def branch(self) -> Branch:
        branch = ScriptedBranch.from_text(["hello"] * 8)
        reply = branch.chat_model.invoke

        async def invoke(*args, **kwargs):
            await self.hold(branch)
            return await reply(*args, **kwargs)

        branch.chat_model.invoke = AsyncMock(side_effect=invoke)
        return branch

    async def entered_at_least(self, count: int) -> None:
        for _ in range(10_000):
            if self.entered >= count:
                return
            await asyncio.sleep(0)
        raise AssertionError(f"{self.entered} held calls, expected at least {count}")


async def _call(branch: Branch, name: str) -> None:
    kwargs: dict[str, Any] = {"instruction": "go"}
    if name in ("communicate", "operate"):
        kwargs["skip_validation"] = True
    if name in STREAMS:
        async for _ in getattr(branch, name)(**kwargs):  # the second call starts here: stream
            pass
    else:
        await getattr(branch, name)(**kwargs)  # the second call starts here: await


def _overlaps(record: list[warnings.WarningMessage]) -> list[warnings.WarningMessage]:
    return [w for w in record if str(w.message) == OVERLAP_TEXT]


@contextlib.contextmanager
def _recorded(action: str = "always"):
    with warnings.catch_warnings(record=True) as record:
        warnings.simplefilter(action)
        yield record


def test_the_warning_text_is_the_released_text():
    assert _OVERLAP_WARNING == OVERLAP_TEXT


@pytest.mark.parametrize("second", COUNTED)
@pytest.mark.parametrize("first", COUNTED)
async def test_a_second_call_started_while_the_first_runs_warns_at_its_line(
    monkeypatch, first, second
):
    rig = _Rig(monkeypatch)
    branch = rig.branch()
    first_task = asyncio.create_task(_call(branch, first))
    await rig.entered_at_least(1)
    with _recorded() as record:
        second_task = asyncio.create_task(_call(branch, second))
        await rig.entered_at_least(2)
    rig.gate.set()
    await asyncio.gather(first_task, second_task)

    (warning,) = _overlaps(record)
    assert warning.category is FutureWarning
    assert Path(warning.filename).resolve() == Path(__file__).resolve()
    marker = "stream" if second in STREAMS else "await"
    assert warning.lineno == _line(f"# the second call starts here: {marker}")
    assert branch._running_calls == 0


@pytest.mark.parametrize("name", COUNTED)
async def test_calls_one_after_another_never_warn(monkeypatch, name):
    rig = _Rig(monkeypatch)
    rig.gate.set()
    branch = rig.branch()
    with _recorded() as record:
        await _call(branch, name)
        await _call(branch, name)
    assert _overlaps(record) == []
    assert branch._running_calls == 0


@pytest.mark.parametrize("outer", COUNTED)
async def test_a_call_made_inside_a_running_call_is_part_of_it(monkeypatch, outer):
    rig = _Rig(monkeypatch)
    rig.gate.set()
    branch = rig.branch()
    replies = []

    async def inside(held: Branch) -> None:
        replies.append(await held.chat("inner"))

    rig.inside = inside
    with _recorded() as record:
        await _call(branch, outer)
    assert replies == ["hello"]
    assert _overlaps(record) == []
    assert branch._running_calls == 0


async def test_a_custom_operation_counts_through_the_first_call_it_reaches(monkeypatch):
    rig = _Rig(monkeypatch)
    branch = rig.branch()

    async def summarize(on: Branch) -> Any:
        await asyncio.sleep(0)
        return await on.communicate("sum up", skip_validation=True)  # custom operation line

    running = asyncio.create_task(branch.chat("first"))
    await rig.entered_at_least(1)
    with _recorded() as record:
        custom = asyncio.create_task(summarize(branch))
        await rig.entered_at_least(2)
    rig.gate.set()
    await asyncio.gather(running, custom)

    (warning,) = _overlaps(record)
    assert warning.lineno == _line("# custom operation line")


async def test_act_is_not_counted_as_the_first_call_or_the_second(monkeypatch):
    rig = _Rig(monkeypatch)
    branch = rig.branch()
    request = {"function": "lookup", "arguments": {}}
    with _recorded() as record:
        acting = asyncio.create_task(branch.act(request))
        await rig.entered_at_least(1)
        chatting = asyncio.create_task(branch.chat("go"))
        await rig.entered_at_least(2)
        acting_again = asyncio.create_task(branch.act(request))
        await rig.entered_at_least(3)
        rig.gate.set()
        await asyncio.gather(acting, chatting, acting_again)
    assert _overlaps(record) == []
    assert branch._running_calls == 0


async def test_calls_on_separate_branches_never_warn(monkeypatch):
    rig = _Rig(monkeypatch)
    left, right = rig.branch(), rig.branch()
    with _recorded() as record:
        tasks = [asyncio.create_task(_call(b, "chat")) for b in (left, right)]
        await rig.entered_at_least(2)
        rig.gate.set()
        await asyncio.gather(*tasks)
    assert _overlaps(record) == []


@pytest.mark.parametrize("name", COUNTED)
async def test_a_failed_call_is_no_longer_counted(monkeypatch, name):
    rig = _Rig(monkeypatch)
    branch = rig.branch()
    rig.fail = RuntimeError("provider down")
    with pytest.raises(RuntimeError, match="provider down"):
        await _call(branch, name)
    assert branch._running_calls == 0


@pytest.mark.parametrize("name", COUNTED)
async def test_a_cancelled_call_is_no_longer_counted(monkeypatch, name):
    rig = _Rig(monkeypatch)
    branch = rig.branch()
    task = asyncio.create_task(_call(branch, name))
    await rig.entered_at_least(1)
    assert branch._running_calls >= 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert branch._running_calls == 0


async def test_an_overlap_raised_as_an_error_leaves_the_running_call_counted(monkeypatch):
    rig = _Rig(monkeypatch)
    branch = rig.branch()
    running = asyncio.create_task(branch.chat("first"))
    await rig.entered_at_least(1)
    with warnings.catch_warnings():
        warnings.simplefilter("error", FutureWarning)
        with pytest.raises(FutureWarning, match="one at a time"):
            await branch.chat("second")
    assert branch._running_calls == 1
    rig.gate.set()
    await running
    assert branch._running_calls == 0


@pytest.mark.parametrize("name", STREAMS)
async def test_a_chat_in_the_loop_body_of_a_stream_is_a_second_call(monkeypatch, name):
    rig = _Rig(monkeypatch)
    rig.gate.set()
    branch = rig.branch()
    items = []
    with _recorded() as record:
        async for item in getattr(branch, name)(instruction="go"):
            items.append(item)
            await branch.chat("between steps")
    assert items == ["first", "second"]
    assert len(_overlaps(record)) == 2

    with _recorded() as record:
        await branch.chat("after the stream is exhausted")
    assert _overlaps(record) == []
    assert branch._running_calls == 0


@pytest.mark.parametrize("name", STREAMS)
async def test_an_abandoned_stream_stays_counted_until_closed(monkeypatch, name):
    rig = _Rig(monkeypatch)
    rig.gate.set()
    branch = rig.branch()
    stream = getattr(branch, name)(instruction="go")
    assert await stream.__anext__() == "first"

    with _recorded() as record:
        await branch.chat("while the stream is abandoned")
    assert len(_overlaps(record)) == 1

    await stream.aclose()
    with _recorded() as record:
        await branch.chat("after the stream is closed")
    assert _overlaps(record) == []
    assert branch._running_calls == 0


@pytest.mark.parametrize("name", STREAMS)
async def test_a_stream_that_never_took_a_step_is_not_counted(monkeypatch, name):
    rig = _Rig(monkeypatch)
    rig.gate.set()
    branch = rig.branch()
    stream = getattr(branch, name)(instruction="go")
    with _recorded() as record:
        await branch.chat("before the stream starts")
    assert _overlaps(record) == []
    await stream.aclose()
    assert branch._running_calls == 0


@pytest.mark.parametrize(("action", "expected"), [("default", 1), ("always", 50)])
async def test_fifty_branches_overlapping_from_one_line(monkeypatch, action, expected):
    rig = _Rig(monkeypatch)
    branches = [rig.branch() for _ in range(50)]
    firsts = [asyncio.create_task(b.chat("first")) for b in branches]
    await rig.entered_at_least(50)
    with _recorded(action) as record:
        seconds = [asyncio.create_task(_call(b, "chat")) for b in branches]
        await rig.entered_at_least(100)
    rig.gate.set()
    await asyncio.gather(*firsts, *seconds)
    assert len(_overlaps(record)) == expected


async def test_a_task_started_inside_a_call_is_part_of_it_while_the_call_runs(monkeypatch):
    rig = _Rig(monkeypatch)
    branch = rig.branch()
    started: list[asyncio.Task] = []

    async def inside(_: Branch) -> None:
        started.append(asyncio.create_task(branch.chat("from a task of the running call")))

    rig.inside = inside
    with _recorded() as record:
        running = asyncio.create_task(branch.chat("first"))
        await rig.entered_at_least(2)
        assert branch._running_calls == 2
        rig.gate.set()
        await asyncio.gather(running, *started)
    assert _overlaps(record) == []
    assert branch._running_calls == 0


async def test_a_task_started_inside_a_call_is_its_own_call_after_that_call_ends(monkeypatch):
    """A task started inside a counted call copies its context and can outlive the call. A
    call it makes on the same Branch once that call has ended overlaps like any other."""
    rig = _Rig(monkeypatch)
    rig.gate.set()
    branch = rig.branch()
    go = asyncio.Event()
    late: list[asyncio.Task] = []

    async def late_chat() -> None:
        await go.wait()
        await branch.chat("late")  # the late call starts here

    async def inside(_: Branch) -> None:
        late.append(asyncio.create_task(late_chat()))

    rig.inside = inside
    await branch.chat("first")
    assert branch._running_calls == 0

    rig.gate = asyncio.Event()
    before = rig.entered
    running = asyncio.create_task(branch.chat("second"))
    await rig.entered_at_least(before + 1)
    with _recorded() as from_the_inherited_task:
        go.set()
        await rig.entered_at_least(before + 2)
    with _recorded() as from_a_fresh_task:
        fresh = asyncio.create_task(_call(branch, "chat"))
        await rig.entered_at_least(before + 3)
    rig.gate.set()
    await asyncio.gather(running, fresh, *late)

    (warning,) = _overlaps(from_the_inherited_task)
    assert warning.lineno == _line("# the late call starts here")
    assert len(_overlaps(from_a_fresh_task)) == 1
    assert branch._running_calls == 0


async def _until(condition: Callable[[], bool]) -> None:
    for _ in range(10_000):
        if condition():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition never held")


async def test_a_call_that_outlives_the_call_it_was_part_of_still_counts():
    """A call made from a task of a running call is part of it, and stays counted until it
    ends: a call started after the first one ended overlaps it."""
    branch = ScriptedBranch.from_text(["hello"] * 8)
    reply = branch.chat_model.invoke
    gates = [asyncio.Event() for _ in range(3)]
    held: list[asyncio.Event] = []
    started: list[asyncio.Task] = []

    async def invoke(*args, **kwargs):
        gate = gates[len(held)]
        held.append(gate)
        if len(held) == 1:
            started.append(asyncio.create_task(branch.chat("from a task of the first call")))
        await gate.wait()
        return await reply(*args, **kwargs)

    branch.chat_model.invoke = AsyncMock(side_effect=invoke)
    with _recorded() as record:
        first = asyncio.create_task(branch.chat("first"))
        await _until(lambda: len(held) == 2)
        assert branch._running_calls == 2
        gates[0].set()
        await first
        assert branch._running_calls == 1
        later = asyncio.create_task(_call(branch, "chat"))
        await _until(lambda: len(held) == 3)
    gates[1].set()
    gates[2].set()
    await asyncio.gather(later, *started)

    (warning,) = _overlaps(record)
    assert warning.lineno == _line("# the second call starts here: await")
    assert branch._running_calls == 0


FLOWS = ("flow", "Session.flow", "flow_stream", "Session.flow_stream")


def _session(branch: Branch) -> Session:
    return Session(default_branch=branch)


def _parallel_graph(count: int = 3) -> Graph:
    graph = Graph()
    for number in range(count):
        graph.add_node(Operation(operation="chat", parameters={"instruction": f"task {number}"}))
    return graph


async def _flow(session: Session, graph: Graph, entry: str) -> Any:
    if entry == "flow":
        return await flow(session, graph, parallel=True)  # the flow starts here: flow
    if entry == "Session.flow":
        return await session.flow(graph, parallel=True)  # the flow starts here: Session.flow
    stream = flow_stream(session, graph) if entry == "flow_stream" else session.flow_stream(graph)
    return [event async for event in stream]  # the flow starts here: stream


@pytest.mark.parametrize("entry", FLOWS)
async def test_operations_a_flow_runs_on_its_branch_are_part_of_it(monkeypatch, entry):
    rig = _Rig(monkeypatch)
    branch = rig.branch()
    session = _session(branch)
    with _recorded() as record:
        running = asyncio.create_task(_flow(session, _parallel_graph(), entry))
        await rig.entered_at_least(3)
        rig.gate.set()
        await running
    assert _overlaps(record) == []
    assert branch._running_calls == 0


@pytest.mark.parametrize("entry", FLOWS)
async def test_a_chat_started_from_outside_a_running_flow_warns_at_its_line(monkeypatch, entry):
    rig = _Rig(monkeypatch)
    branch = rig.branch()
    session = _session(branch)
    with _recorded() as record:
        running = asyncio.create_task(_flow(session, _parallel_graph(), entry))
        await rig.entered_at_least(3)
        outside = asyncio.create_task(_call(branch, "chat"))
        await rig.entered_at_least(4)
        rig.gate.set()
        await asyncio.gather(running, outside)

    (warning,) = _overlaps(record)
    assert warning.lineno == _line("# the second call starts here: await")
    assert branch._running_calls == 0


@pytest.mark.parametrize("entry", FLOWS)
async def test_a_flow_started_while_a_chat_runs_warns_at_its_line(monkeypatch, entry):
    rig = _Rig(monkeypatch)
    branch = rig.branch()
    session = _session(branch)
    running = asyncio.create_task(branch.chat("first"))
    await rig.entered_at_least(1)
    with _recorded() as record:
        flowing = asyncio.create_task(_flow(session, _parallel_graph(), entry))
        await rig.entered_at_least(4)
    rig.gate.set()
    await asyncio.gather(running, flowing)

    (warning,) = _overlaps(record)
    marker = entry if entry in ("flow", "Session.flow") else "stream"
    assert warning.lineno == _line(f"# the flow starts here: {marker}")
    assert branch._running_calls == 0


@pytest.mark.parametrize("entry", FLOWS)
async def test_a_flow_after_a_flow_never_warns(monkeypatch, entry):
    rig = _Rig(monkeypatch)
    rig.gate.set()
    branch = rig.branch()
    session = _session(branch)
    with _recorded() as record:
        await _flow(session, _parallel_graph(), entry)
        assert branch._running_calls == 0
        await _flow(session, _parallel_graph(), entry)
    assert _overlaps(record) == []
    assert branch._running_calls == 0


@pytest.mark.parametrize("entry", FLOWS)
async def test_a_flow_whose_operations_failed_is_no_longer_counted(monkeypatch, entry):
    rig = _Rig(monkeypatch)
    rig.fail = RuntimeError("provider down")
    branch = rig.branch()
    session = _session(branch)
    with contextlib.suppress(Exception):
        await _flow(session, _parallel_graph(), entry)
    assert rig.entered >= 1
    assert branch._running_calls == 0

    rig.fail = None
    rig.gate.set()
    with _recorded() as record:
        await _flow(session, _parallel_graph(), entry)
    assert _overlaps(record) == []
    assert branch._running_calls == 0


@pytest.mark.parametrize("entry", FLOWS)
async def test_a_flow_whose_root_is_not_a_branch_is_not_counted(monkeypatch, entry):
    stand_in = MagicMock()
    stand_in.id = "stand-in"
    stand_in.chat = AsyncMock(return_value="answer")
    stand_in.get_operation = MagicMock(return_value=stand_in.chat)
    session = _session(_Rig(monkeypatch).branch())
    session.branches.include(stand_in)
    session.default_branch = stand_in
    with _recorded() as record:
        await _flow(session, _parallel_graph(), entry)
    assert stand_in.chat.await_count == 3
    assert _overlaps(record) == []


@pytest.mark.parametrize("entry", FLOWS)
async def test_a_cancelled_flow_is_no_longer_counted(monkeypatch, entry):
    rig = _Rig(monkeypatch)
    branch = rig.branch()
    session = _session(branch)
    running = asyncio.create_task(_flow(session, _parallel_graph(), entry))
    await rig.entered_at_least(3)
    assert branch._running_calls > 0
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert branch._running_calls == 0

    rig.gate.set()
    with _recorded() as record:
        await _flow(session, _parallel_graph(), entry)
    assert _overlaps(record) == []
    assert branch._running_calls == 0
