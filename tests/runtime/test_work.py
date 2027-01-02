"""`Actor.work`: a run the program drives and no model does (ADR-0159 D2), its row written before the body
and closed after it with how the body ended."""

import asyncio
import contextlib
import json

import pytest
from pydantic import BaseModel

from lionagi.runtime import (
    Actor,
    Handler,
    Kind,
    Profile,
    ProfileError,
    RunRequest,
    StoreError,
    Success,
)
from tests.runtime.stores import store as fresh_store

__all__ = ()

pytestmark = pytest.mark.usefixtures("each_store")

WORK = Profile("operation.look")


class Find(BaseModel):
    text: str


class Wait(BaseModel):
    pass


def an_actor() -> Actor:
    actor = Actor("w", store=fresh_store())
    actor.entered = asyncio.Event()

    @actor.handler(Find, effect="pure")
    def find(req, ctx):
        return f"found {req.text}"

    @actor.handler(Wait)
    async def wait(req, ctx):
        await wait_for_ever(actor)

    return actor


async def wait_for_ever(actor: Actor) -> None:
    actor.entered.set()
    await asyncio.Event().wait()


def told(actor: Actor) -> list:
    events = []
    for kind in ("run.started", "run.completed"):
        actor.bus.subscribe(kind, lambda ev: events.append((ev.kind, dict(ev.payload))))
    return events


def test_the_row_is_open_for_the_body_and_closed_with_what_it_left():
    actor = an_actor()
    events = told(actor)

    async def main():
        async with actor.work(WORK, RunRequest(inputs=("where is it",), trigger=("t1",))) as run:
            during = await actor.store.result(run.id)
            live = actor.runs == {run.id: run}
            answer = await actor.call(run, "find", {"text": "it"}, alias="find")
            run.output = {"seen": answer.value}
        return run, during, live

    run, during, live = asyncio.run(main())
    assert live and actor.runs == {} and run.outcome == Success({"seen": "found it"})
    assert (during["outcome"], during["profile"]) == (None, "operation.look")
    assert json.loads(during["trigger"]) == ["t1"]
    row = asyncio.run(actor.store.result(run.id))
    assert (row["outcome"], row["error"], row["turns"], row["cost"]) == ("success", None, 0, 0)
    assert json.loads(row["output"]) == {"seen": "found it"}
    assert set(json.loads(row["bounds"]).values()) == {None}
    held = asyncio.run(actor.store.history(run.id))
    assert [(e.kind, e.alias) for e in held] == [
        (Kind.INPUT, None),
        (Kind.RESULT, "find"),
        (Kind.SYSTEM, None),
    ]
    assert held[0].content == "where is it" and "outcome: Success" in held[2].content
    assert asyncio.run(actor.store.calls(run.id)) == []
    assert events == [
        ("run.started", {"run": run.id, "actor": "w", "profile": "operation.look"}),
        ("run.completed", {"run": run.id, "outcome": "Success", "turns": 0}),
    ]


def test_a_body_that_leaves_nothing_succeeds_with_no_output():
    actor = an_actor()

    async def main():
        async with actor.work(WORK, RunRequest()) as run:
            pass
        return run

    run = asyncio.run(main())
    row = asyncio.run(actor.store.result(run.id))
    assert run.outcome == Success(None) and (row["outcome"], row["output"]) == ("success", None)


@pytest.mark.parametrize(
    ("error", "outcome", "said"),
    [
        (ValueError("no such place"), "failed", "ValueError: no such place"),
        (TimeoutError(), "timed_out", "TimeoutError"),
        (asyncio.CancelledError(), "cancelled", "CancelledError"),
        (KeyboardInterrupt(), "cancelled", "KeyboardInterrupt"),
    ],
)
def test_an_error_that_leaves_the_body_is_on_the_row_and_is_raised_on(error, outcome, said):
    actor = an_actor()
    events, runs = told(actor), []

    async def main():
        with pytest.raises(type(error)) as e:
            async with actor.work(WORK, RunRequest(inputs=("q",))) as run:
                runs.append(run)
                run.output = "half"
                await actor.call(run, "find", {"text": "it"})
                raise error
        assert e.value is error
        with pytest.raises(ValueError, match="not a live run"):
            await actor.call(run, "find", {"text": "it"})
        return await actor.store.result(run.id), await actor.store.history(run.id)

    row, held = asyncio.run(main())
    assert (row["outcome"], row["error"]) == (outcome, said)
    assert runs[0].outcome is None and actor.runs == {}
    assert [e.kind for e in held] == [Kind.INPUT, Kind.RESULT]
    assert [kind for kind, _ in events] == ["run.started"]


