"""What a run opens with and how it closes in the store (ADR-0158 D4 and D5): a conversation compiled once
its row is written, entries another run holds read by reference, the word for what ended it, and a table of
actors that keeps none alive."""

import asyncio
import gc
import weakref
from types import SimpleNamespace

import pytest

from lionagi.runtime import (
    Actor,
    Entry,
    Image,
    Kind,
    Prepared,
    Profile,
    RunRequest,
    StoreError,
    Success,
)
from lionagi.runtime.actor import _ACTORS, Handle, Inbound
from tests.runtime.stores import store as fresh_store

__all__ = ()

pytestmark = pytest.mark.usefixtures("each_store")

PLAIN = Profile("p", language="plain")


def opened(actor) -> list:
    """The runs an actor starts from here on, as they start."""
    runs = []
    actor.bus.subscribe("run.started", lambda ev: runs.append(actor.runs[ev.payload["run"]]))
    return runs


def ask(actor, prepare, reply="a", **request):
    request = RunRequest(prepare=prepare, **request)
    return asyncio.run(actor.run(PLAIN, request, lambda messages: reply))


def conversation(*texts: str) -> tuple[Entry, ...]:
    """Questions and answers in turn, as a history."""
    return tuple(Entry(i, Kind.TEXT if i % 2 else Kind.INPUT, text) for i, text in enumerate(texts))


def contents(entries) -> list:
    return [e.content for e in entries]


# --- prepare -----------------------------------------------------------------------------------


@pytest.mark.parametrize("awaited", [False, True])
def test_a_conversation_is_compiled_once_after_the_runs_row_is_written(awaited):
    actor, asked = Actor("o", store=fresh_store()), []
    given = Prepared(
        history=conversation("one", "1"), inputs=("two", "three"), meta={"messages": ("m3",)}
    )

    async def compile_(run):
        asked.append((run.id, (await actor.store.result(run.id))["outcome"]))
        return given

    def plainly(run):
        asked.append((run.id, None))
        return given

    run = ask(actor, compile_ if awaited else plainly)
    assert asked == [(run.id, None)] and run.outcome == Success("a")
    assert contents(run.record)[:-1] == ["one", "1", "two", "three", "a"]
    assert [e.meta for e in run.record][:4] == [{}, {}, *[{"messages": ("m3",)}] * 2]
    held = asyncio.run(actor.store.history(run.id))
    assert contents(held) == contents(run.record)
    assert [e.meta for e in held] == [e.meta for e in run.record]


def test_a_run_keeps_the_entries_made_for_it_and_copies_those_of_a_request():
    actor = Actor("o", store=fresh_store())
    history = (
        Entry(0, Kind.INPUT, "one", alias="first", meta={"k": [1]}),
        Entry(1, Kind.TEXT, "1"),
    )
    made = ask(actor, lambda run: Prepared(history=history, inputs=("two",))).record
    assert made.by_seq(0) is history[0] and made.get("first") is history[0]

    request = RunRequest(history=history, inputs=("two",))
    given = asyncio.run(actor.run(PLAIN, request, lambda messages: "a")).record
    given.by_seq(0).meta["more"] = True
    assert given.get("first") is given.by_seq(0) and history[0].meta == {"k": [1]}


@pytest.mark.parametrize("own", [{"inputs": ("q",)}, {"history": conversation("q")}])
def test_a_request_that_prepares_names_no_conversation_of_its_own(own):
    actor = Actor("o", store=fresh_store())
    runs = opened(actor)
    with pytest.raises(ValueError, match="takes its inputs and its history from it"):
        ask(actor, lambda run: Prepared(), **own)
    assert runs == []


