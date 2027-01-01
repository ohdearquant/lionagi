"""A flow over the runtime: its record, where its operations run, who waits for it and how it ends (ADR-0159 D7)."""

import asyncio
import json
import sqlite3
import time
from contextlib import aclosing, nullcontext

import pytest

from lionagi.conversation import Branch, Session
from lionagi.ln.concurrency import CancelScope
from lionagi.operations.fields import Instruct
from lionagi.operations.node import Operation
from lionagi.protocols.flow_requests import EscalationRequest, SpawnRequest
from lionagi.runtime.runstore import SqliteStore, StoreError

from ._programs import Gate, Kept, echo, settle

# 1.x warns of where 2.0.0 places a flow's operations; this is 2.0.0
pytestmark = pytest.mark.filterwarnings("error::FutureWarning")


class SaysFlows:
    """A store that says which flows were opened."""

    def __init__(self, *args):
        super().__init__(*args)
        self.flows = []

    async def open_flow(self, flow_id, *args, **given):
        await super().open_flow(flow_id, *args, **given)
        self.flows.append(flow_id)

    async def flow(self, which=0):
        row = await self.result(self.flows[which])
        return row["outcome"], row["error"], json.loads(row["output"])

    async def told(self, which=0):
        """The steps of a flow: the name, whose results it was given and how it ended."""
        return [
            (step["name"], json.loads(step["inputs_from"] or "[]"), step["outcome"])
            for step in await self.steps(self.flows[which])
        ]

    async def by_name(self, which=0):
        steps = await self.steps(self.flows[which])
        return {step["name"]: await self.result(step["run_id"]) for step in steps}


class Flows(SaysFlows, Kept):
    pass


class OnDisk(SaysFlows, SqliteStore):
    pass


def asks(text, *after, on=None, kind="communicate"):
    return kind, {"instruction": text}, after, on


def calls(kind, *after, on=None, **given):
    return kind, given, after, on


def graph(**rows):
    """The operations by name, each after others or none, and on the Branch it names or none."""
    made = {}
    for name, (kind, given, after, on) in rows.items():
        made[name] = Operation(
            operation=kind,
            parameters=given,
            name=name,
            depends_on=tuple(made[before].id for before in after),
            branch_id=None if on is None else on.id,
        )
    return [*made.values()]


def a_session(model=echo, store=None, **given):
    store = store or Flows()
    return Session(
        default_branch=Branch(chat_model=model, **given), store=store, name="work"
    ), store


def said(branch):
    return [m.content.instruction if m.role == "user" else m.response for m in branch.messages]


def ended(completed=(), failed=(), skipped=()):
    return {"completed": [*completed], "failed": [*failed], "skipped": [*skipped]}


# --- the record ------------------------------------------------------------------------------------


@pytest.mark.parametrize("kept", ["in memory", "on disk"])
async def test_a_flow_is_a_run_and_each_operation_a_step_of_it(kept, tmp_path):
    session, store = a_session(store=OnDisk(tmp_path / "runs.db") if kept == "on disk" else None)
    work = graph(one=asks("one"), two=asks("two", "one"), three=asks("three", "one", "two"))
    with store if kept == "on disk" else nullcontext():
        got = await session.flow(work)
        assert len(got["completed_operations"]) == 3
        assert (await store.result(store.flows[0]))["profile"] == "flow:work"
        assert await store.flow() == ("success", None, ended(["one", "two", "three"]))
        assert await store.told() == [
            ("one", [], "success"),
            ("two", ["one"], "success"),
            ("three", ["one", "two"], "success"),
        ]
        # what an operation asks a model is a step of the operation
        for run in (await store.by_name()).values():
            assert run["profile"] == "operation.communicate"
            assert [step["name"] for step in await store.steps(run["id"])] == ["chat"]


async def test_a_flow_returns_the_id_of_its_run():
    session = Session(default_branch=Branch(chat_model=echo), name="work")
    first = await session.flow(graph(one=asks("one"), two=asks("two", "one")))
    second = await session.flow([], reactive=True)
    assert [step["name"] for step in await session.store.steps(first["run"])] == ["one", "two"]
    flows = await session.store.runs(actor=f"session-{session.id}")
    assert [row["id"] for row in flows] == [second["run"], first["run"]]


