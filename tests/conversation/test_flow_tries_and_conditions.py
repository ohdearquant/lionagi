"""What decides whether an operation of a flow runs, what waits for one that is tried again, and what a flow refuses
before it begins (ADR-0164 D2, D3, D6)."""

import asyncio
from contextlib import aclosing
from uuid import uuid4

import pytest
from pydantic import BaseModel

from lionagi import Branch, Builder, Operation, Session
from lionagi._errors import OperationError
from lionagi.protocols.flow_requests import EscalationRequest, SpawnRequest
from lionagi.protocols.generic.event import EventStatus
from lionagi.runtime.runstore import StoreError

from ._programs import Gate, echo, kept, settle
from .test_flow import Flows


class Work:
    """A Session with operations that need no model, and what each was called with."""

    def __init__(self, model=echo, **given):
        self.called = []
        self.session = Session(default_branch=Branch(chat_model=model, **given), store=Flows())
        self.session.register_operation("told", self.told)
        self.session.register_operation("hard", self.hard)
        self.session.register_operation("gate", self.gate)

    async def told(self, instruction="", context=None, gives=None):
        self.called.append((instruction, context))
        return instruction if gives is None else gives

    async def hard(self, instruction="", context=None, times=1, then="done"):
        """Asks to be tried again, so many times."""
        self.called.append((instruction, context))
        if instruction.count("[escalation]") < times:
            return EscalationRequest(reason="too hard")
        return then

    async def gate(self, instruction="", context=None):
        if "[escalation]" not in instruction:
            return EscalationRequest(reason="not sure")
        return {"gate_verdict": "reject", "gate_reason_code": "too_late"}

    def events(self, operation, *kinds):
        return [
            event.payload if kinds else event.kind.rpartition(".")[2]
            for event in self.session.bus.events("flow.operation.")
            if event.payload["operation"] == str(operation)
            and (not kinds or event.kind.rpartition(".")[2] in kinds)
        ]


def added(builder, kind, *after, **given):
    given.setdefault("instruction", given.get("node_id") or kind)
    return builder.add_operation(kind, depends_on=[*after], **given)


# --- a condition -----------------------------------------------------------------------------------


async def test_a_condition_is_given_the_results_and_the_context():
    work, builder, asked = Work(), Builder(), []
    one = added(builder, "told", gives={"context": {"shared": 1}, "n": 3})
    two = added(builder, "told", gives=[1, 2])

    async def when(results, context):
        asked.append((dict(results), dict(context)))
        return results[one]["n"] > len(results[two])

    last = added(builder, "told", one, two, when=when)
    got = await work.session.flow(builder.get_graph(), context={"given": 0})
    assert asked == [
        ({one: {"context": {"shared": 1}, "n": 3}, two: [1, 2]}, {"given": 0, "shared": 1})
    ]
    assert last in got["completed_operations"]


async def test_a_condition_that_is_false_skips_the_operation_and_what_depends_on_it_alone():
    work, builder = Work(), Builder()
    one = added(builder, "told")
    no = added(builder, "told", one, when=lambda results, context: False)
    after = added(builder, "told", no, when=lambda results, context: pytest.fail("it is asked"))
    both = added(builder, "told", no, one)
    got = await work.session.flow(builder.get_graph())
    assert got["skipped_operations"] == [no, after]
    assert not {no, after} & {*got["operation_results"]}
    assert both in got["completed_operations"]
    assert f"{no}_result" not in work.called[-1][1]


async def test_a_condition_is_not_given_the_result_of_an_operation_that_failed():
    work, builder, asked = Work(), Builder(), []
    one, missing = added(builder, "told"), added(builder, "nothing")
    added(builder, "told", one, missing, when=lambda results, context: asked.append(results))
    await work.session.flow(builder.get_graph())
    assert [list(results) for results in asked] == [[one]]


@pytest.mark.parametrize("streamed", [False, True])
async def test_an_error_in_a_condition_is_a_failure_of_its_operation(streamed):
    work, builder = Work(), Builder()
    one = added(builder, "told", node_id="one")
    wrong = added(builder, "told", one, node_id="wrong", when=lambda results, context: results[0])
    after = added(builder, "told", wrong, node_id="after")
    graph = builder.get_graph()
    if streamed:
        over = {e.name: e.status async for e in work.session.flow_stream(graph)}
        assert over == {"one": "completed", "wrong": "failed", "after": "skipped"}
    else:
        got = await work.session.flow(graph)
        assert got["failed_operations"] == [wrong] and got["operation_results"][wrong] == {
            "error": "0"
        }
        assert got["operation_results"][after]["failed_operations"] == [
            {"id": str(wrong), "name": "wrong"}
        ]
    assert graph[1].status is EventStatus.FAILED
    assert work.events(wrong) == ["queued", "failed"]


