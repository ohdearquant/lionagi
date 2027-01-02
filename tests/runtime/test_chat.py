"""A conversation: a turn without a command is the reply and the loop waits for the next message; every
message is in one record the model reads whole; a turn with OUT{} is refused; the person ends it; and
each entry is said once, in order, as the record grows."""

import asyncio

import pytest
from pydantic import BaseModel

from lionagi.runtime import Actor, Context, Kind, Profile, RunRequest
from lionagi.runtime.actor import DEFAULT_HANDLERS, Exhausted, Reply, Stopped
from lionagi.runtime.chat import END, chat, line
from lionagi.runtime.record import Record
from tests.runtime.stores import store as fresh_store
from tests.runtime.test_actor import scripted

__all__ = ()

pytestmark = pytest.mark.usefixtures("each_store")


def asks(*messages: str | None):
    it = iter(messages)

    async def ask() -> str | None:
        return next(it)

    return ask


def talker() -> tuple[Actor, Profile]:
    return Actor("c", store=fresh_store()), Profile(name="c", system="Reply in plain text.")


def test_a_plain_turn_is_the_reply_and_the_next_message_is_in_the_same_record():
    seen = []
    inner = scripted("Hello. What would you like?", "Two, then.")

    async def backend(messages):
        seen.append(messages)
        return await inner(messages)

    actor, profile = talker()
    said: list = []
    run = asyncio.run(
        chat(actor, profile, backend, asks("hi", "how many?", "/quit"), say=said.append)
    )
    assert isinstance(run.outcome, Stopped) and run.turn == 2
    assert [e.content for e in run.record if e.kind is Kind.TEXT] == [
        "Hello. What would you like?",
        "Two, then.",
    ]
    inputs = [(e.content, e.meta.get("origin")) for e in run.record if e.kind is Kind.INPUT]
    assert inputs == [("hi", None), ("how many?", "console")]
    # the second call's view carries the whole conversation so far, and no idleness nag
    rendered = "\n".join(m.content for m in seen[1])
    assert (
        "hi" in rendered and "Hello. What would you like?" in rendered and "how many?" in rendered
    )
    assert "no LNDL" not in rendered and "nothing was executed" not in rendered
    assert [e.seq for e in said] == [e.seq for e in run.record] == list(range(len(run.record)))


def test_a_reply_stopped_at_the_output_limit_is_not_the_reply_and_the_model_goes_on():
    turns = iter([Reply("Here is the first half of", limited=True), Reply("Here is all of it.")])

    async def backend(messages):
        return next(turns)

    actor, profile = talker()
    run = asyncio.run(chat(actor, profile, backend, asks("hi", "/quit"), say=lambda e: None))
    assert isinstance(run.outcome, Stopped) and run.turn == 2
    assert [e.content for e in run.record if e.kind is Kind.TEXT] == [
        "Here is the first half of",
        "Here is all of it.",
    ]


def test_the_output_limit_is_told_once_even_when_the_next_call_is_cut_short():
    # the turn after a cut reply is interrupted: no reply came of it, and the next view does not
    # tell the limit a second time
    actor, profile = talker()
    started = asyncio.Event()
    calls: list[str] = []
    note = "stopped at the output limit"

    async def backend(messages):
        calls.append("\n".join(m.content for m in messages))
        if len(calls) == 1:
            return Reply("Here is the first half of", limited=True)
        if len(calls) == 2:
            started.set()
            await asyncio.sleep(30)
        return "Back to you."

    async def cut_when_started():
        await started.wait()
        next(iter(actor.runs.values())).interrupt()

    async def main():
        cutter = asyncio.ensure_future(cut_when_started())
        try:
            return await asyncio.wait_for(
                chat(actor, profile, backend, asks("go", "still there?", None), say=lambda e: None),
                timeout=5,
            )
        finally:
            cutter.cancel()

    asyncio.run(main())
    assert len(calls) == 3
    assert calls[1].count(note) == 1 and calls[2].count(note) == 1


@pytest.mark.parametrize("last", [None, *END, "  /q  "])
def test_the_person_ends_the_conversation_with_no_message_or_an_end_word(last):
    actor, profile = talker()
    run = asyncio.run(
        chat(actor, profile, scripted("Hello."), asks("hi", last), say=lambda e: None)
    )
    assert isinstance(run.outcome, Stopped) and run.turn == 1


@pytest.mark.parametrize("opening", [None, "/exit"])
def test_a_conversation_ended_before_its_first_message_starts_no_run(opening):
    actor, profile = talker()
    said: list = []
    run = asyncio.run(chat(actor, profile, scripted(), asks(opening), say=said.append))
    assert run is None and actor.runs == {} and said == []


