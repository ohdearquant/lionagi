# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""A flow as it is streamed and as it is stopped, the Branch an operation inherits from, and what the model is
sent of what the flow shares."""

import asyncio
import json
import threading

import pytest

from lionagi import Branch, Operation, Session
from lionagi._errors import OperationError
from lionagi.conversation._messages import _instruction_of
from lionagi.operations import FlowEvent
from lionagi.protocols.flow_requests import SpawnRequest
from lionagi.protocols.generic.event import EventStatus
from lionagi.testing import TestBranch


async def quick(**_):
    return "quick"


async def holds(**_):
    await asyncio.sleep(30)


def _session(*functions):
    session = Session()
    for function in functions:
        session.register_operation(function.__name__, function)
    return session


# --- streamed ----------------------------------------------------------------------------------------


async def test_a_stream_tells_of_each_operation_as_it_ends():
    heard = asyncio.Event()

    async def slow(**_):
        await heard.wait()
        return "slow"

    async def asks(**_):
        return SpawnRequest(instruction="more", independent=True)

    async def wrong(**_):
        return {"context": "words"}

    session = _session(quick, slow, asks, wrong)
    graph = [Operation(operation=name, name=name) for name in ("slow", "asks", "wrong")]
    added = Operation(operation="quick", name="added")
    got = {}
    async with asyncio.timeout(5):
        async for event in session.flow_stream(graph, node_builder=lambda request, by: added):
            assert isinstance(event, FlowEvent)
            got[event.name] = event
            if len(got) == 3:
                assert "slow" not in got
                heard.set()
    assert {name: (event.status, event.ok, event.spawned) for name, event in got.items()} == {
        "asks": ("completed", True, False),
        "wrong": ("failed", False, False),
        "added": ("completed", True, True),
        "slow": ("completed", True, False),
    }
    assert {event.operation_id for event in got.values()} == {str(o.id) for o in (*graph, added)}
    assert (got["added"].result, got["slow"].result) == ("quick", "slow")
    assert "response['context'] must be a Mapping" in got["wrong"].result["error"]


async def test_a_stream_that_is_left_stops_what_is_under_way():
    graph = [Operation(operation="quick"), Operation(operation="holds")]
    stream = _session(quick, holds).flow_stream(graph)
    async with asyncio.timeout(5):
        async for _ in stream:
            break
        await stream.aclose()
    assert [one.status.value for one in graph] == ["completed", "cancelled"]


def test_a_stream_left_open_lets_its_loop_close():
    """The loop cancels the task of the flow first and closes the stream then, which must not wait for that task."""
    closed = threading.Event()

    async def leaves():
        stream = _session(quick, holds).flow_stream(
            [Operation(operation="quick"), Operation(operation="holds")]
        )
        async for _ in stream:
            break

    def run():
        asyncio.run(leaves())
        closed.set()

    threading.Thread(target=run, daemon=True).start()
    assert closed.wait(10), "the event loop never finished closing"


# --- stopped -----------------------------------------------------------------------------------------


@pytest.mark.parametrize("places", [1, 10])
@pytest.mark.parametrize("way", ["flow", "reactive", "stream"])
async def test_an_operation_that_cancels_itself_ends_the_flow(way, places):
    """Nothing that waits for it, or for its place, starts."""

    async def gone():
        await asyncio.sleep(0)
        raise asyncio.CancelledError

    session = _session(gone, quick, holds)
    first = Operation(operation="gone")
    graph = [
        first,
        Operation(operation="quick", depends_on=(first.id,)),
        # on its own Branch, so it waits for a place and not for the Branch
        Operation(operation="holds", branch_id=session.new_branch().id),
    ]
    async with asyncio.timeout(10):
        if way == "stream":
            async for _ in session.flow_stream(graph, max_concurrent=places):
                pass
        else:
            await session.flow(graph, reactive=way == "reactive", max_concurrent=places)

    began = [event.payload["operation"] for event in session.bus.events("flow.operation.started")]
    assert began == [str(one.id) for one in ([first] if places == 1 else [first, graph[2]])]
    assert {one.status for one in graph} == {EventStatus.CANCELLED}
    assert asyncio.current_task().cancelling() == 0


# --- the conversation an operation begins with -------------------------------------------------------


@pytest.fixture
def asked():
    """A Session, with two Branches beside its own. One of them was asked something."""
    session, talk, other = _session(quick), Branch(name="talk"), Branch(name="other")
    talk.msgs.add(_instruction_of(instruction="first question"))
    session.include_branches([talk, other])
    return session, talk, other


@pytest.mark.parametrize("before", [False, True])
async def test_an_operation_inherits_the_conversation_of_the_first_it_waits_for(asked, before):
    """Also when that one is over already, from an earlier flow."""
    session, talk, other = asked
    one = Operation(operation="quick", branch_id=talk.id)
    two = Operation(operation="quick", branch_id=other.id)
    three = Operation(operation="quick", depends_on=(one.id, two.id), inherit_context=True)
    if before:
        await session.flow([one, two])
    got = await session.flow([one, two, three])
    branch = session.get_branch(got["operation_branches"][three.id])
    assert branch not in (talk, other)
    assert [m.rendered for m in branch.messages] == [m.rendered for m in talk.messages] != []


async def test_an_operation_may_go_on_in_the_branch_it_would_inherit_from(asked):
    session, talk, _ = asked
    one = Operation(operation="quick", branch_id=talk.id)
    two = Operation(
        operation="quick", depends_on=(one.id,), inherit_context=True, branch_id=talk.id
    )
    alone = Operation(operation="quick", inherit_context=True, branch_id=talk.id)
    got = await session.flow([one, two, alone])
    assert {*got["completed_operations"]} == {one.id, two.id, alone.id}
    assert {*got["operation_branches"].values()} == {talk.id}


@pytest.mark.parametrize("named", [True, False])
async def test_an_operation_that_would_lose_the_conversation_is_refused_before_any_runs(
    asked, named
):
    session, talk, other = asked
    one = Operation(operation="quick", name="draft", branch_id=talk.id if named else None)
    two = Operation(operation="quick", branch_id=other.id)
    join = Operation(
        operation="quick",
        name="join",
        depends_on=(one.id, two.id),
        inherit_context=True,
        branch_id=other.id,
    )
    with pytest.raises(OperationError, match="inherit_context is not honoured") as refused:
        await session.flow([one, two, join])
    assert (
        f"operation join ({join.id}) on branch {other.id}, primary dependency "
        f"draft ({one.id}) on branch {talk.id if named else None}"
    ) in str(refused.value)
    assert {o.status for o in (one, two, join)} == {EventStatus.PENDING}


# --- what it shares ----------------------------------------------------------------------------------


async def test_what_a_flow_shares_is_sent_to_the_model_as_context():
    branch = TestBranch.from_text("done", name="worker")
    session = Session(default_branch=branch)
    op = Operation(operation="operate", parameters={"instruction": "write it in Python"})

    await session.flow([op], context={"operator_messages": [{"text": "use Rust"}]})

    (call,) = TestBranch.calls(branch)
    sent = json.dumps(call.payload)
    assert "operator_messages" in sent and "use Rust" in sent and "write it in Python" in sent
    assert op.parameters == {"instruction": "write it in Python"}