async def test_a_chat_is_an_operation_without_steps():
    session, store = a_session()
    await session.flow(graph(one=asks("one", kind="chat"), two=asks("two", "one", kind="chat")))
    runs = await store.by_name()
    assert [run["profile"] for run in runs.values()] == ["chat", "chat"]
    assert [await store.steps(run["id"]) for run in runs.values()] == [[], []]


async def test_an_operation_that_never_ran_has_no_step():
    def wrong(view):
        raise ValueError("no answer")

    session, store = a_session(wrong)
    got = await session.flow(graph(one=asks("one"), two=asks("two", "one")), needs_all_success=True)
    assert len(got["failed_operations"]) == len(got["skipped_operations"]) == 1
    assert await store.told() == [("one", [], "failed")]
    assert await store.flow() == ("success", None, ended(failed=["one"], skipped=["two"]))


async def test_the_result_of_an_operation_that_failed_is_given_to_none():
    def sometimes(view):
        if "one" in view[-1].content:
            raise ValueError("no answer")
        return echo(view)

    session, store = a_session(sometimes)
    work = graph(one=asks("one"), two=asks("two"), three=asks("three", "one", "two"))
    await session.flow(work)
    assert (await store.told())[-1] == ("three", ["two"], "success")


@pytest.mark.parametrize("kind", ["operate", "ReAct"])
@pytest.mark.parametrize("made", [dict, Instruct])
@pytest.mark.parametrize("own", [None, {"own": "its own"}, "its own"])
async def test_an_instruct_is_given_the_results_beside_its_own_context(kind, made, own):
    asked = []

    async def model(messages):
        asked.append(" ".join(str(m.content) for m in messages))
        return "first said" if len(asked) == 1 else "done"

    session, _ = a_session(model)
    instruct = made(instruction="two", guidance="be brief", context=own)
    more = {"extension_allowed": False} if kind == "ReAct" else {}
    work = graph(one=asks("one"), two=calls(kind, "one", instruct=instruct, **more))
    await session.flow(work, context={"shared": "by the flow"})
    for part in ("two", "be brief", "first said", "by the flow", *(["its own"] if own else [])):
        assert part in asked[1], part


async def test_another_try_of_an_instruct_says_why_and_what_was_asked():
    given = []

    async def asks_again(instruct, instruction=None, context=None):
        given.append(instruction)
        return EscalationRequest(reason="too hard") if instruction is None else "done"

    session, _ = a_session()
    session.register_operation("asks_again", asks_again)
    work = graph(one=calls("asks_again", instruct={"instruction": "one"}))
    await session.flow(work, reactive=True)
    assert given == [None, "[escalation] too hard\nOriginal: one"]


# --- where an operation runs -----------------------------------------------------------------------


async def test_operations_that_can_begin_together_each_have_a_clone():
    gate = Gate()
    session, store = a_session(gate)
    flow = asyncio.create_task(session.flow(graph(one=asks("one"), two=asks("two"))))
    await settle()
    assert sorted(gate.asked) == ["one", "two"]
    gate.free.set()
    await flow
    first, *clones = session.branches
    assert said(first) == []
    assert sorted(map(said, clones)) == [["one", "re: one"], ["two", "re: two"]]
    assert all(clone.actor.store is store for clone in clones)


@pytest.mark.parametrize("how", [{"parallel": False}, {"max_concurrent": 1}])
async def test_operations_that_run_one_at_a_time_share_the_flows_branch(how):
    session, store = a_session()
    await session.flow(graph(one=asks("one"), two=asks("two")), **how)
    (branch,) = session.branches
    assert said(branch) == ["one", "re: one", "two", "re: two"]


async def test_the_one_operation_that_begins_a_flow_runs_on_its_branch():
    session, store = a_session()
    await session.flow(graph(one=asks("one"), two=asks("two", "one")))
    first, clone = session.branches
    assert said(first) == ["one", "re: one"] and said(clone)[0] == "two"


@pytest.mark.parametrize("by", [lambda branch: branch, lambda branch: branch.id])
async def test_a_flow_given_a_branch_runs_there(by):
    session, store = a_session()
    given = session.new_branch(chat_model=echo)
    await session.flow(graph(one=asks("one")), default_branch=by(given))
    assert said(given) == ["one", "re: one"] and said(session.default_branch) == []