async def test_an_argument_called_when_is_given_with_the_operation():
    work, seen = Work(), []

    @work.session.operation()
    async def remind(when):
        seen.append(when)

    await work.session.flow([Operation(operation="remind", parameters={"when": "noon"})])
    assert seen == ["noon"]


# --- what a flow refuses before it begins ----------------------------------------------------------


def unknown_dependency(work):
    return [Operation(operation="told", name="it", depends_on=(uuid4(),))], "not in this flow"


def twice(work):
    it = Operation(operation="told", name="it")
    return [it, it], "given twice"


def circle(work):
    it, other = Operation(operation="told", name="it"), Operation(operation="told")
    it.depends_on, other.depends_on = (other.id,), (it.id,)
    return [Operation(operation="told"), it, other], "circle"


def itself(work):
    it = Operation(operation="told", name="it")
    it.depends_on = (it.id,)
    return [it], "circle"


def unknown_branch(work):
    return [Operation(operation="told", name="it", branch_id=Branch().id)], "does not have"


def another_branch(work):
    first = Operation(operation="told", branch_id=work.session.new_branch().id)
    given = {"depends_on": (first.id,), "inherit_context": True}
    other = work.session.new_branch().id
    return [
        first,
        Operation(operation="told", name="it", branch_id=other, **given),
    ], "inherit_context is not honoured"


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize(
    "make", [unknown_dependency, twice, circle, itself, unknown_branch, another_branch]
)
async def test_a_flow_that_cannot_run_is_refused_before_it_begins(make, streamed):
    work = Work()
    graph, why = make(work)
    branches = work.session.branches
    with pytest.raises(OperationError, match=why) as raised:
        if streamed:
            [event async for event in work.session.flow_stream(graph)]
        else:
            await work.session.flow(graph)
    assert "it (" in str(raised.value)
    assert work.called == [] and work.session.branches == branches
    assert not work.session.bus.events("flow.") and not work.session.store.opened
    # and the operations are free
    assert all(op.status is EventStatus.PENDING and op._flow is None for op in graph)


async def test_what_is_no_operation_is_refused():
    with pytest.raises(OperationError, match="takes Operations, not a dict"):
        await Work().session.flow([{"operation": "told"}])


async def test_an_operation_is_in_one_flow_at_a_time():
    gate = Gate()
    work = Work(gate)
    it = Operation(operation="communicate", name="it", parameters={"instruction": "one"})
    first = asyncio.create_task(work.session.flow([it]))
    await settle()
    free = Operation(operation="told")
    with pytest.raises(OperationError, match="not over yet"):
        await Session().flow([free, it])
    assert free.status is EventStatus.PENDING
    gate.free.set()
    await first
    assert gate.asked == ["one"]
    # once it is over, any flow may have it, and does not run it again
    assert (await work.session.flow([it]))["operation_results"] == {it.id: "re: one"}
    assert gate.asked == ["one"]


async def test_an_operation_that_is_tried_again_is_in_its_flow_until_the_last_try_is_over():
    """By its own status it is over, and its last try is not."""
    work, again, rest = Work(), asyncio.Event(), asyncio.Event()

    @work.session.operation()
    async def slow(instruction="", context=None):
        if "[escalation]" not in instruction:
            return EscalationRequest(reason="too hard")
        await again.wait()
        return "done"

    @work.session.operation()
    async def last():
        await rest.wait()

    hard = Operation(operation="slow", name="hard")
    end = Operation(operation="last")
    first = asyncio.create_task(work.session.flow([hard, end], reactive=True))
    await settle()
    assert hard.status is EventStatus.COMPLETED and hard.retry.status is EventStatus.PROCESSING
    after = Operation(operation="told", depends_on=(hard.id,))
    for _ in range(2):  # a flow that is refused takes nothing from the one that has it
        with pytest.raises(OperationError, match=r"hard \(.*not over yet"):
            await work.session.flow([hard, after])
    assert work.called == []

    again.set()
    await settle()
    assert not first.done()  # and still another flow may have it now, for its last answer
    other = Work()
    await other.session.flow([hard, after])
    assert other.called == [("", {f"{hard.id}_result": "done"})]
    rest.set()
    await first