def test_a_conversation_that_does_not_compile_ends_the_run_and_is_on_its_row():
    actor = Actor("o", store=fresh_store())
    runs = opened(actor)
    with pytest.raises(LookupError):
        ask(actor, lambda run: (_ for _ in ()).throw(LookupError("no such context")))
    with pytest.raises(ValueError, match="holds seq 4"):
        ask(actor, lambda run: Prepared(history=(Entry(4, Kind.INPUT, "q"),)))
    rows = [asyncio.run(actor.store.result(r.id)) for r in runs]
    assert [r["outcome"] for r in rows] == ["failed", "failed"]
    assert rows[0]["error"] == "LookupError: no such context"
    assert [asyncio.run(actor.store.calls(r.id)) for r in runs] == [[], []] and actor.runs == {}


def test_a_run_that_continues_another_may_prepare_what_it_replays():
    actor = Actor("o", store=fresh_store())
    first = ask(actor, lambda run: Prepared(inputs=("one",)))
    history = conversation("one", "a")
    # the store reads the run it continues whole, so what is replayed is all of it, or not its record
    run = ask(
        actor,
        lambda run: Prepared(history=history, inputs=("two",)),
        continues=first.id,
    )
    assert contents(asyncio.run(actor.store.messages(run.id)) and run.record)[:4] == [
        "one",
        "a",
        "two",
        "a",
    ]
    assert [m["text"] for m in asyncio.run(actor.store.messages(run.id))][:2] == ["two", "a"]


# --- entries by reference ----------------------------------------------------------------------


def test_a_chat_writes_its_own_entries_and_reads_the_others_through_the_run_before():
    actor, said, before = Actor("o", store=fresh_store()), [], None
    for n in range(5):
        said.append(f"question {n}")
        last, held = before, len(said) - 1

        def compile_(run, last=last, held=held, said=tuple(said)):
            return Prepared(
                history=conversation(*said[:-1]), inputs=said[-1:], replays=last, replayed=held
            )

        run = ask(actor, compile_, reply=f"answer {n}")
        own = asyncio.run(actor.store.messages(run.id))
        assert [m["seq"] for m in own] == [held, held + 1, held + 2]  # input, reply, how it ended
        row = asyncio.run(actor.store.result(run.id))
        assert (row["replays"], row["replayed"]) == ((last, held) if last else (None, None))
        assert row["continues"] is None
        history = asyncio.run(actor.store.history(run.id))
        assert contents(history) == contents(run.record) and [e.seq for e in history] == list(
            range(len(run.record))
        )
        said.append(f"answer {n}")
        before = run.id


def test_an_edited_conversation_shares_what_stands_before_the_edit():
    actor = Actor("o", store=fresh_store())
    one = ask(actor, lambda run: Prepared(inputs=("q0",)), reply="a0")
    two = ask(
        actor,
        lambda run: Prepared(
            history=conversation("q0", "a0"), inputs=("q1",), replays=one.id, replayed=2
        ),
        reply="a1",
    )
    # the first answer was edited: only the first question is as the run before had it
    three = ask(
        actor,
        lambda run: Prepared(
            history=conversation("q0", "A0", "q1", "a1"),
            inputs=("q2",),
            replays=two.id,
            replayed=1,
        ),
        reply="a2",
    )
    history = asyncio.run(actor.store.history(three.id))
    assert contents(history)[:-1] == ["q0", "A0", "q1", "a1", "q2", "a2"]
    assert [m["seq"] for m in asyncio.run(actor.store.messages(three.id))][0] == 1
    # and a run after it reads through both cuts
    four = ask(
        actor,
        lambda run: Prepared(
            history=conversation("q0", "A0", "q1"), inputs=("again",), replays=three.id, replayed=3
        ),
    )
    assert contents(asyncio.run(actor.store.history(four.id)))[:4] == ["q0", "A0", "q1", "again"]


@pytest.mark.parametrize(
    ("given", "why"),
    [
        ({"replayed": 1}, "1 entries are replayed from a run that is not named"),
        ({"replays": "r"}, "0 entries replayed from run r, of a history of 2"),
        ({"replays": "r", "replayed": 3}, "3 entries replayed from run r, of a history of 2"),
    ],
)
def test_a_reference_that_does_not_fit_the_history_is_refused(given, why):
    actor = Actor("o", store=fresh_store())
    with pytest.raises(ValueError, match=f"^{why}$"):
        ask(actor, lambda run: Prepared(history=conversation("q", "a"), **given))


