# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""An operation of a reactive flow that returns an EscalationRequest: it is tried again, given up or only
told of, and the Session's bus is told as `flow.operation.escalated`."""

import asyncio

import pytest

from lionagi import Branch, Operation, Session
from lionagi.conversation._messages import _instruction_of
from lionagi.protocols.flow_requests import EscalationRequest, SpawnRequest

pytestmark = [pytest.mark.asyncio, pytest.mark.timeout(10)]


def _session(*functions):
    session = Session(default_branch=Branch(name="root"))
    for function in functions:
        session.register_operation(function.__name__, function)
    return session


def _told(session, kind):
    """What the bus of the Session was told of operations that came to this, in order."""
    return [e.payload for e in session.bus.events(f"flow.operation.{kind}")]


def _asks(*requests):
    """An operation that asks for these and, tried again, says which try it is."""

    async def cheap(instruction: str = "", **_):
        if instruction.startswith("[escalation]"):
            return f"answer to {instruction}"
        return list(requests) if len(requests) > 1 else requests[0]

    return cheap


async def given(context=None, **_):
    """An operation that returns the context it was given."""
    return dict(context or {})


@pytest.mark.parametrize(
    ("request_", "route", "tried_again", "escalated"),
    [
        ({}, "higher_tier", True, True),
        ({"urgency": "blocked"}, "higher_tier", True, True),
        ({"context": {"route": "higher_tier"}}, "higher_tier", True, True),
        ({"context": {"route": "give_up"}}, "give_up", False, True),
        ({"urgency": "fyi"}, "notify", False, False),
        ({"urgency": "fyi", "context": {"route": "give_up"}}, "give_up", False, True),
    ],
)
async def test_the_route_is_the_one_it_names_or_follows_from_its_urgency(
    request_, route, tried_again, escalated
):
    request = EscalationRequest(reason="stuck", **request_)
    session = _session(_asks(request))
    op = Operation(operation="cheap")

    result = await session.flow([op], reactive=True)

    (told,) = _told(session, "escalated")
    assert (told["route"], told["reason"]) == (route, "stuck")
    assert told["escalation_request"] == request
    assert result["spawned_operations"] == (1 if tried_again else 0)
    assert (op.retry is not None) is tried_again
    assert result["escalated_operations"] == ([op.id] if escalated else [])


async def test_what_is_tried_again_is_named_after_the_first_and_told_of():
    session = _session(_asks(EscalationRequest(reason="too hard")))
    op = Operation(operation="cheap", name="cheap", parameters={"instruction": "original"})

    result = await session.flow([op], reactive=True)

    again = op.retry
    assert (op.name, again.name) == ("cheap", "cheap escalation retry")
    assert again.metadata == {} and again.depends_on == ()
    assert again.response == "answer to [escalation] too hard\nOriginal: original"
    assert result["spawned_ids"] == [again.id]
    assert result["completed_operations"] == [op.id, again.id]
    queued = [(e["operation"], e["name"]) for e in _told(session, "queued")]
    assert (str(again.id), again.name) in queued
    (spawned,) = _told(session, "spawned")
    assert (spawned["operation"], spawned["parent_id"]) == (str(again.id), str(op.id))
    assert spawned["independent"] is False


async def test_what_waits_is_asked_about_and_given_the_answer_of_the_last_try():
    """It is under the id of the first, also when a try asks for another and while it waits for a second one."""

    async def cheap(instruction: str = "", **_):
        if instruction.startswith("[escalation] still blocked"):
            return "last answer"
        again = instruction.startswith("[escalation]")
        return EscalationRequest(reason="still blocked" if again else "blocked")

    async def slow(**_):
        while cheap_op.retry is None or cheap_op.retry.retry is None:
            await asyncio.sleep(0)
        return "slow done"

    asked = []

    def when(results, context):
        asked.append(dict(results))
        return results[cheap_op.id] == "last answer"

    session = _session(cheap, slow, given)
    cheap_op, slow_op = Operation(operation="cheap"), Operation(operation="slow")
    waits = Operation(operation="given", depends_on=(slow_op.id, cheap_op.id), when=when)

    result = await session.flow([slow_op, cheap_op, waits], reactive=True)

    assert asked == [{slow_op.id: "slow done", cheap_op.id: "last answer"}]
    assert waits.depends_on == (slow_op.id, cheap_op.id)
    assert waits.response == {
        f"{slow_op.id}_result": "slow done",
        f"{cheap_op.id}_result": "last answer",
    }
    assert result["operation_results"][cheap_op.retry.retry.id] == "last answer"