@pytest.mark.parametrize("shared", ["another", "the flow's", "the one it was given"])
async def test_operations_on_one_branch_take_turns(shared):
    gate = Gate()
    session, store = a_session(gate)
    of_the_flow = shared == "the flow's"
    branch = session.default_branch if of_the_flow else session.new_branch(chat_model=gate)
    given = branch if shared == "the one it was given" else None
    work = graph(one=asks("one", on=None if given else branch), two=asks("two", on=branch))
    flow = asyncio.create_task(session.flow(work, default_branch=given))
    await settle()
    assert gate.asked == ["one"]
    gate.free.set()
    await flow
    assert said(branch) == ["one", "re: one", "two", "re: two"]
    assert [name for name, *_ in await store.told()] == ["one", "two"]


async def test_an_operation_a_running_one_asks_for_is_a_step_on_a_clone():
    session, store = a_session()

    @session.operation()
    async def begin():
        return SpawnRequest(instruction="more", operation="communicate")

    await session.flow(graph(first=calls("begin")), reactive=True)
    (first, _, _), (_, given_by, outcome) = await store.told()
    assert (first, given_by, outcome) == ("first", ["first"], "success")
    assert session.branches[1].actor.store is store


# --- what each Branch keeps ------------------------------------------------------------------------


async def test_a_branch_the_program_made_tells_it_and_a_clones_words_are_in_the_store():
    heard, there = [], []
    session, store = a_session(on_turn=heard.append)
    named = session.new_branch(chat_model=echo, on_turn=there.append)
    work = graph(one=asks("one"), two=asks("two", "one"), three=asks("three", on=named))
    await session.flow(work)
    (step,) = await store.steps((await store.by_name())["two"]["id"])
    asked, answered, *_ = [m["text"] for m in await store.messages(step["run_id"])]
    assert [turn.text for turn in heard] == ["one", "re: one"]
    assert [turn.text for turn in there] == ["three", "re: three"]
    assert "two" in asked and answered.startswith("re: ")


async def test_a_branch_with_a_store_of_its_own_keeps_its_runs_there():
    session, store = a_session()
    own = Kept()
    named = session.new_branch(chat_model=echo, store=own)
    await session.flow(graph(one=asks("one", on=named), two=asks("two")))
    assert [name for name, *_ in await store.told()] == ["two"]
    assert [step["name"] for step in await own.steps(store.flows[0])] == ["one"]


def test_a_branch_without_a_store_shares_the_sessions():
    joined, own = Branch(), Branch(store=Kept())
    session = Session(branches=[joined, own])
    assert joined.actor.store is session.store
    assert session.new_branch().actor.store is session.store
    assert session.split(joined).actor.store is session.store
    assert own.actor.store is own._store
    assert Session().store is not session.store
    given = Kept()
    assert Session(store=given).default_branch.actor.store is given
    with pytest.raises(TypeError, match="store keeps runs"):
        Session(store="runs.db")


async def a_chat(branch):
    await branch.chat("one")


async def a_call(branch):
    await branch.act({"function": "look", "arguments": {}})


async def a_run(branch):
    async for _ in branch.run("one", tools=True, chat_model=lambda view: "seen"):
        pass


def look():
    return "seen"


@pytest.mark.parametrize("first", [a_chat, a_call, a_run])
async def test_the_first_run_of_a_branch_settles_its_store(first):
    def a_branch(**given):
        return Branch(chat_model=echo, tools=[look], **given)

    ran, asked, own = a_branch(), a_branch(), a_branch(store=Kept())
    await first(ran)
    before, given = ran.actor.store, own.actor.store
    actor = asked.actor  # for a hook, before it has run
    session, other = Session(branches=[ran, asked, own]), Session()
    assert ran.actor.store is before and own.actor.store is given
    assert asked.actor is actor and actor.store is session.store

    session.remove_branch(asked)
    assert actor.store not in (session.store, other.store)  # it said nothing in either
    other.include_branches(asked)
    assert actor.store is other.store
    await first(asked)
    other.remove_branch(asked)
    session.include_branches(asked)
    assert asked.actor is actor and actor.store is other.store  # where its run is


# --- who waits for a flow --------------------------------------------------------------------------