def test_a_run_continues_another_or_replays_one_and_never_both():
    actor = Actor("o", store=fresh_store())
    one = ask(actor, lambda run: Prepared(inputs=("q",)))
    given = Prepared(history=conversation("q", "a"), replays=one.id, replayed=2)
    with pytest.raises(ValueError, match="never both"):
        ask(actor, lambda run: given, continues=one.id)


def test_a_store_refuses_a_reference_to_what_it_does_not_hold():
    actor = Actor("o", store=fresh_store())
    runs = opened(actor)
    one = ask(actor, lambda run: Prepared(inputs=("q",)))  # three entries: q, a, how it ended
    history = conversation("q", "a", "b", "c")
    with pytest.raises(StoreError, match="run gone is not in this store") as e:
        ask(actor, lambda run: Prepared(history=history, replays="gone", replayed=2))
    assert e.value.kind == "not_found"
    with pytest.raises(StoreError, match=f"replays 4 entries of run {one.id}, which has 3") as e:
        ask(actor, lambda run: Prepared(history=history, replays=one.id, replayed=4))
    assert e.value.kind == "invalid"
    # refused whole: no entry and no reference of either is held
    for run in runs[1:]:
        assert asyncio.run(actor.store.messages(run.id)) == []
        assert asyncio.run(actor.store.result(run.id))["replays"] is None


@pytest.mark.parametrize(
    "history",
    [
        conversation("q", "b"),  # another answer
        (Entry(0, Kind.INPUT, "q"), Entry(1, Kind.INPUT, "a")),  # the same words, of the other side
    ],
)
def test_a_store_refuses_a_replay_that_ends_on_another_entry(history):
    actor = Actor("o", store=fresh_store())
    runs = opened(actor)
    one = ask(actor, lambda run: Prepared(inputs=("q",)), reply="a")
    given = Prepared(history=history, inputs=("next",), replays=one.id, replayed=2)
    with pytest.raises(
        StoreError, match=f"replays 2 entries of run {one.id}, whose entry at seq 1 is another"
    ) as e:
        ask(actor, lambda run: given)
    assert e.value.kind == "invalid"
    assert asyncio.run(actor.store.messages(runs[-1].id)) == []
    assert asyncio.run(actor.store.result(runs[-1].id))["replays"] is None


def test_a_replayed_image_is_compared_whole_and_its_messages_are_not():
    actor = Actor("o", store=fresh_store())
    url = "data:image/png;base64,AAAA"

    def seen(detail, *ids):
        return Entry(0, Kind.INPUT, ("what is it", Image(url, detail)), meta={"messages": ids})

    async def backend(messages):
        return "a"

    backend.images = True

    def run(**given):
        request = RunRequest(prepare=lambda run: Prepared(**given))
        return asyncio.run(actor.run(PLAIN, request, backend))

    one = run(inputs=(seen("low").content,))
    with pytest.raises(StoreError, match="whose entry at seq 0 is another"):
        run(history=(seen("high"),), inputs=("next",), replays=one.id, replayed=1)
    two = run(history=(seen("low", "m1"),), inputs=("next",), replays=one.id, replayed=1)
    assert asyncio.run(actor.store.result(two.id))["replays"] == one.id
    three = run(history=(seen("low"),), inputs=("next",), replays=two.id, replayed=1)
    # the first question is two runs away by now
    with pytest.raises(StoreError, match="whose entry at seq 0 is another"):
        run(history=(seen("high"),), inputs=("next",), replays=three.id, replayed=1)
    assert run(history=(seen("low"),), inputs=("next",), replays=three.id, replayed=1).output == "a"