async def test_after_a_try_that_was_cancelled_nothing_runs_on_the_request():
    work = Work()

    @work.session.operation()
    async def slow(instruction="", context=None):
        if "[escalation]" not in instruction:
            return EscalationRequest(reason="too hard")
        await asyncio.Event().wait()

    hard = Operation(operation="slow")
    first = asyncio.create_task(work.session.flow([hard], reactive=True))
    await settle()
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    after = Operation(operation="told", depends_on=(hard.id,))
    got = await work.session.flow([hard, after])
    assert got["skipped_operations"] == [after.id] and work.called == []


async def test_an_operation_that_a_running_flow_holds_is_not_added_to_another():
    gate = Gate()
    work = Work(gate)
    held = Operation(operation="communicate", parameters={"instruction": "one"})
    first = asyncio.create_task(work.session.flow([held]))
    await settle()
    begin = Operation(operation="told", parameters={"gives": SpawnRequest(instruction="more")})
    other = Work()
    got = await other.session.flow([begin], reactive=True, node_builder=lambda *_: held)
    assert [d["reason"] for d in got["dropped_spawns"]] == ["duplicate"]
    gate.free.set()
    assert (await first)["completed_operations"] == [held.id]


# --- the operations -------------------------------------------------------------------------------


async def test_a_flow_of_nothing_is_over_at_once():
    work = Work()
    got = await work.session.flow([])
    assert got["operation_results"] == {} and got["completed_operations"] == []
    assert [event async for event in work.session.flow_stream([])] == []


async def test_results_of_an_earlier_flow_come_before_those_of_this_one():
    work = Work()
    old = Operation(operation="told", parameters={"instruction": "old"})
    await work.session.flow([old])
    new = Operation(operation="told", parameters={"instruction": "new"})
    got = await work.session.flow([new, old])
    assert list(got["operation_results"].items()) == [(old.id, "old"), (new.id, "new")]
    assert got["completed_operations"] == [old.id, new.id]


async def test_the_arguments_may_be_a_pydantic_object_and_are_left_as_they_were():
    class Asked(BaseModel):
        instruction: str
        context: dict = {}

    work = Work()
    one = Operation(operation="told", parameters={"instruction": "one"})
    given = Asked(instruction="two", context={"own": 1})
    two = Operation(operation="told", parameters=given, depends_on=(one.id,))
    await work.session.flow([one, two], context={"shared": 2})
    assert work.called[1] == ("two", {"own": 1, f"{one.id}_result": "one", "shared": 2})
    assert given == Asked(instruction="two", context={"own": 1})
    assert one.parameters == {"instruction": "one"}


@pytest.mark.parametrize("limit, at_once", [({}, 5), ({"max_concurrent": None}, 7)])
@pytest.mark.parametrize("streamed", [False, True])
async def test_how_many_run_at_a_time(limit, at_once, streamed):
    gate = Gate()
    work, builder = Work(gate), Builder()
    for n in range(7):
        added(builder, "communicate", instruction=str(n))
    graph = builder.get_graph()

    async def go():
        if streamed:
            return [e.ok async for e in work.session.flow_stream(graph, **limit)]
        return (await work.session.flow(graph, **limit))["completed_operations"]

    flow = asyncio.create_task(go())
    await settle()
    assert len(gate.asked) == at_once
    gate.free.set()
    assert len(await flow) == 7


async def test_an_operation_that_waits_for_its_branch_takes_no_place():
    work, began, free = Work(), [], asyncio.Event()

    @work.session.operation()
    async def waits(name):
        began.append(name)
        await free.wait()

    here, there = (work.session.new_branch().id for _ in range(2))
    graph = [
        Operation(operation="waits", parameters={"name": name}, branch_id=branch)
        for name, branch in (("one", here), ("two", here), ("three", there))
    ]
    flow = asyncio.create_task(work.session.flow(graph, max_concurrent=2))
    await settle()
    assert began == ["one", "three"]
    free.set()
    await flow
    assert began == ["one", "three", "two"]


async def test_what_inherits_keeps_the_system_message_of_its_own_branch():
    work = Work(system="of the flow")
    other = Branch(chat_model=echo, system="of another")
    work.session.include_branches(other)
    given = {"operation": "communicate", "parameters": {"instruction": "go on"}}
    one = Operation(**given, branch_id=other.id)
    two = Operation(**given, depends_on=(one.id,), inherit_context=True)
    await work.session.flow([one, two])
    system, *said = kept(work.session.get_branch(two.branch_id))
    assert system[0] == "System" and "of the flow" in system[1]
    assert [name for name, _ in said] == ["Instruction", "AssistantResponse"] * 2