async def test_another_call_on_the_flows_branch_waits_until_the_flow_is_over():
    gate = Gate()
    session, store = a_session(gate)
    branch, other = session.default_branch, session.new_branch(chat_model=gate)
    flow = asyncio.create_task(session.flow(graph(one=asks("one"), two=asks("two", "one"))))
    await settle()
    calls = [asyncio.create_task(b.communicate("mine")) for b in (branch, other)]
    await settle()
    assert gate.asked == ["one", "mine"]  # on the other Branch
    gate.free.set()
    await flow
    await asyncio.gather(*calls)
    assert "two" in gate.asked[2] and gate.asked[3:] == ["mine"]
    assert [name for name, *_ in await store.told()] == ["one", "two"]


async def test_an_operation_waits_for_the_call_made_on_its_branch_before():
    gate = Gate()
    session, store = a_session()
    named = session.new_branch(chat_model=gate)
    call = asyncio.create_task(named.communicate("mine"))
    await settle()
    flow = asyncio.create_task(session.flow(graph(one=asks("one", on=named))))
    await settle()
    assert gate.asked == ["mine"]
    gate.free.set()
    await asyncio.gather(call, flow)
    assert said(named)[::2] == ["mine", "one"]


async def test_a_call_a_condition_makes_on_the_flows_branch_is_a_step():
    heard = []
    session, store = a_session(on_turn=heard.append)

    async def when(results, context):
        return await session.default_branch.chat_and_record("may it") == "re: may it"

    (one,) = work = graph(one=asks("one"))
    one.when = when
    await session.flow(work)
    assert await store.told() == [("chat", [], "success"), ("one", [], "success")]
    assert [turn.text for turn in heard] == ["may it", "re: may it", "one", "re: one"]


async def test_a_flow_inside_an_operation_of_a_flow():
    gate = Gate()
    session, store = a_session(gate)
    branch = session.default_branch

    @session.operation()
    async def inner():
        await session.flow(graph(two=asks("two")))

    work = graph(one=calls("inner"), three=asks("three", "one", on=branch))
    flow = asyncio.create_task(session.flow(work))
    await until_asked(gate)
    call = asyncio.create_task(branch.communicate("mine"))  # waits for the outer one
    await settle()
    gate.free.set()
    await asyncio.wait_for(flow, 5)
    await call
    assert said(branch)[::2] == ["two", "three", "mine"]
    assert await store.told(0) == [("one", [], "success"), ("three", ["one"], "success")]
    assert await store.told(1) == [("two", [], "success")]


# --- how a flow ends -------------------------------------------------------------------------------


def no_clone(monkeypatch, error):
    """A flow of `TWO` cannot begin: it gives each a clone."""

    def clone(self, sender=None):
        raise error

    monkeypatch.setattr(Branch, "clone", clone)


TWO = {"one": asks("one"), "two": asks("two")}


@pytest.mark.parametrize(
    "error, outcome", [(RuntimeError("stop"), "failed"), (TimeoutError("late"), "timed_out")]
)
async def test_a_flow_that_raises_ends_as_its_error_says(error, outcome, monkeypatch):
    no_clone(monkeypatch, error)
    session, store = a_session()
    with pytest.raises(type(error)) as raised:
        await session.flow(graph(**TWO))
    assert raised.value is error
    assert await store.flow() == (outcome, f"{type(error).__name__}: {error}", ended())
    assert await session.default_branch.chat("again") == "re: again"


async def until_asked(gate):
    async with asyncio.timeout(30):
        while not gate.asked:
            await settle()


async def by_its_task(flow, gate):
    task = asyncio.create_task(flow)
    await until_asked(gate)
    task.cancel()
    await asyncio.wait({task})
    assert task.cancelled()


async def by_a_timeout(flow, gate):
    task = asyncio.create_task(flow)
    await until_asked(gate)
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(task, 0.01)


async def by_a_scope(flow, gate):
    async def end():
        await until_asked(gate)
        scope.cancel()

    with CancelScope() as scope:
        ending = asyncio.create_task(end())
        await flow
    assert scope.cancelled_caught and ending.done()


@pytest.mark.parametrize("how", [by_its_task, by_a_timeout, by_a_scope])
async def test_a_cancelled_flow_is_closed_and_lets_its_branch_go(how):
    gate = Gate()
    session, store = a_session(gate)
    await how(session.flow(graph(one=asks("one"), two=asks("two", "one"))), gate)
    assert gate.asked == ["one"]
    outcome, _, output = await store.flow()
    assert (outcome, output) == ("cancelled", ended())
    assert await store.told() == [("one", [], "cancelled")]
    gate.free.set()
    assert await session.default_branch.chat("again") == "re: again"