def _in_turn(*messages: str | None):
    it = iter(messages)

    async def ask() -> str | None:
        await asyncio.sleep(0.002)  # another run has its turn meanwhile
        return next(it)

    return ask


async def test_conversations_at_once_on_one_actor_each_say_their_own_record():
    actor, profile = talker()
    said: dict[str, list] = {"ann": [], "bob": []}
    runs = await asyncio.gather(
        *(
            chat(
                actor,
                profile,
                scripted(f"{who} 1", f"{who} 2"),
                _in_turn(f"{who} asks", f"{who} asks more", None),
                say=said[who].append,
                origin=who,
                notice=f"{who} was here before",
            )
            for who in said
        )
    )
    for who, run in zip(said, runs, strict=True):
        assert said[who] == list(run.record)
        assert [e.content for e in run.record if e.kind is not Kind.SYSTEM] == [
            f"{who} asks",
            f"{who} was here before",
            f"{who} 1",
            f"{who} asks more",
            f"{who} 2",
        ]


async def test_a_conversation_beside_another_run_of_its_actor_says_none_of_it():
    actor, profile = talker()
    said: list = []
    job = asyncio.create_task(
        actor.run(
            profile, RunRequest(inputs=("a job",)), scripted(*["Hm."] * 2, 'OUT{answer: "done"}')
        )
    )
    run = await chat(
        actor, profile, scripted("A", "B"), _in_turn("hi", "more", None), say=said.append
    )
    await job
    assert said == list(run.record)


@pytest.mark.parametrize(("given", "turns"), [(None, 1), (2, 2)])
def test_the_turns_of_a_conversation_are_the_callers_then_the_profiles(given, turns):
    actor = Actor("c", store=fresh_store())
    profile = Profile(name="c", system="Reply.", defaults={"max_turns": 1})
    ask = asks("one", "two", "three", "four")
    named = {} if given is None else {"max_turns": given}
    run = asyncio.run(chat(actor, profile, scripted(*"abcd"), ask, say=lambda e: None, **named))
    assert isinstance(run.outcome, Exhausted) and run.turn == turns


def test_a_given_first_message_is_not_asked_for():
    actor, profile = talker()
    run = asyncio.run(
        chat(actor, profile, scripted("Hello."), asks(None), first="hi", say=lambda e: None)
    )
    assert [e.content for e in run.record if e.kind is Kind.INPUT] == ["hi"]


def test_a_resumed_conversation_tells_only_its_own_messages_as_inbound():
    """A replayed message keeps the turn it came in, a number the resumed run reaches again: the notice
    of that turn names the message that has just arrived, never the one answered before."""
    actor, profile = talker()
    asked = asks("hi", "how many?", None)
    first = asyncio.run(chat(actor, profile, scripted("Hello.", "Two."), asked, say=lambda e: None))
    seen = []
    inner = scripted("Hello again.", "Three.")

    async def backend(messages):
        seen.append(messages)
        return await inner(messages)

    actor, profile = talker()
    asked = asks("I am back", "and now?", None)
    history = first.record.entries
    run = asyncio.run(
        chat(actor, profile, backend, asked, say=lambda e: None, history=history),
    )
    old, new = [e for e in run.record if e.meta.get("inbound")]
    assert (old.content, new.content) == ("how many?", "and now?") and old.turn == new.turn == 2
    told = [row for row in seen[1][-1].content.splitlines() if "request from console" in row]
    assert [row.split(":")[0].strip() for row in told] == [new.name]


def test_a_notice_reaches_the_model_as_inbound_in_the_first_turn():
    seen = []

    async def backend(messages):
        seen.append(messages)
        return "Noted: r9 never settled."

    actor, profile = talker()
    run = asyncio.run(
        chat(
            actor,
            profile,
            backend,
            asks("hi", None),
            say=lambda e: None,
            notice="the previous session left r9 unsettled",
            origin="desk",
        )
    )
    rendered = "\n".join(m.content for m in seen[0])
    assert "r9 unsettled" in rendered and "hi" in rendered
    inputs = [(e.content, e.meta.get("origin")) for e in run.record if e.kind is Kind.INPUT]
    assert inputs == [("hi", None), ("the previous session left r9 unsettled", "desk")]


class Read(BaseModel):
    """Read a file, whole."""

    path: str