def test_a_run_whose_row_is_not_written_has_no_body_and_is_not_left_behind():
    actor = an_actor()
    taken = RunRequest(step={"flow_run_id": "f", "idx": 0, "name": "look"})

    async def main():
        async with actor.work(WORK, taken):
            pass
        async with actor.work(WORK, taken):
            raise AssertionError("the body ran")

    with pytest.raises(StoreError, match="step 0 of flow f is held with another run_id"):
        asyncio.run(main())
    assert actor.runs == {}


def test_a_profile_that_names_what_the_actor_has_not_is_refused_before_the_body():
    actor = an_actor()
    events = told(actor)

    async def main():
        async with actor.work(
            Profile("operation.look", specs=frozenset({"find", "fly"})), RunRequest()
        ):
            raise AssertionError("the body ran")

    with pytest.raises(ProfileError, match="fly"):
        asyncio.run(main())
    assert events == [] and actor.runs == {}


def test_a_call_may_bring_what_runs_it():
    actor = an_actor()
    held = dict(actor.handlers)
    seen = []

    @actor.before
    def look(run, la, request):
        seen.append((la.name, type(request)))

    async def other(req, ctx):
        return f"{req.text}, brought"

    async def main():
        async with actor.work(WORK, RunRequest()) as run:
            brought = await actor.call(run, "find", {"text": "it"}, handler=Handler(Find, other))
            named = await actor.call(run, "nowhere", {"text": 1}, handler=Handler(Find, other))
            kept = Handler(Find, other, frozenset({"disk"}))
            refused = await actor.call(run, "find", {"text": "it"}, handler=kept)
            own = await actor.call(run, "find", {"text": "it"})
        return brought, named, refused, own

    brought, named, refused, own = asyncio.run(main())
    assert (brought.spec, brought.value, own.value) == ("find", "it, brought", "found it")
    assert (named.spec, named.reason) == ("nowhere", "invalid")
    assert (refused.reason, refused.error) == ("privilege", "find requires ['disk']")
    assert seen == [("find", Find)] * 2 and actor.handlers == held


def test_a_model_does_not_reach_what_the_program_brought():
    actor = an_actor()
    ran = []

    def other(req, ctx):
        ran.append(req.text)
        return "brought"

    async def model(messages):
        (run,) = actor.runs.values()
        if run.turn > 1:
            return "OUT{}"
        await actor.call(run, "theirs", {"text": "program"}, handler=Handler(Find, other))
        return '<lact a1>theirs(text="model")</lact><lact a2>find(text="model")</lact>'

    run = asyncio.run(
        actor.run(Profile("p", specs=frozenset({"wait"})), RunRequest(inputs=("q",)), model)
    )
    assert ran == ["program"]
    refused = {e.alias: e.content for e in run.record.of_kind(Kind.RESULT) if e.alias != "call"}
    assert {a: (r.spec, r.reason) for a, r in refused.items()} == {
        "a1": ("theirs", "unknown"),
        "a2": ("find", "unknown"),
    }