@pytest.mark.parametrize("write", ["open", "close"])
@pytest.mark.parametrize("reactive", [False, True])
async def test_a_store_that_does_not_take_a_run_stops_the_flow(write, reactive, monkeypatch):
    session, store = a_session()
    full = StoreError("the disk is full", "invalid")
    keeps = getattr(store, write)

    async def fills(run, **how):
        if "two" in str(run.request.inputs):
            raise full
        await keeps(run, **how)

    monkeypatch.setattr(store, write, fills)
    work = graph(one=asks("one"), two=asks("two", "one"), three=asks("three", "two"))
    with pytest.raises(StoreError) as raised:
        await session.flow(work, reactive=reactive)
    assert raised.value is full
    outcome, error, output = await store.flow()
    assert (outcome, error) == ("failed", "StoreError: the disk is full")
    assert "three" not in [name for name, *_ in await store.told()]


async def test_a_store_that_does_not_take_a_run_cancels_the_operations_under_way(monkeypatch):
    gate = Gate()
    session, store = a_session()
    keeps = store.open

    async def fills(run, **how):
        if "two" in str(run.request.inputs):
            await settle()
            raise StoreError("the disk is full", "invalid")
        await keeps(run, **how)

    monkeypatch.setattr(store, "open", fills)
    work = graph(one=asks("one", on=session.new_branch(chat_model=gate)), two=asks("two"))
    with pytest.raises(StoreError, match="the disk is full"):
        await asyncio.wait_for(session.flow(work), 5)
    assert gate.asked == ["one"]
    assert await store.told() == [("one", [], "cancelled")]


@pytest.mark.parametrize("write", ["open_flow", "close_flow"])
async def test_a_flow_the_store_does_not_take_raises(write, monkeypatch):
    session, store = a_session()

    async def full(*args, **given):
        raise StoreError("the disk is full", "invalid")

    monkeypatch.setattr(store, write, full)
    with pytest.raises(StoreError, match="the disk is full"):
        await session.flow(graph(one=asks("one")))
    assert bool(store.opened) is (write == "close_flow")
    assert await session.default_branch.chat("again") == "re: again"


async def test_a_store_that_fails_as_a_flow_ends_does_not_hide_why_it_did(monkeypatch):
    session, store = a_session()

    async def full(*args, **given):
        raise StoreError("the disk is full", "invalid")

    monkeypatch.setattr(store, "close_flow", full)
    no_clone(monkeypatch, RuntimeError("stop"))
    with pytest.raises(RuntimeError, match="stop"):
        await session.flow(graph(**TWO))


# --- a stream --------------------------------------------------------------------------------------


async def test_a_flow_gives_each_operation_as_it_ends():
    session, store = a_session()
    work = graph(one=asks("one"), two=asks("two", "one"))
    events = [(e.status, e.result) async for e in session.flow_stream(work)]
    assert events[0] == ("completed", "re: one") and events[1][0] == "completed"
    assert await store.flow() == ("success", None, ended(["one", "two"]))
    assert await store.told() == [("one", [], "success"), ("two", ["one"], "success")]


async def test_a_call_made_while_a_flow_is_read_waits_until_it_is_over():
    session, store = a_session()
    work, got = graph(one=asks("one"), two=asks("two", "one")), []
    async for event in session.flow_stream(work):
        if not got:
            got.append(await asyncio.wait_for(session.default_branch.communicate("mine"), 5))
    assert got == ["re: mine"]
    assert [name for name, *_ in await store.told()] == ["one", "two"]
    assert [(await store.result(run))["outcome"] for run in store.opened] == ["success"] * 6
    assert (await store.result(store.opened[-1]))["output"] == '"re: mine"'


async def test_closing_a_stream_cancels_the_flow():
    gate = Gate()

    async def half(view):
        return echo(view) if "two" not in view[-1].content else await gate(view)

    session, store = a_session(half)
    work = graph(one=asks("one"), two=asks("two", "one"))
    async with aclosing(session.flow_stream(work)) as events:
        async for _ in events:
            await settle()
            assert len(gate.asked) == 1
            break
    assert (await store.flow())[0] == "cancelled"
    assert await store.told() == [("one", [], "success"), ("two", ["one"], "cancelled")]
    assert await session.default_branch.chat("again") == "re: again"