def reader(directory) -> tuple[Actor, Profile]:
    actor = Actor("c", store=fresh_store())

    @actor.handler(Read)
    async def read(req: Read, ctx: Context) -> str:  # a file of the test's directory, read whole
        return (directory / req.path).read_text()

    specs = {"read"} | {h.name for h in DEFAULT_HANDLERS}
    return actor, Profile(name="c", specs=frozenset(specs), system="Reply in plain text.")


def test_a_paused_run_hands_the_conversation_back_at_the_next_turn_even_though_it_had_not_replied(
    tmp_path,
):
    """`run.pause` is the person's interrupt: the turn in flight finishes, its results land, and the
    wait hook is called as if the model had replied; the person's next message continues the run, and
    the record holds every entry when the run ends."""
    (tmp_path / "a.txt").write_text("alpha\n")
    (tmp_path / "b.txt").write_text("beta\n")
    actor, profile = reader(tmp_path)
    backend = scripted(
        '<lact r1>read(path="a.txt")</lact>',
        '<lact r2>read(path="b.txt")</lact>',
        "You spoke, so I answer: alpha.",
    )

    def on_turn(ev):
        if ev.payload.get("turn") == 2:
            actor.runs[ev.payload["run"]].pause = True  # pressed during turn 2: it still runs whole

    off = actor.bus.subscribe("turn.started", on_turn)
    said: list = []
    try:
        run = asyncio.run(
            chat(actor, profile, backend, asks("go", "still there?", None), say=said.append)
        )
    finally:
        off()
    assert isinstance(run.outcome, Stopped) and run.turn == 3
    results = [e.alias for e in run.record if e.kind is Kind.RESULT]
    assert results == ["r1", "r2"]  # turn 2's command ran and settled before the turn came back
    inputs = [(e.content, e.turn) for e in run.record if e.kind is Kind.INPUT]
    assert inputs == [("go", 0), ("still there?", 3)]
    assert [e.seq for e in said] == list(range(len(run.record)))


def test_each_entry_is_said_as_it_lands_not_at_the_next_turn_boundary():
    # a slow tool beside an instant one: the turn and the instant result reach the log while the
    # slow one still runs; a signal in that window used to lose them and the resume notice went
    # silent about a command that had run
    class Fast(BaseModel):
        pass

    class Slow(BaseModel):
        pass

    actor = Actor("c", store=fresh_store())
    said: list = []
    seen: list = []

    @actor.handler(Fast)
    async def fast(req: Fast, ctx: Context) -> str:
        return "quick"

    @actor.handler(Slow)
    async def slow(req: Slow, ctx: Context) -> str:
        await asyncio.sleep(0.2)
        seen.append([(e.kind.name, e.alias) for e in said])
        return "late"

    specs = {"fast", "slow"} | {h.name for h in DEFAULT_HANDLERS}
    profile = Profile(name="c", specs=frozenset(specs), system="x")
    backend = scripted("<lact f1>fast()</lact><lact s1>slow()</lact>", "done")
    run = asyncio.run(chat(actor, profile, backend, asks("go", None), say=said.append))
    assert ("TEXT", None) in seen[0] and ("RESULT", "f1") in seen[0]
    assert ("RESULT", "s1") not in seen[0]
    assert [e.seq for e in said] == list(range(len(run.record)))  # and nothing said twice


def test_a_turn_with_out_is_refused_and_the_conversation_goes_on():
    actor, profile = talker()
    backend = scripted('Here it is.\nOUT{done: "yes"}', "Still here.")
    run = asyncio.run(chat(actor, profile, backend, asks("hi", "/quit"), say=lambda e: None))
    assert isinstance(run.outcome, Stopped) and run.turn == 2
    notices = [e.content for e in run.record if e.kind is Kind.SYSTEM]
    assert any(
        "this conversation has no OUT{}: the person ends it, not you; reply in text" in c
        for c in notices
    )
    assert [e.content for e in run.record if e.kind is Kind.TEXT][-1] == "Still here."


def test_a_run_that_fails_still_says_what_its_record_holds():
    async def backend(messages):
        raise RuntimeError("provider down")

    actor, profile = talker()
    said: list = []
    with pytest.raises(RuntimeError, match="provider down"):
        asyncio.run(chat(actor, profile, backend, asks("hi"), say=said.append))
    assert [(e.kind, e.content) for e in said if e.kind is Kind.INPUT] == [(Kind.INPUT, "hi")]
    assert [e.seq for e in said] == list(range(len(said)))