def test_a_models_turn_in_the_body_is_a_step_of_the_run():
    actor = an_actor()

    async def main():
        async with actor.work(WORK, RunRequest(inputs=("q",))) as run:
            step = {"flow_run_id": run.id, "idx": 0, "name": "chat"}
            plain = Profile("chat", language="plain")
            turn = await actor.run(plain, RunRequest(inputs=("q",), step=step), lambda m: "a")
            run.output = turn.output
        return run, turn, await actor.store.steps(run.id)

    run, turn, steps = asyncio.run(main())
    assert run.output == "a"
    assert [(s["run_id"], s["name"], s["outcome"]) for s in steps] == [(turn.id, "chat", "success")]


def test_a_call_still_running_when_the_body_ends_is_cancelled():
    actor = an_actor()

    async def main():
        async with actor.work(WORK, RunRequest()) as run:
            left = asyncio.ensure_future(actor.call(run, "wait", {}))
            await actor.entered.wait()
        with pytest.raises(asyncio.CancelledError):
            await left
        return run

    run = asyncio.run(main())
    assert run.outcome == Success(None) and run.pending == {}


def test_a_run_waits_for_the_call_it_cancels_and_its_result_is_stored():
    actor, left = Actor("w", store=fresh_store()), []

    @actor.handler(Wait)
    async def wait(req, ctx):
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0.01)
            left.append(True)

    async def main():
        async with actor.work(WORK, RunRequest(inputs=("go",))) as run:
            calling = asyncio.create_task(actor.call(run, "wait", {}))
            await asyncio.sleep(0)
        assert left == [True]
        held = await actor.store.history(run.id)
        await asyncio.wait([calling])
        return held

    held = asyncio.run(main())
    assert [e.content.reason for e in held if e.kind is Kind.RESULT] == ["cancelled"]


def test_a_cancel_is_raised_on_as_it_arrived():
    """A timeout knows its own cancel by the message, so one raised in its place would be nobody's."""
    actor = an_actor()
    cleaning, release = asyncio.Event(), asyncio.Event()

    class Slow(BaseModel):
        pass

    @actor.handler(Slow)
    async def slow(req, ctx):
        try:
            await wait_for_ever(actor)
        finally:
            cleaning.set()
            await release.wait()

    async def broken():
        async with actor.work(WORK, RunRequest()) as run:
            left = asyncio.ensure_future(actor.call(run, "slow", {}))
            await actor.entered.wait()
            raise ValueError(f"nothing waits for {left!r}")

    async def main():
        async with actor.work(WORK, RunRequest()) as run:
            call = asyncio.ensure_future(actor.call(run, "wait", {}))
            await actor.entered.wait()
            call.cancel("the call's time is up")
            with pytest.raises(asyncio.CancelledError) as called:
                await call
        actor.entered.clear()
        task = asyncio.ensure_future(
            broken()
        )  # and one that arrives as a broken run is seen through
        await cleaning.wait()
        task.cancel("the run's time is up")
        await asyncio.sleep(0)
        release.set()
        with pytest.raises(asyncio.CancelledError) as ran:
            await task
        return called.value, ran.value

    called, ran = asyncio.run(main())
    assert (called.args, ran.args) == (("the call's time is up",), ("the run's time is up",))
    assert isinstance(ran.__cause__, ValueError)


@pytest.mark.parametrize("error", [None, ValueError("no such place")])
def test_an_answer_another_actor_still_owes_is_not_waited_for(error):
    actor, other = an_actor(), Actor("other", store=fresh_store())

    class Ask(BaseModel):
        pass

    @actor.handler(Ask)
    def ask(req, ctx):
        other.queue("a question", ctx)
        return "asked"

    async def main():
        with contextlib.suppress(ValueError):
            async with actor.work(WORK, RunRequest()) as run:
                await actor.call(run, "ask", {})
                ((_, answer),) = run.asked.values()
                if error is not None:
                    raise error
        return answer

    assert asyncio.run(main()).cancelled()