async def test_a_stream_raises_what_stopped_the_flow(monkeypatch):
    session, store = a_session()

    async def full(run, **how):
        raise StoreError("the disk is full", "invalid")

    monkeypatch.setattr(store, "open", full)
    with pytest.raises(StoreError, match="the disk is full"):
        [event async for event in session.flow_stream(graph(one=asks("one")))]
    assert (await store.flow())[0] == "failed"


# --- a function as an operation --------------------------------------------------------------------


async def twice(branch, topic):
    return await branch.communicate(await branch.communicate(topic))


def twice_said(topic):
    return f"re: 're: {topic}'"  # a request is written as YAML, which quotes a colon


class Studious(Branch):
    async def research(self, topic):
        return await twice(self, topic)


@pytest.mark.parametrize("registered", [True, False])
async def test_a_program_of_its_own_is_one_run_however_often_it_asks(registered):
    store = Flows()
    kind = Branch if registered else Studious
    session = Session(default_branch=kind(chat_model=echo), store=store)

    if registered:

        @session.operation()
        async def research(topic):
            return await twice(session.default_branch, topic)

    await session.flow(graph(look=calls("research", topic="cats")))
    assert await store.told() == [("look", [], "success")]
    run = (await store.by_name())["look"]
    assert (run["profile"], run["output"]) == ("operation.research", json.dumps(twice_said("cats")))
    assert [m["text"] for m in await store.messages(run["id"])][0] == '{"topic": "cats"}'
    assert [step["name"] for step in await store.steps(run["id"])] == ["chat", "chat"]

    assert await session.run_operation("research", topic="dogs") == twice_said("dogs")
    assert len(store.flows) == 1


async def test_an_operation_may_have_any_name():
    session, store = a_session()

    async def look() -> str:
        return "found"

    session.register_operation("look up/..all", look)
    assert await session.run_operation("look up/..all") == "found"
    assert (await store.result(store.opened[0]))["profile"] == "operation.look_up__.all"


# --- on disk ---------------------------------------------------------------------------------------


def ends(store):
    return [tuple(row) for row in store._conn.execute("SELECT profile, outcome FROM runs")]


@pytest.mark.parametrize("how", [by_its_task, by_a_timeout, by_a_scope])
async def test_a_cancelled_flow_leaves_no_row_open(how, tmp_path):
    with OnDisk(tmp_path / "runs.db") as store:
        gate = Gate()
        session, _ = a_session(gate, store)
        await how(session.flow(graph(one=asks("one"), two=asks("two"))), gate)
        rows = ends(store)
        assert len(rows) >= 3 and {outcome for _, outcome in rows} == {"cancelled"}


async def test_a_stream_that_is_closed_leaves_no_row_open(tmp_path):
    async def half(view):
        return echo(view) if "two" not in view[-1].content else await Gate()(view)

    with OnDisk(tmp_path / "runs.db") as store:
        session, _ = a_session(half, store)
        work = graph(one=asks("one"), two=asks("two", "one"))
        async with aclosing(session.flow_stream(work)) as events:
            async for _ in events:
                await settle()
                break
        assert {outcome for _, outcome in ends(store)} == {"success", "cancelled"}


async def test_an_operation_a_cancel_scope_ends_leaves_no_row_open(tmp_path):
    with SqliteStore(tmp_path / "runs.db") as store:
        gate = Gate()
        branch = Branch(chat_model=gate, store=store)
        await by_a_scope(branch.communicate("one"), gate)
        assert ends(store) == [("operation.communicate", "cancelled"), ("chat", "cancelled")]


@pytest.mark.parametrize("stops", [False, True])
async def test_a_cancel_that_comes_as_a_flow_closes_waits_for_its_row(stops, monkeypatch):
    session, store = a_session()
    begun, free, keeps = asyncio.Event(), asyncio.Event(), store.close_flow

    async def slow(*args, **given):
        begun.set()
        await free.wait()
        await keeps(*args, **given)

    if stops:
        no_clone(monkeypatch, RuntimeError("stop"))
    monkeypatch.setattr(store, "close_flow", slow)
    task = asyncio.create_task(session.flow(graph(**TWO)))
    await asyncio.wait_for(begun.wait(), 5)
    task.cancel()
    await settle()
    assert not task.done()
    free.set()
    with pytest.raises(asyncio.CancelledError) as raised:
        await task
    assert isinstance(raised.value.__cause__, RuntimeError) is stops
    assert (await store.flow())[0] == ("failed" if stops else "success")
    assert await session.default_branch.chat("again") == "re: again"


