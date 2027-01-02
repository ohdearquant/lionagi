# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""An operation of a reactive flow that returns a SpawnRequest: the program makes an operation of it, which
joins the running flow or is refused with the reason in `dropped_spawns`."""

import asyncio
from copy import deepcopy

import pytest

from lionagi import Branch, Builder, Operation, Session
from lionagi.protocols.flow_requests import EscalationRequest, SpawnRequest
from lionagi.protocols.generic.event import EventStatus, Execution

pytestmark = pytest.mark.timeout(10)
EITHER = pytest.mark.parametrize("independent", [False, True])


class Ran(list):
    """A Session with an operation that asks for these and one that works; the list is of what ran."""

    def __init__(self, *requests):
        self.session = Session(default_branch=Branch(name="root"))

        async def asks(**_):
            self.append("asks")
            return deepcopy(list(requests))  # new ones each time; one given twice stays one

        async def works(**_):
            self.append("works")
            return "worked"

        for function in (asks, works):
            self.session.register_operation(function.__name__, function)
        self.op = Operation(operation="asks")

    async def flow(self, node_builder=lambda request, by: Operation(operation="works"), **given):
        given = {"reactive": True, "node_builder": node_builder, **given}
        return await self.session.flow([self.op], **given)

    def told(self, kind):
        return [e.payload for e in self.session.bus.events(f"flow.operation.{kind}")]


@EITHER
async def test_what_is_asked_for_joins_the_flow_and_is_told_once(independent):
    """One that is not independent waits for the one that asked and goes on from its Branch."""
    ran = Ran(SpawnRequest(instruction="more", independent=independent))
    session, asked = ran.session, []
    own = Branch(name="own")
    session.include_branches(own)
    ran.op.branch_id = own.id
    child = Operation(operation="works", metadata={"mine": 1})
    before = len(session.branches)

    result = await ran.flow(lambda request, by: asked.append((request.instruction, by)) or child)

    assert asked == [("more", ran.op)]
    assert ran == ["asks", "works"]
    assert result["completed_operations"] == [ran.op.id, child.id]
    assert (result["spawned_operations"], result["spawned_ids"]) == (1, [child.id])
    assert result["dropped_spawns"] == []
    assert child.depends_on == (() if independent else (ran.op.id,))
    assert child.metadata == {"mine": 1}

    (told,) = ran.told("spawned")
    assert (told["operation"], told["independent"]) == (str(child.id), independent)
    (queued,) = [e for e in ran.told("queued") if e["operation"] == str(child.id)]
    clone = session.get_branch(queued["branch"])
    assert clone.id == result["operation_branches"][child.id]
    assert clone.metadata["clone_from"] is (session.default_branch if independent else own)
    assert len(session.branches) == before + 1


async def test_the_branch_of_what_is_added_may_be_set_up_before_it_starts():
    ran = Ran(SpawnRequest(instruction="more", independent=True))

    @ran.session.on("flow.operation.queued")
    def set_up(event):
        if event.payload["branch"] != str(ran.session.default_branch.id):
            ran.append("set up")

    await ran.flow()
    assert ran == ["asks", "set up", "works"]


async def test_a_clone_made_before_the_flow_starts_is_told_of_once():
    session, builder = Ran().session, Builder()
    first = builder.add_operation("works")
    second = builder.add_operation("works", depends_on=[first])
    before = len(session.branches)

    result = await session.flow(builder.get_graph(), reactive=True)

    assert result["spawned_operations"] == 0 and len(result["completed_operations"]) == 2
    queued = [e.payload for e in session.bus.events("flow.operation.queued")]
    cloned = [e["operation"] for e in queued if e["branch"] != str(session.default_branch.id)]
    assert cloned == [str(second)]
    assert len(session.branches) == before + 1


async def test_what_is_added_to_a_flow_is_not_added_to_the_graph_of_the_program():
    ran, builder = Ran(SpawnRequest(instruction="more")), Builder()
    first = builder.add_operation("asks")
    graph = builder.get_graph()
    result = await ran.session.flow(
        graph, reactive=True, node_builder=lambda request, by: Operation(operation="works")
    )
    assert result["spawned_operations"] == 1
    assert [op.id for op in graph] == [first]


async def test_what_is_added_may_ask_for_more_until_the_cap():
    ran = Ran(SpawnRequest(instruction="more", independent=True))
    made = []

    def another(request, by):
        made.append(Operation(operation="asks"))
        return made[-1]

    result = await ran.flow(another, max_spawn=5)

    assert ran == ["asks"] * 6
    assert result["spawned_ids"] == [one.id for one in made[:5]]
    assert result["dropped_spawns"] == [
        {
            "reason": "max_spawn_exceeded",
            "assignee": None,
            "emitter_id": made[4].id,
            "op_id": str(made[5].id),
        }
    ]


async def test_one_that_is_cancelled_before_it_runs_is_still_named_among_the_added():
    """It is in no other list, so that a program can tell which one it was."""
    ran = Ran(SpawnRequest(instruction="more", independent=True))
    child = Operation(operation="works", execution=Execution(status=EventStatus.CANCELLED))

    result = await ran.flow(lambda request, by: child)

    assert ran == ["asks"] and result["spawned_ids"] == [child.id]
    for kind in ("operation_results", "failed_operations", "skipped_operations"):
        assert child.id not in result[kind]


def _raises(request, by):
    raise ValueError("unknown assignee: ghost")


@pytest.mark.parametrize(
    ("node_builder", "told"),
    [
        (_raises, {"reason": "builder_error", "error": "unknown assignee: ghost"}),
        (lambda request, by: None, {"reason": "null_child"}),
        (lambda request, by: by, {"reason": "duplicate"}),
    ],
    ids=["the-program-raised", "it-made-none", "it-gave-one-of-the-flow"],
)
async def test_a_request_that_gives_no_new_operation_is_dropped_with_the_reason(node_builder, told):
    ran = Ran(SpawnRequest(instruction="more", assignee="ghost"))

    result = await ran.flow(node_builder)

    assert ran == ["asks"]
    assert (result["spawned_operations"], result["spawned_ids"]) == (0, [])
    (dropped,) = result["dropped_spawns"]
    assert dropped.pop("op_id", str(ran.op.id)) == str(ran.op.id)
    assert dropped == {"assignee": "ghost", "emitter_id": ran.op.id, **told}


async def test_requests_are_found_in_their_order_however_deep_a_result_holds_them():
    """A result may hold itself."""
    one, two, three = (SpawnRequest(instruction=word) for word in ("one", "two", "three"))
    deep = one
    for _ in range(2000):
        deep = {"field": [deep]}
    held = [deep, EscalationRequest(reason="why", urgency="fyi"), (two,)]
    held += [held, {"last": three}]
    session, asked = Ran().session, []

    @session.operation()
    async def holds(**_):
        return held

    def made(request, by):
        asked.append(request.instruction)
        return Operation(operation="works", depends_on=())

    result = await session.flow([Operation(operation="holds")], reactive=True, node_builder=made)

    assert asked == ["one", "two", "three"] and result["dropped_spawns"] == []
    assert len(session.bus.events("flow.operation.escalated")) == 1


async def test_a_request_that_is_given_twice_is_taken_once():
    request = SpawnRequest(instruction="more", independent=True)
    ran = Ran(request, request)
    result = await ran.flow()
    assert ran == ["asks", "works"]
    assert result["dropped_spawns"] == [
        {"reason": "duplicate", "assignee": None, "emitter_id": ran.op.id}
    ]


@EITHER
@pytest.mark.parametrize("named", [False, True])
async def test_what_is_added_may_not_ask_to_inherit_a_conversation(independent, named):
    """Also when it names a Branch of its own. It is never queued."""
    ran = Ran(SpawnRequest(instruction="more", independent=independent))
    own = ran.session.new_branch(name="named").id if named else None
    child = Operation(operation="works", inherit_context=True, branch_id=own)

    result = await ran.flow(lambda request, by: child)

    assert ran == ["asks"]
    assert (result["spawned_operations"], result["spawned_ids"]) == (0, [])
    assert child.id not in result["operation_branches"]
    assert [e["operation"] for e in ran.told("queued")] == [str(ran.op.id)]
    assert result["dropped_spawns"] == [
        {
            "reason": "inherit_context",
            "assignee": None,
            "emitter_id": ran.op.id,
            "op_id": str(child.id),
        }
    ]


async def test_another_try_of_one_that_inherits_does_not_ask_for_it_and_runs():
    async def cheap(instruction="", **_):
        again = instruction.startswith("[escalation]")
        return "done" if again else EscalationRequest(reason="too hard")

    session = Session()
    session.register_operation("cheap", cheap)
    op = Operation(operation="cheap", inherit_context=True)

    result = await session.flow([op], reactive=True)

    assert result["dropped_spawns"] == [] and result["spawned_ids"] == [op.retry.id]
    assert op.retry.response == "done"
    assert op.retry.inherit_context is False


async def test_a_handler_that_raises_changes_nothing_of_the_flow():
    """What one that listens raises is kept in `session.bus.errors`."""
    ran = Ran(SpawnRequest(instruction="more", independent=True))

    @ran.session.on("flow.operation.")
    async def breaks(event):
        raise RuntimeError("handler boom")

    result = await ran.flow()

    assert result["spawned_operations"] == 1 and len(result["completed_operations"]) == 2
    errors = ran.session.bus.errors
    assert len(errors) == len(ran.session.bus.events("flow.operation."))
    assert "handler boom" in str(errors[0])


@pytest.mark.parametrize("streamed", [False, True])
async def test_an_operation_added_while_a_flow_ends_is_told_cancelled(streamed):
    """One operation cancelled itself, and another asks for work as it is cancelled with it."""
    ran = Ran()
    session, late = ran.session, Operation(operation="works")
    adding = asyncio.Event()

    async def cancels_itself(**_):
        await adding.wait()
        raise asyncio.CancelledError

    async def adds(**_):
        adding.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return SpawnRequest(instruction="late", independent=True)

    graph = []
    for function in (cancels_itself, adds):
        session.register_operation(function.__name__, function)
        # on one branch they would take turns
        branch = session.new_branch().id
        graph.append(Operation(operation=function.__name__, branch_id=branch))

    if streamed:
        async for _ in session.flow_stream(graph, node_builder=lambda request, by: late):
            pass
    else:
        await session.flow(graph, reactive=True, node_builder=lambda request, by: late)

    assert ran == []
    for kind in ("queued", "cancelled"):
        assert [e["operation"] for e in ran.told(kind)].count(str(late.id)) == 1
    assert late.status == EventStatus.CANCELLED