def test_an_interrupt_during_the_call_cuts_it_now_and_the_person_speaks_next_while_the_run_goes_on():
    """`run.interrupt()` with a backend call in flight cancels that call: the turn ends with a notice
    and no turn, the wait asks the person, and their next message continues the same run. The
    control: an interrupt while no call is in flight only pauses (False), and a real cancellation of
    the run still propagates through the same await."""
    actor, profile = talker()
    started = asyncio.Event()
    calls: list[str] = []
    cancelled: list[bool] = []

    async def backend(messages):
        calls.append("\n".join(m.content for m in messages))
        if len(calls) == 1:
            started.set()
            try:
                await asyncio.sleep(30)  # the model working, cut short
            except asyncio.CancelledError:
                cancelled.append(True)
                raise
        return "Back to you."

    interrupted: list[bool] = []

    async def cut_when_started():
        await started.wait()
        run = next(iter(actor.runs.values()))
        interrupted.append(run.interrupt())

    async def main():
        cutter = asyncio.ensure_future(cut_when_started())
        try:
            return await asyncio.wait_for(
                chat(actor, profile, backend, asks("go", "still there?", None), say=lambda e: None),
                timeout=5,
            )
        finally:
            cutter.cancel()

    run = asyncio.run(main())
    assert interrupted == [True] and cancelled == [True]
    assert isinstance(run.outcome, Stopped)
    notices = [
        e.content
        for e in run.record
        if e.kind is Kind.SYSTEM and "cut this turn short" in e.content
    ]
    assert len(notices) == 1
    assert [e.content for e in run.record if e.kind is Kind.TEXT] == ["Back to you."]
    assert [e.content for e in run.record if e.kind is Kind.INPUT] == ["go", "still there?"]
    assert "still there?" in calls[1]
    # control 1: nothing in flight means a pause, not a cut
    assert run.interrupt() is False and run.pause is True
    # control 2: cancelling the run itself still ends it through the same await
    actor2, profile2 = talker()

    async def slow(messages):
        await asyncio.sleep(30)

    async def cancel_run():
        task = asyncio.ensure_future(
            chat(actor2, profile2, slow, asks("go", None), say=lambda e: None)
        )
        await asyncio.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(cancel_run())


@pytest.mark.parametrize("order", ("interrupt then cancel", "cancel then interrupt"))
def test_a_cancel_of_the_run_that_lands_with_an_interrupt_is_the_cancel(order):
    """Both arrive before the loop wakes, so one CancelledError reaches it with `run.cut` set. The run's
    own cancellation wins: the task ends cancelled with no outcome, no second call is made and the
    wait is never asked."""
    actor, profile = talker()
    started = asyncio.Event()
    calls: list[int] = []
    asked: list[int] = []

    async def backend(messages):
        calls.append(len(messages))
        started.set()
        await asyncio.sleep(30)

    async def wait(run):
        asked.append(run.turn)
        await asyncio.sleep(30)
        return False

    async def main():
        task = asyncio.ensure_future(
            actor.run(profile, RunRequest(inputs=("go",), wait=wait), backend)
        )
        await started.wait()
        run = next(iter(actor.runs.values()))
        if order == "interrupt then cancel":
            assert run.interrupt() is True
            task.cancel()
        else:
            task.cancel()
            assert run.interrupt() is True  # the call is cancelled and has not ended yet
        done, _ = await asyncio.wait({task}, timeout=2)
        ended = bool(done)
        while (
            not task.done()
        ):  # a run that missed the cancel is still going: end it so the asserts report it
            task.cancel()
            await asyncio.wait({task}, timeout=2)
        return run, task, ended

    run, task, ended = asyncio.run(main())
    assert ended and task.cancelled()
    assert run.outcome is None and len(calls) == 1 and asked == []
    assert run.id not in actor.runs


def test_the_printed_line_names_seq_name_turn_and_origin_and_cuts_a_notice():
    record = Record("r")
    first = record.append(Kind.INPUT, "hi")
    inbound = record.append(Kind.INPUT, "more", turn=1, inbound=True, origin="console")
    reply = record.append(Kind.TEXT, "Line one\nline two", turn=1)
    notice = record.append(Kind.SYSTEM, "n" * 700, turn=1)
    assert line(first) == f"[  0 {first.name:>6} t0] hi"
    assert line(inbound) == f"[  1 {inbound.name:>6} t1] console: more"
    assert line(reply) == f"[  2 {reply.name:>6} t1] Line one\n" + " " * 18 + "line two"
    assert line(notice) == f"[  3 {notice.name:>6} t1] " + "n" * 600 + "… (100 more characters)"