@pytest.mark.parametrize("there", [False, True])
async def test_an_operation_that_is_over_may_be_added_and_does_not_run_again(there):
    work = Work()
    earlier = Operation(operation="told", parameters={"instruction": "earlier"})
    await work.session.flow([earlier])
    begin = Operation(operation="told", parameters={"gives": SpawnRequest(instruction="more")})
    graph = [earlier, begin] if there else [begin]
    got = await work.session.flow(graph, reactive=True, node_builder=lambda *_: earlier)
    assert got["operation_results"][earlier.id] == "earlier"
    assert [instruction for instruction, _ in work.called] == ["earlier", ""]
    assert got["spawned_ids"] == ([] if there else [earlier.id])
    assert [d["reason"] for d in got["dropped_spawns"]] == (["duplicate"] if there else [])


async def test_a_write_the_store_did_not_take_starts_nothing_more():
    work = Work()

    @work.session.operation()
    async def unrecorded():
        raise StoreError("the disk is full", "invalid")

    # on a Branch of its own, the second waits for the place that the first gives back as it fails
    graph = [
        Operation(operation=name, branch_id=work.session.new_branch().id)
        for name in ("unrecorded", "told")
    ]
    with pytest.raises(StoreError, match="the disk is full"):
        await work.session.flow(graph, max_concurrent=1)
    assert work.called == []
    assert work.events(graph[1].id) == ["queued", "cancelled"]


async def test_a_stream_raises_a_write_the_store_did_not_take_and_gives_no_event_of_it():
    work, seen = Work(), []

    @work.session.operation()
    async def unrecorded():
        raise StoreError("the disk is full", "invalid")

    it = Operation(operation="unrecorded")
    with pytest.raises(StoreError, match="the disk is full"):
        async for event in work.session.flow_stream([it]):
            seen.append(event)
    assert seen == []
    assert work.events(it.id) == ["queued", "started", "failed"]


async def test_the_first_of_two_errors_is_the_one_that_is_raised():
    class Stop(BaseException):
        pass

    work = Work()

    @work.session.operation()
    async def first():
        await settle()
        raise Stop("first")

    @work.session.operation()
    async def second():
        try:
            await asyncio.sleep(30)
        finally:
            raise Stop("second")

    with pytest.raises(Stop, match="first"):
        await work.session.flow([Operation(operation="first"), Operation(operation="second")])


# --- another try -----------------------------------------------------------------------------------


@pytest.mark.parametrize("limit", [1, 5])
async def test_what_waits_is_given_the_result_of_the_last_try_under_the_first_id(limit):
    work, builder, asked = Work(), Builder(), []
    first = added(builder, "hard", node_id="first", times=2)

    def when(results, context):
        asked.append((dict(results), graph[0].retry.retry.status))
        return True

    added(builder, "told", first, when=when)
    graph = builder.get_graph()
    got = await work.session.flow(graph, reactive=True, max_concurrent=limit)
    assert asked == [({first: "done"}, EventStatus.COMPLETED)]
    assert work.called[-1] == ("told", {f"{first}_result": "done"})
    second = graph[0].retry
    assert got["spawned_ids"] == [second.id, second.retry.id]
    assert got["escalated_operations"] == [first, second.id]
    results = got["operation_results"]
    assert isinstance(results[first], EscalationRequest) and results[second.retry.id] == "done"
    # each try is given the request it answers, and is a step of the flow
    assert [*work.called[1][1]] == [f"{first}_result"]
    assert [*work.called[2][1]] == [f"{first}_result", f"{second.id}_result"]
    again = "first escalation retry"
    assert [(name, given) for name, given, _ in await work.session.store.told()] == [
        ("first", []),
        (again, ["first"]),
        (f"{again} escalation retry", [again]),
        (str(graph[1].id)[:8], [f"{again} escalation retry"]),
    ]


async def test_what_was_tried_again_may_have_failed():
    work, builder = Work(), Builder()

    @work.session.operation()
    async def breaks(instruction, context=None):
        if context is not None:  # the request, so this is the second try
            raise ValueError("still no")
        return EscalationRequest(reason="no")

    first = added(builder, "breaks")
    after = added(builder, "told", first)
    graph = builder.get_graph()
    got = await work.session.flow(graph, reactive=True)
    assert graph[0].status is EventStatus.COMPLETED
    assert got["failed_operations"] == [graph[0].retry.id] and got["skipped_operations"] == [after]
    assert got["operation_results"][after]["reason_code"] == "upstream_failed"


