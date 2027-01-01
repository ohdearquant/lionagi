# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""What becomes of each operation of a flow: a table of graphs, each run in every way a flow runs.

A row names the operations of a graph, what each waits for and what it does, and says how each ends. The
same checks are made of every row: what ran and what it was given, what the flow returns, what its events
say, and what a later flow makes of an operation added behind each.
"""

import asyncio
from typing import NamedTuple

import pytest

from lionagi import Branch, Operation, Session
from lionagi.protocols.flow_requests import SpawnRequest
from lionagi.protocols.generic.event import EventStatus

WAYS = {
    "one at a time": {"parallel": False},
    "parallel": {"parallel": True},
    "reactive": {"reactive": True},
    "streamed": None,
}
REJECT = {"gate_verdict": "reject"}

# how an operation ends
DONE, FAILED, SKIPPED, CANCELLED = "completed", "failed", "skipped", "cancelled"
HOLDS = object()  # what an operation gives that never ends by itself


class Without(NamedTuple):
    """Skipped for the operations that failed, or were cancelled, before it."""

    failed: tuple


class Behind(NamedTuple):
    """Skipped for a gate."""

    gate: str
    code: str = "upstream_gate_reject"


class Row(NamedTuple):
    after: tuple
    gives: object = "ok"  # an error is raised
    when: object = None
    is_gate: bool = False
    was: EventStatus | None = None  # over before the flow began


def op(*after, **given):
    return Row(after, **given)


def gate(*after, gives=REJECT, **given):
    return Row(after, gives, is_gate=True, **given)


def without(*failed):
    return Without(failed)


def case(rows, ends, **options):
    return rows, ends, options


def no(results, context):
    return False


def broken(results, context):
    raise RuntimeError("no answer")


def not_asked(results, context):
    raise AssertionError("what closes the way before a condition is looked at first")


def way(name):
    return lambda results, context: context["way"] == name


class Work:
    """A Session, the operations made of a graph, and what each was given as it ran."""

    def __init__(self, rows):
        self.session = Session(default_branch=Branch())
        self.session.register_operation("do", self.do)
        self.rows, self.ops, self.given, self.holding = {}, {}, {}, asyncio.Event()
        for name, row in rows.items():
            self.add(name, row)

    def add(self, name, row):
        self.rows[name] = row
        self.ops[name] = made = Operation(
            operation="do",
            name=name,
            parameters={"name": name},
            depends_on=tuple(self.ops[before].id for before in row.after),
            when=row.when,
            is_gate=row.is_gate,
        )
        if row.was is not None:
            made.execution.status, made.execution.response = row.was, row.gives

    async def do(self, name, context=None):
        assert name not in self.given, "it runs once"
        row = self.rows[name]
        under_way = {EventStatus.PENDING, EventStatus.PROCESSING}
        assert not under_way & {self.ops[before].status for before in row.after}
        self.given[name] = context or {}
        await asyncio.sleep(0)
        if row.gives is HOLDS:
            self.holding.set()
            await asyncio.Event().wait()
        if isinstance(row.gives, BaseException):
            raise row.gives
        return row.gives

    async def flow(self, how, **given):
        graph = [*self.ops.values()]
        if how is None:
            stream = self.session.flow_stream(graph, **given)
            return None, {event.name: event.status async for event in stream}
        got = await self.session.flow(graph, **how, **given)
        return got, {name: self.in_lists(got, one.id) for name, one in self.ops.items()}

    def in_lists(self, got, id):
        """An operation that failed as it ran gave a result, its error, and is in `completed` too."""
        kinds = [kind for kind in (FAILED, SKIPPED, DONE) if id in got[f"{kind}_operations"]]
        assert len(kinds) < 2 or kinds == [FAILED, DONE]
        return kinds[0] if kinds else CANCELLED

    def told(self, name=None):
        """The events of one operation, or of all with their names."""
        events = [
            (event.payload["name"], event.kind.rpartition(".")[2])
            for event in self.session.bus.events("flow.operation.")
        ]
        return events if name is None else [what for which, what in events if which == name]

    def check_why(self, name, end):
        """What a skipped operation says of its skip."""
        said = self.ops[name].response
        if isinstance(end, Without):
            failed = [{"id": str(self.ops[n].id), "name": n} for n in end.failed]
            assert said == {
                "skipped": True,
                "reason_code": "upstream_failed",
                "failed_operations": failed,
            }
        elif isinstance(end, Behind):
            assert said == {
                "skipped": True,
                "reason_code": end.code,
                "gate_id": str(self.ops[end.gate].id),
                "gate_name": end.gate,
            }


TABLE = {
    "a chain": case(
        dict(one=op(), two=op("one"), three=op("two")),
        dict(one=DONE, two=DONE, three=DONE),
    ),
    # failures
    "a failure stops what follows it alone": case(
        dict(
            one=op(),
            bad=op("one", gives=RuntimeError("no")),
            next=op("bad", when=not_asked),
            last=op("next"),
            beside=op("one"),
            both=op("beside", "bad"),
        ),
        dict(
            one=DONE, bad=FAILED, next=without("bad"), last=without("bad"), beside=DONE, both=DONE
        ),
    ),
    "a context that is no mapping": case(
        dict(one=op(gives={"context": "words"}), two=op("one")),
        dict(one=FAILED, two=without("one")),
    ),
    "two failures": case(
        dict(
            one=op(gives=RuntimeError("no")),
            two=op(gives=RuntimeError("no")),
            both=op("one", "two"),
            last=op("both"),
        ),
        dict(one=FAILED, two=FAILED, both=without("one", "two"), last=without("one", "two")),
    ),
    "a failure where all have to succeed": case(
        dict(
            one=op(),
            bad=op(gives=RuntimeError("no")),
            both=op("one", "bad"),
            last=op("both", "one"),
            beside=op("one"),
        ),
        dict(one=DONE, bad=FAILED, both=without("bad"), last=without("bad"), beside=DONE),
        needs_all_success=True,
    ),
    # conditions
    "a condition that says no": case(
        dict(one=op(), two=op("one", when=no), three=op("two", when=not_asked)),
        dict(one=DONE, two=SKIPPED, three=SKIPPED),
    ),
    "two ways that meet": case(
        dict(
            one=op(),
            left=op("one", when=way("left")),
            right=op("one", when=way("right")),
            end=op("left", "right"),
        ),
        dict(one=DONE, left=DONE, right=SKIPPED, end=DONE),
    ),
    "a condition that raises": case(
        dict(one=op(), two=op("one", when=broken), three=op("two")),
        dict(one=DONE, two=FAILED, three=without("two")),
    ),
    # gates
    "a gate that refuses stops what follows it alone": case(
        dict(
            one=op(),
            check=gate("one"),
            next=op("check", when=not_asked),
            last=op("next"),
            beside=op(),
            then=op("beside"),
        ),
        dict(
            one=DONE, check=DONE, next=Behind("check"), last=Behind("check"), beside=DONE, then=DONE
        ),
    ),
    "a gate closes another way, listed first": case(
        dict(check=gate(), beside=op(), both=op("check", "beside")),
        dict(check=DONE, beside=DONE, both=Behind("check")),
    ),
    "a gate closes another way, listed last": case(
        dict(check=gate(), beside=op(), both=op("beside", "check")),
        dict(check=DONE, beside=DONE, both=Behind("check")),
    ),
    "a gate behind a gate": case(
        dict(check=gate(), second=gate("check"), last=op("second")),
        dict(check=DONE, second=Behind("check"), last=Behind("check")),
    ),
    "a long chain behind a gate": case(
        dict(check=gate(), at0=op("check"), **{f"at{n}": op(f"at{n - 1}") for n in range(1, 20)}),
        dict(check=DONE, **{f"at{n}": Behind("check") for n in range(20)}),
    ),
    "a gate that failed": case(
        dict(beside=op(), check=gate(gives=TimeoutError("late")), both=op("beside", "check")),
        dict(beside=DONE, check=FAILED, both=Behind("check")),
    ),
    "a verdict in other letters": case(
        dict(check=gate(gives={"gate_verdict": "  REJECT "}), last=op("check")),
        dict(check=DONE, last=Behind("check")),
    ),
    "a gate that approves": case(
        dict(check=gate(gives={"gate_verdict": "approve"}), last=op("check")),
        dict(check=DONE, last=DONE),
    ),
    "a gate without a verdict": case(
        dict(check=gate(gives={"summary": "fine"}), last=op("check")),
        dict(check=DONE, last=DONE),
    ),
    "a verdict of what is no gate": case(
        dict(one=op(gives=REJECT), last=op("one")),
        dict(one=DONE, last=DONE),
    ),
    **{
        f"the reason {reason!r} of a gate": case(
            dict(check=gate(gives={**REJECT, "gate_reason_code": reason}), last=op("check")),
            dict(check=DONE, last=Behind("check", code)),
        )
        for reason, code in {
            "not_selected": "not_selected",
            " not_selected ": "not_selected",
            "  ": "upstream_gate_reject",
            7: "upstream_gate_reject",
        }.items()
    },
    # what was over before
    "operations that are over": case(
        dict(
            ran=op(gives="before", was=EventStatus.COMPLETED),
            bad=op(gives={"error": "boom"}, was=EventStatus.FAILED),
            passed=op(gives=None, was=EventStatus.SKIPPED),
            gone=op(gives=None, was=EventStatus.CANCELLED),
            left=op(gives=None, was=EventStatus.ABORTED),
            after_ran=op("ran"),
            after_bad=op("bad"),
            after_passed=op("passed"),
            after_gone=op("gone", "left"),
            after_all=op("bad", "passed", "gone", "ran"),
        ),
        dict(
            ran=DONE,
            bad=FAILED,
            passed=SKIPPED,
            gone=CANCELLED,
            left=CANCELLED,
            after_ran=DONE,
            after_bad=without("bad"),
            after_passed=SKIPPED,
            after_gone=without("gone", "left"),
            after_all=DONE,
        ),
    ),
}


@pytest.mark.parametrize("how", WAYS.values(), ids=WAYS)
@pytest.mark.parametrize("rows, ends, options", TABLE.values(), ids=TABLE)
async def test_how_each_operation_ends(rows, ends, options, how):
    work, context = Work(rows), {"way": "left"}
    got, kinds = await work.flow(how, context=context, **options)
    assert kinds == {name: kind(end) for name, end in ends.items()}

    # what ran, and what it was given: the results of those before it that succeeded, and no others
    began = {n for n, end in ends.items() if end in (DONE, FAILED)}
    began -= {n for n, row in rows.items() if row.was or row.when is broken}
    assert {*work.given} == began
    for name, given in work.given.items():
        before = {work.ops[b].id: rows[b].gives for b in rows[name].after if ends[b] == DONE}
        assert given == {**{f"{id}_result": gave for id, gave in before.items()}, **context}

    # what is told of it: once how it ended, and not before all it waits for have ended
    told = work.told()
    for name, end in ends.items():
        started = ["started"] if name in began else []
        assert work.told(name) == ["queued", *started, kind(end)]
        first = told.index((name, "started" if started else kind(end)))
        assert all(told.index((b, kind(ends[b]))) < first for b in rows[name].after)
        work.check_why(name, end)

    if got is not None:
        for name, end in ends.items():
            assert got["operation_results"].get(work.ops[name].id) == result(work, name, end)
        # one that failed here gave its error, and one that failed before gave nothing here
        gave = {n for n, e in ends.items() if e == DONE or (e == FAILED and not rows[n].was)}
        assert {*got["completed_operations"]} == {work.ops[n].id for n in gave}
        behind = {n: end.gate for n, end in ends.items() if isinstance(end, Behind)}
        assert got["gate_short_circuited_operations"] == [str(work.ops[n].id) for n in behind]
        refused = [str(work.ops[n].id) for n in rows if n in behind.values()]
        assert got["gate_rejected_operations"] == refused

    await check_a_later_flow(work, ends, how)


async def check_a_later_flow(work, ends, how):
    """It runs nothing again, and what it adds behind each ends as that one did."""
    later = {f"{name}, later": behind_it(name, ends) for name in ends}
    for name in ends:
        work.add(f"{name}, later", op(name))
    work.given.clear()
    _, kinds = await work.flow(how)
    assert kinds == {name: kind(end) for name, end in {**ends, **later}.items()}
    assert {*work.given} == {name for name, end in later.items() if end == DONE}
    for name, end in later.items():
        work.check_why(name, end)


def kind(end):
    return SKIPPED if isinstance(end, (Without, Behind)) else end


def result(work, name, end):
    one = work.ops[name]
    if end == FAILED and not work.rows[name].was:
        return {"error": str(one.execution.error)}
    return one.response  # none for a condition that said no


def behind_it(name, ends):
    """How an operation ends that waits for this one alone."""
    for end in ends.values():
        if isinstance(end, Behind) and end.gate == name:
            return end
    return without(name) if ends[name] in (FAILED, CANCELLED) else ends[name]


@pytest.mark.parametrize("how", WAYS.values(), ids=WAYS)
async def test_a_cancelled_flow_says_how_each_operation_ended(how):
    work = Work(dict(one=op(), check=gate("one", gives=HOLDS), last=op("check")))
    flow = asyncio.create_task(work.flow(how))
    await asyncio.wait_for(work.holding.wait(), 5)
    flow.cancel()
    with pytest.raises(asyncio.CancelledError):
        await flow
    assert [work.told(name) for name in work.rows] == [
        ["queued", "started", "completed"],
        ["queued", "started", "cancelled"],
        ["queued", "cancelled"],
    ]
    assert isinstance(work.ops["check"].execution.error, asyncio.CancelledError)
    # a gate that was cancelled lets nothing through in a later flow, whatever else is open
    work.add("both", op("one", "check"))
    await work.flow(how)
    assert [*work.given] == ["one", "check"]
    work.check_why("both", Behind("check"))


async def test_a_flow_that_is_cancelled_before_anything_began_says_so_of_each():
    work = Work(dict(one=op(), two=op(), three=op()))

    @work.session.on("flow.operation.queued")
    def cancel_the_flow(event):
        if event.payload["name"] == "three":
            asyncio.current_task().cancel()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(asyncio.create_task(work.flow({})), 5)
    assert work.given == {}
    assert [work.told(name) for name in work.rows] == [["queued", "cancelled"]] * 3


async def test_the_events_of_an_operation_have_one_name_and_its_branch():
    session = Session(default_branch=Branch())
    unknown = Operation(operation="nothing")
    got = await session.flow([unknown])
    assert got["failed_operations"] == [unknown.id]
    events = session.bus.events("flow.operation.")
    assert [e.kind.rpartition(".")[2] for e in events] == ["queued", "started", "failed"]
    assert {e.payload["name"] for e in events} == {str(unknown.id)[:8]}
    assert {e.payload["branch"] for e in events[1:]} == {str(session.default_branch.id)}


async def test_what_a_gate_asks_for_as_it_refuses_does_not_run():
    more = {**REJECT, "spawn": SpawnRequest(instruction="more", independent=False)}
    work = Work(dict(check=gate(gives=more)))
    work.rows["more"] = op()
    made = Operation(operation="do", parameters={"name": "more"})
    got, _ = await work.flow({"reactive": True}, node_builder=lambda request, emitter: made)
    assert got["spawned_operations"] == 1 and [*work.given] == ["check"]
    assert got["gate_short_circuited_operations"] == [str(made.id)]


def test_a_condition_that_cannot_be_called_is_refused():
    with pytest.raises(ValueError, match="callable"):
        Operation(operation="chat", when="never")