async def test_a_flow_cancelled_as_its_row_is_written_runs_nothing(monkeypatch):
    gate = Gate()
    session, store = a_session(gate)
    begun, free, keeps = asyncio.Event(), asyncio.Event(), store.open_flow

    async def slow(*args, **given):
        await keeps(*args, **given)
        begun.set()
        await free.wait()

    monkeypatch.setattr(store, "open_flow", slow)
    task = asyncio.create_task(session.flow(graph(one=asks("one"))))
    await asyncio.wait_for(begun.wait(), 5)
    task.cancel()
    await settle()
    assert not task.done()
    free.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)
    assert (await store.flow())[0] == "cancelled" and await store.told() == []
    assert gate.asked == []


async def test_a_full_disk_stops_the_flow(tmp_path):
    asked = []

    def fills(view):
        asked.append(view[-1].content)
        store._conn.execute("PRAGMA max_page_count=1")  # no page more than it has
        return "word " * 40_000

    with OnDisk(tmp_path / "runs.db") as store:
        session, _ = a_session(fills, store)
        with pytest.raises(StoreError, match="full") as raised:
            await session.flow(graph(one=asks("one"), two=asks("two", "one")))
    assert raised.value.kind == "unavailable" and len(asked) == 1


async def test_a_file_that_ends_no_transaction_stops_the_flow(tmp_path):
    asked = []

    class Stuck:
        in_transaction = True

        def execute(self, sql, *args):
            if sql in ("ROLLBACK", "COMMIT"):
                raise sqlite3.OperationalError("disk I/O error")
            return conn.execute(sql, *args)

    def breaks(view):
        asked.append(view[-1].content)
        store._conn = Stuck()
        return "one"

    with OnDisk(tmp_path / "runs.db") as store:
        conn = store._conn
        session, _ = a_session(breaks, store)
        with pytest.raises(StoreError, match="disk I/O error") as raised:
            await session.flow(graph(one=asks("one"), two=asks("two", "one")))
        store._conn = conn
    assert raised.value.kind == "unavailable" and len(asked) == 1


class Slow(OnDisk):
    def _run(self, fn, write):
        time.sleep(0.02)
        return super()._run(fn, write)


async def test_a_flow_cancelled_at_any_moment_leaves_no_row_open(tmp_path):
    with Slow(tmp_path / "runs.db") as store:
        for after in range(5, 250, 20):
            session, _ = a_session(store=store)
            task = asyncio.create_task(session.flow(graph(one=asks("one"), two=asks("two"))))
            await asyncio.wait({task}, timeout=after / 1000)
            task.cancel()
            await asyncio.wait({task})
        assert len(ends(store)) > 12 and None not in {outcome for _, outcome in ends(store)}
        left = "SELECT (SELECT COUNT(*) FROM calls WHERE status = 'open'), COUNT(*) FROM steps WHERE outcome IS NULL"
        assert tuple(store._conn.execute(left).fetchone()) == (0, 0)


@pytest.mark.parametrize("refuses", [True, False])
async def test_what_refuses_a_call_on_the_branch_refuses_it_in_a_flow(refuses):
    ran = []

    def note(text: str) -> str:
        """Notes it."""
        ran.append(text)
        return text

    branch = Branch(chat_model=echo, tools=[note])
    if refuses:
        branch.actor.before(lambda run, call, request: "not that")
    session = Session(default_branch=branch)
    asked = [{"function": "note", "arguments": {"text": text}} for text in "ab"]
    done = await session.flow(
        graph(**{f"n{i}": calls("act", action_request=a) for i, a in enumerate(asked)})
    )
    assert len(session.branches) > 1  # each ran on a clone
    assert sorted(ran) == ([] if refuses else ["a", "b"])
    said = str(done["operation_results"])
    assert ("refused: not that" in said) is refuses