async def test_a_gate_that_is_tried_again_still_closes_the_way():
    work, builder = Work(), Builder()
    gate = added(builder, "gate", node_id="check", is_gate=True)
    other = added(builder, "told")
    after = added(builder, "told", gate, other)
    got = await work.session.flow(builder.get_graph(), reactive=True)
    (again,) = got["spawned_ids"]
    assert got["skipped_operations"] == [after]
    assert got["operation_results"][after] == {
        "skipped": True,
        "reason_code": "too_late",
        "gate_id": str(again),
        "gate_name": "check escalation retry",
    }
    # and so it does for what a later flow adds behind it
    late = added(builder, "told", gate)
    got = await work.session.flow(builder.get_graph(), reactive=True)
    assert late in got["skipped_operations"] and got["spawned_ids"] == []


async def test_what_inherits_begins_with_the_conversation_of_the_last_try():
    work = Work()

    @work.session.operation()
    async def begin(instruction="", context=None):
        if not instruction.startswith("[escalation]"):
            await work.session.default_branch.communicate("a first try")
            return EscalationRequest(reason="more")
        return await work.session.get_branch(first.retry.branch_id).communicate("a better one")

    first = Operation(operation="begin")
    last = Operation(
        operation="communicate",
        parameters={"instruction": "and then"},
        depends_on=(first.id,),
        inherit_context=True,
    )

    await work.session.flow([first, last], reactive=True)
    said = [m for m in work.session.get_branch(last.branch_id).messages if m.role == "user"]
    assert [m.content.instruction for m in said] == ["a first try", "a better one", "and then"]


async def test_a_second_flow_adds_and_tries_again_nothing_the_first_did():
    work, builder = Work(), Builder()
    hard = added(builder, "hard")
    more = added(builder, "told", gives=SpawnRequest(instruction="x", operation="communicate"))
    first = await work.session.flow(builder.get_graph(), reactive=True)
    assert len(first["spawned_ids"]) == 2 and len(builder.get_graph()) == 2
    called = len(work.called)
    late = added(builder, "told", hard, more, node_id="late")
    second = await work.session.flow(builder.get_graph(), reactive=True)
    assert second["spawned_ids"] == second["escalated_operations"] == []
    assert second["completed_operations"] == [hard, more, late]
    ((instruction, context),) = work.called[called:]
    assert instruction == "late" and context[f"{hard}_result"] == "done"


async def test_tries_count_among_what_a_flow_may_add():
    work, builder = Work(), Builder()
    first = added(builder, "hard", times=9)
    after = added(builder, "told", first)
    got = await work.session.flow(builder.get_graph(), reactive=True, max_spawn=2)
    assert got["spawned_operations"] == 2
    (dropped,) = got["dropped_spawns"]
    assert dropped["reason"] == "max_spawn_exceeded"
    assert dropped["emitter_id"] == got["spawned_ids"][-1]
    assert after in got["completed_operations"]


async def test_an_added_operation_that_waits_for_an_unknown_one_is_dropped():
    work, builder = Work(), Builder()
    begin = added(builder, "told", gives=SpawnRequest(instruction="more"))

    def build(request, emitter):
        return Operation(operation="told", depends_on=(uuid4(),))

    got = await asyncio.wait_for(
        work.session.flow(builder.get_graph(), reactive=True, node_builder=build), 5
    )
    assert [d["reason"] for d in got["dropped_spawns"]] == ["depends_on"]
    assert got["completed_operations"] == [begin]


@pytest.mark.parametrize("streamed", [False, True])
async def test_a_flow_that_is_stopped_in_another_try_leaves_nothing_behind(streamed):
    gate = Gate()
    work = Work(gate)

    @work.session.operation()
    async def stuck(instruction="", context=None):
        if instruction.startswith("[escalation]"):
            return await work.session.get_branch(first.retry.branch_id).communicate("again")
        return EscalationRequest(reason="stuck")

    first = Operation(operation="stuck")
    after = Operation(operation="told", depends_on=(first.id,))
    before = asyncio.all_tasks()
    if streamed:
        async with aclosing(work.session.flow_stream([first, after])) as events:
            async for _ in events:
                await settle()
                break
    else:
        flow = asyncio.create_task(work.session.flow([first, after], reactive=True))
        await settle()
        flow.cancel()
        with pytest.raises(asyncio.CancelledError):
            await flow
    await settle()
    assert gate.asked == ["again"] and asyncio.all_tasks() == before
    assert first.retry.status is after.status is EventStatus.CANCELLED
    assert work.events(first.retry.id)[-1] == work.events(after.id)[-1] == "cancelled"
    assert first._flow is after._flow is first.retry._flow is None
    assert (await work.session.store.flow())[0] == "cancelled"
    assert [outcome for *_, outcome in await work.session.store.told()] == ["success", "cancelled"]