def test_two_runs_that_replay_each_other_hold_no_entry_to_replay():
    store = fresh_store()
    one = ask(Actor("o", store=store), lambda run: Prepared(inputs=("q",)))
    for name, other in (("a", "b"), ("b", "a")):  # rows no run writes: a file changed by hand
        bare = SimpleNamespace(id=name, actor=one.actor, profile=one.profile, bounds={})
        asyncio.run(store.open(bare))
        cols = {"replays": other, "replayed": 1}
        asyncio.run(store._tx(lambda t, name=name, cols=cols: t.set_run(name, cols), write=True))
    given = Prepared(history=conversation("q"), replays="a", replayed=1)
    with pytest.raises(StoreError, match="replays 1 entries of run a, whose entry at seq 0"):
        ask(Actor("other", store=store), lambda run: given)


def test_the_reference_is_written_once_with_the_first_entries():
    actor = Actor("o", store=fresh_store())
    runs, store = opened(actor), actor.store
    one = ask(actor, lambda run: Prepared(inputs=("q",)))
    two = ask(actor, lambda run: Prepared(inputs=("q",)))

    def replaying(run):
        return Prepared(history=conversation("q"), replays=one.id, replayed=1)

    async def backend(messages):
        run = runs[-1]
        run.store_flushed = 1  # as after a flush whose answer was lost: the reference stands
        assert await store.flush(run) == 0
        run.replays = two.id
        with pytest.raises(StoreError, match="replays another run already") as e:
            await store.flush(run)
        assert e.value.kind == "conflict"
        run.replays = one.id
        return "done"

    run = asyncio.run(actor.run(PLAIN, RunRequest(prepare=replaying), backend))
    assert asyncio.run(store.result(run.id))["replays"] == one.id
    # a reference named after entries of the run's own were written would give two entries one seq
    two.replays, two.replayed = one.id, 1
    with pytest.raises(StoreError, match="replays 1 entries of run .* its own begin at 3") as e:
        asyncio.run(store.flush(two))
    assert e.value.kind == "invalid"


def test_a_run_with_no_entry_of_its_own_holds_what_it_replays():
    actor = Actor("o", store=fresh_store())
    store, runs = actor.store, opened(actor)
    one = ask(actor, lambda run: Prepared(inputs=("q",)), reply="a")

    async def backend(messages):
        # this run has written its reference and no entry yet, and another may still replay it
        bare = runs[-1]
        assert await store.messages(bare.id) == []
        assert contents(await store.history(bare.id)) == ["q", "a"]
        given = Prepared(
            history=conversation("q", "a"), inputs=("next",), replays=bare.id, replayed=2
        )
        other = Actor("other", store=store)
        run = await other.run(PLAIN, RunRequest(prepare=lambda run: given), lambda m: "b")
        assert contents(await store.history(run.id))[:4] == ["q", "a", "next", "b"]
        over = Prepared(
            history=conversation("q", "a", "x"), inputs=("next",), replays=bare.id, replayed=3
        )
        with pytest.raises(StoreError, match="which has 2"):
            await other.run(PLAIN, RunRequest(prepare=lambda run: over), lambda m: "b")
        return "done"

    given = Prepared(history=conversation("q", "a"), replays=one.id, replayed=2)
    run = asyncio.run(actor.run(PLAIN, RunRequest(prepare=lambda run: given), backend))
    assert run.output == "done"


def test_a_run_that_continues_another_and_wrote_nothing_holds_that_ones_entries():
    store = fresh_store()
    one = ask(Actor("o", store=store), lambda run: Prepared(inputs=("q",)))  # q, a, how it ended
    bare = SimpleNamespace(id="bare", actor=one.actor, profile=one.profile, bounds={})
    asyncio.run(store.open(bare, continues=one.id))
    assert asyncio.run(store.messages("bare")) == []
    given = Prepared(history=conversation("q", "a"), inputs=("next",), replays="bare", replayed=2)
    run = ask(Actor("other", store=store), lambda run: given, reply="b")
    assert contents(asyncio.run(store.history(run.id)))[:4] == ["q", "a", "next", "b"]
    over = Prepared(history=conversation("q", "a", "b", "c"), replays="bare", replayed=4)
    with pytest.raises(StoreError, match="replays 4 entries of run bare, which has 3"):
        ask(Actor("other", store=store), lambda run: over)
    # two runs that continue each other hold nothing, and the question ends
    for name, before in (("loop-a", "loop-b"), ("loop-b", "loop-a")):
        looped = SimpleNamespace(id=name, actor=one.actor, profile=one.profile, bounds={})
        asyncio.run(store.open(looped, continues=before))
    given = Prepared(history=conversation("q"), replays="loop-a", replayed=1)
    with pytest.raises(StoreError, match="which has 0"):
        ask(Actor("other", store=store), lambda run: given)