async def test_two_requests_of_one_operation_are_tried_one_after_the_other():
    session = _session(
        _asks(
            EscalationRequest(reason="why", context={"route": "higher_tier", "depth": 1}),
            EscalationRequest(reason="why", context={"depth": 2, "route": "higher_tier"}),
        ),
        given,
    )
    op = Operation(operation="cheap", name="cheap")
    asked = []
    waits = Operation(
        operation="given",
        depends_on=(op.id,),
        when=lambda results, context: asked.append(results[op.id]) or True,
    )

    result = await session.flow([op, waits], reactive=True)

    first, second = op.retry, op.retry.retry
    assert second.retry is None and first.id != second.id
    assert first.name == second.name == "cheap escalation retry"
    assert result["escalated_operations"] == [op.id]
    spawned = [(e["operation"], e["parent_id"]) for e in _told(session, "spawned")]
    assert spawned == [
        (str(one.id), str(op.id)) for one in (first, second)
    ]  # by the one that asked
    assert asked == [second.response]
    started = [e["operation"] for e in _told(session, "started")]
    assert started == [str(one.id) for one in (op, first, second, waits)]


@pytest.mark.parametrize(("given_", "times"), [("same", 1), ("equal", 1), ("differ", 2)])
async def test_what_is_asked_twice_is_asked_once(given_, times):
    def ask(reason="once"):
        return EscalationRequest(reason=reason, context={"route": "give_up"})

    one = ask()
    returned = {"same": [one, one], "equal": [ask(), ask()], "differ": [ask(), ask("twice")]}
    session = _session(_asks(*returned[given_]))
    await session.flow([Operation(operation="cheap")], reactive=True)
    assert len(_told(session, "escalated")) == times


async def test_the_next_try_has_the_branch_of_the_first_and_not_the_default_one():
    """The default Branch may have tools that the operation was not given, so a try on it could do more."""

    def own_tool(x: int):
        """Registered on the operation's own Branch only."""
        return x

    session = _session(_asks(EscalationRequest(reason="blocked")))
    own = Branch(name="own", tools=[own_tool])
    own.msgs.add(_instruction_of(instruction="prior turn"))
    session.include_branches(own)
    assert "own_tool" not in session.default_branch.tools
    op = Operation(operation="cheap", branch_id=own.id)

    await session.flow([op], reactive=True)

    branch = session.get_branch(op.retry.branch_id)
    assert branch is not own and branch.metadata["clone_from"] is own
    assert "own_tool" in branch.tools


async def test_an_added_operation_has_the_branch_of_the_one_that_asked_for_it():
    """Also when it names another to wait for first."""

    async def asks(**_):
        return SpawnRequest(instruction="follow up", independent=False)

    session = _session(asks, given)
    other, own = Branch(name="other"), Branch(name="own")
    session.include_branches([other, own])
    first = Operation(operation="given", branch_id=other.id)
    op = Operation(operation="asks", branch_id=own.id)
    child = Operation(operation="given", depends_on=(first.id,))

    await session.flow([first, op], reactive=True, node_builder=lambda request, by: child)

    assert child.depends_on == (first.id, op.id)
    branch = session.get_branch(child.branch_id)
    assert branch is not own and branch.metadata["clone_from"] is own


async def test_an_added_operation_may_escalate():
    async def asks(**_):
        return SpawnRequest(instruction="follow-up", independent=True)

    session = _session(asks, _asks(EscalationRequest(reason="why", context={"route": "give_up"})))
    child = Operation(operation="cheap")
    op = Operation(operation="asks")

    result = await session.flow([op], reactive=True, node_builder=lambda request, by: child)

    assert result["spawned_ids"] == result["escalated_operations"] == [child.id]
    assert [e["operation"] for e in _told(session, "escalated")] == [str(child.id)]