@pytest.mark.parametrize(
    ("said", "named"),
    [
        ({"max_turns": 3}, "max_turns"),
        ({"wait": lambda run: False, "replays": "r"}, "wait, replays"),
        ({"prepare": lambda run: None}, "prepare"),
        ({"extend": lambda *a: False}, "extend"),
    ],
)
def test_a_request_that_speaks_of_a_models_turns_is_refused(said, named):
    actor = an_actor()
    events = told(actor)

    async def main():
        async with actor.work(WORK, RunRequest(inputs=("q",), **said)):
            raise AssertionError("the body ran")

    with pytest.raises(ValueError, match=f"^{named}: a run the program drives asks no model"):
        asyncio.run(main())
    assert events == []


def held_as_it_closes(actor, write):
    """The store's `write` waits until it is let go."""
    begun, free, keeps = asyncio.Event(), asyncio.Event(), getattr(actor.store, write)

    async def slow(*args, **given):
        begun.set()
        await free.wait()
        return await keeps(*args, **given)

    setattr(actor.store, write, slow)
    return begun, free


@pytest.mark.parametrize("error", [None, ValueError("no such file")])
def test_a_cancel_that_comes_as_a_run_closes_waits_for_its_row(error):
    actor = an_actor()
    events, runs = told(actor), []

    async def work():
        async with actor.work(WORK, RunRequest()) as run:
            runs.append(run)
            if error is not None:
                raise error

    async def main():
        begun, free = held_as_it_closes(actor, "close")
        task = asyncio.ensure_future(work())
        await begun.wait()
        for _ in range(3):  # as a cancel scope does, at every wait
            task.cancel("time is up")
            await asyncio.sleep(0)
        assert not task.done()
        free.set()
        with pytest.raises(asyncio.CancelledError, match="time is up") as e:
            await task
        return e.value, await actor.store.result(runs[0].id)

    raised, row = asyncio.run(main())
    assert raised.__cause__ is error and actor.runs == {}
    if error is None:
        assert (row["outcome"], row["error"]) == ("success", None)
        assert [kind for kind, _ in events] == ["run.started", "run.completed"]
    else:
        assert (row["outcome"], row["error"]) == ("failed", "ValueError: no such file")


def test_a_cancelled_models_call_is_closed_and_then_its_run():
    actor, runs = an_actor(), []
    actor.bus.subscribe("run.started", lambda ev: runs.append(ev.payload["run"]))

    async def main():
        begun, free = held_as_it_closes(actor, "call_close")
        plain = Profile("chat", language="plain")
        asked = actor.run(plain, RunRequest(inputs=("q",)), lambda m: wait_for_ever(actor))
        task = asyncio.ensure_future(asked)
        await actor.entered.wait()
        task.cancel()
        await begun.wait()
        task.cancel()
        await asyncio.sleep(0)
        free.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        return await actor.store.result(runs[0]), await actor.store.calls(runs[0])

    row, (call,) = asyncio.run(main())
    assert (row["outcome"], call["status"]) == ("cancelled", "failed")


@pytest.mark.parametrize("write", ["open", "flush", "call_open", "call_close"])
def test_a_cancel_that_comes_as_a_row_is_written_leaves_none_open(write):
    """The write is done and its caller has not heard so, as when a store writes on a thread."""
    actor, runs = an_actor(), []
    actor.bus.subscribe("run.started", lambda ev: runs.append(ev.payload["run"]))

    async def main():
        begun, free, keeps = asyncio.Event(), asyncio.Event(), getattr(actor.store, write)

        async def slow(*args, **given):
            done = await keeps(*args, **given)
            begun.set()
            await free.wait()
            return done

        setattr(actor.store, write, slow)
        plain = Profile("chat", language="plain")
        task = asyncio.ensure_future(actor.run(plain, RunRequest(inputs=("q",)), lambda m: "a"))
        await begun.wait()
        for _ in range(3):
            task.cancel()
            await asyncio.sleep(0)
        assert not task.done()
        free.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        return await actor.store.result(runs[0]), await actor.store.calls(runs[0])

    row, calls = asyncio.run(main())
    assert row["outcome"] == "cancelled" and actor.runs == {}
    ended = {"open": [], "flush": [], "call_open": ["failed"], "call_close": ["ok"]}
    assert [call["status"] for call in calls] == ended[write]