# --- the ending --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("error", "ending", "named"),
    [
        (ValueError("no such model"), "failed", "ValueError: no such model"),
        (TimeoutError(), "timed_out", "TimeoutError"),
        (asyncio.CancelledError(), "cancelled", "CancelledError"),
        (KeyboardInterrupt(), "cancelled", "KeyboardInterrupt"),
    ],
)
@pytest.mark.parametrize("language", ["core", "plain"])
def test_the_row_of_a_run_an_error_ended_says_which_way(error, ending, named, language):
    actor = Actor("o", store=fresh_store())
    runs = opened(actor)

    def backend(messages):
        raise error

    async def main():
        try:
            await actor.run(Profile("p", language=language), RunRequest(inputs=("q",)), backend)
        except BaseException as e:
            return e

    assert asyncio.run(main()) is error
    (run,) = runs
    row = asyncio.run(actor.store.result(run.id))
    assert (row["outcome"], row["error"]) == (ending, named)
    assert run.outcome is None and (run.ending, run.error) == (ending, named)


def test_a_run_cancelled_while_an_error_is_ending_it_is_cancelled_and_names_the_error():
    actor = Actor("o", store=fresh_store())
    runs = opened(actor)

    async def main():
        task = asyncio.current_task()

        def backend(messages):
            # lands while the run waits for what it had going, after the error
            asyncio.get_running_loop().call_soon(task.cancel)
            raise ValueError("no such model")

        with pytest.raises(asyncio.CancelledError) as e:
            await actor.run(PLAIN, RunRequest(inputs=("q",)), backend)
        task.uncancel()
        assert isinstance(e.value.__cause__, ValueError)

    asyncio.run(main())
    row = asyncio.run(actor.store.result(runs[0].id))
    assert (row["outcome"], row["error"]) == ("cancelled", "ValueError: no such model")


def test_a_run_its_caller_stopped_is_stopped_and_names_no_error():
    actor = Actor("o", store=fresh_store())
    request = RunRequest(inputs=("q",))
    run = asyncio.run(actor.run(PLAIN, request, lambda m: "a", stop=lambda: True))
    row = asyncio.run(actor.store.result(run.id))
    assert (row["outcome"], row["error"]) == ("stopped", None)


# --- the table of actors -----------------------------------------------------------------------


def test_an_actor_nothing_holds_is_freed():
    held = []
    for n in range(20):
        actor = Actor(f"freed-{n}", store=fresh_store())
        ask(actor, lambda run: Prepared(inputs=("q",)))
        held.append(weakref.ref(actor))
    del actor
    gc.collect()
    assert [ref() for ref in held] == [None] * 20
    assert not any(name.startswith("freed-") for name in _ACTORS)


def test_a_run_going_on_keeps_its_actor_and_an_answer_to_a_gone_one_is_dropped():
    async def main():
        started, go = asyncio.Event(), asyncio.Event()

        async def backend(messages):
            started.set()
            await go.wait()
            return "answered"

        actor = Actor("going", store=fresh_store())
        # queued by an actor that is not there any more when the run ends
        actor.inbox.append(Inbound(Handle("h"), "do it", "asker-gone", "r", "a1"))
        answered = []
        actor.bus.subscribe("inbox.answered", answered.append)
        task = asyncio.ensure_future(actor.run(PLAIN, RunRequest(), backend))
        ref = weakref.ref(actor)
        del actor
        await started.wait()
        gc.collect()
        assert ref() is not None and _ACTORS["going"] is ref()
        go.set()
        run = await task
        assert run.output == "answered" and answered == []

    asyncio.run(main())
