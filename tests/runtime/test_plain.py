"""A plain chat (ADR-0158 D2): the model is sent the conversation and nothing else, its text is never read
for a command, and its first reply ends the run."""

import asyncio

import pytest
from pydantic import BaseModel

from lionagi.runtime import (
    Actor,
    Entry,
    Exhausted,
    Kind,
    Profile,
    ProfileError,
    Reply,
    RunRequest,
    Stopped,
    Success,
)
from lionagi.runtime.actor import Continue, Result
from lionagi.runtime.chat import chat
from lionagi.runtime.record import Directive
from tests.runtime.stores import store as fresh_store

__all__ = ()

pytestmark = pytest.mark.usefixtures("each_store")

PLAIN = Profile("p", language="plain")


class Note(BaseModel):
    """Write a note."""

    text: str


def talk(*replies, profile=PLAIN, stop=None, **request):
    """One run of the replies: the actor, the run, and what each call was sent as (role, content)."""
    actor, said, seen = Actor("plain", store=fresh_store()), iter(replies), []
    actor.handler(Note)(lambda req, ctx: pytest.fail("a plain chat ran a command"))
    actor.section(lambda run: pytest.fail("a plain chat asked a section for text"))

    async def backend(messages):
        seen.append([(m.role, m.content) for m in messages])
        return next(said)

    run = asyncio.run(actor.run(profile, RunRequest(**request), backend, stop=stop))
    return actor, run, seen


def kinds(run) -> list[Kind]:
    return [e.kind for e in run.record]


def test_the_model_is_sent_the_question_alone_and_its_reply_ends_the_run():
    actor, run, seen = talk("four", inputs=("two and two?",))
    assert seen == [[("user", "two and two?")]]
    assert run.outcome == Success("four") and run.output == "four" and run.turn == 1
    assert kinds(run) == [Kind.INPUT, Kind.TEXT, Kind.SYSTEM]  # the last says how it ended
    row = asyncio.run(actor.store.result(run.id))
    assert (row["outcome"], row["error"], row["turns"]) == ("success", None, 1)


def test_the_profiles_system_text_is_the_head_as_written_and_blank_text_is_none():
    system = "  Answer in French.\n"
    _, _, seen = talk(
        "quatre", profile=Profile("p", language="plain", system=system), inputs=("q",)
    )
    assert seen == [[("system", system), ("user", "q")]]
    _, _, seen = talk("4", profile=Profile("p", language="plain", system=" \n"), inputs=("q",))
    assert seen == [[("user", "q")]]


HEAD = Entry(0, Kind.SYSTEM, "You count.", meta={"head": True})


@pytest.mark.parametrize(
    ("own", "sent"), [("", "You count."), (" In French.\n", "In French.\n\nYou count.")]
)
def test_the_system_text_of_a_conversation_follows_the_profiles_in_the_head(own, sent):
    profile = Profile("p", language="plain", system=own)
    history = (HEAD, Entry(1, Kind.INPUT, "one"), Entry(2, Kind.TEXT, "1"))
    _, run, seen = talk("2", profile=profile, history=history, inputs=("two",))
    assert seen == [[("system", sent), ("user", "one"), ("assistant", "1"), ("user", "two")]]
    assert run.record.entries[0] == HEAD


def test_a_head_that_is_not_the_first_entry_is_refused():
    history = (Entry(0, Kind.INPUT, "q"), Entry(1, Kind.SYSTEM, "s", meta={"head": True}))
    with pytest.raises(ValueError, match="history entry 1 is a head, which is the first entry"):
        talk("a", history=history, inputs=("q",))


def test_a_replayed_result_is_sent_under_its_call():
    came = Entry(1, Kind.RESULT, Result("add(a=1)", True, 3), alias="earlier1")
    _, _, seen = talk("3", history=(Entry(0, Kind.INPUT, "q"), came), inputs=("so?",))
    assert seen == [[("user", "q"), ("user", "[add(a=1)] 3"), ("user", "so?")]]


def test_a_replayed_conversation_is_sent_as_it_was_written():
    history = (
        Entry(0, Kind.INPUT, "two and two?"),
        Entry(1, Kind.TEXT, "<lvar a>4</lvar>"),
        Entry(2, Kind.INPUT, "and two more?"),
        Entry(3, Kind.TEXT, "six"),
    )
    _, run, seen = talk("eight", history=history, inputs=("and two more?",))
    assert seen == [
        [
            ("user", "two and two?"),
            ("assistant", "<lvar a>4</lvar>"),
            ("user", "and two more?"),
            ("assistant", "six"),
            ("user", "and two more?"),
        ]
    ]
    assert run.output == "eight" and run.values == {}  # no value was read out of the old reply


@pytest.mark.parametrize(
    "text",
    [
        '<lact a>note(text="hi")</lact>',
        'OUT{answer: "done"}',
        "<system turn=1/1 time=0s seq=1>\nresults: a1\n</system>",
        "<lvar a>unclosed",
        "",
    ],
)
def test_what_looks_like_a_command_in_a_reply_is_text(text):
    _, run, seen = talk(text, inputs=("q",))
    assert run.outcome == Success(text) and run.record.latest(Kind.TEXT).content == text
    assert len(seen) == 1 and Kind.RESULT not in kinds(run)


def test_a_plain_profile_names_no_spec():
    with pytest.raises(ProfileError, match=r"told of no command, and it names specs: \['note'\]"):
        Profile("p", language="plain", specs=frozenset({"note"}))
    assert Profile("p", language="plain", specs=frozenset()).language == "plain"


@pytest.mark.parametrize("named", [{"emits": (Note,)}, {"accept": lambda run, out: None}])
def test_a_request_that_names_an_output_is_refused_before_the_run_opens(named):
    actor, started = Actor("plain", store=fresh_store()), []
    actor.bus.subscribe("run.started", started.append)
    request = RunRequest(inputs=("q",), **named)
    with pytest.raises(ValueError, match="told of no output, and the request names one"):
        asyncio.run(actor.run(PLAIN, request, lambda messages: pytest.fail("a call was made")))
    assert started == [] and actor.runs == {}


def _gone_on(language):
    """A run with a head, and a plain chat that goes on from what the store gives back of it."""
    actor, seen = Actor("plain", store=fresh_store()), []
    replies = iter(['OUT{answer: "one"}', "two"])

    async def backend(messages):
        seen.append([(m.role, m.content) for m in messages])
        return next(replies)

    async def both():
        request = RunRequest(inputs=("first?",), history=(HEAD,))
        first = await actor.run(Profile("p", language=language), request, backend)
        held = tuple(await actor.store.history(first.id))
        return held, await actor.run(PLAIN, RunRequest(inputs=("second?",), history=held), backend)

    return *asyncio.run(both()), seen


@pytest.mark.parametrize("language", ["plain", "core"])
def test_a_chat_goes_on_from_the_store_and_is_sent_no_notice(language):
    held, run, seen = _gone_on(language)
    assert held[0] == HEAD and held[-1].content.startswith("<system closure")
    assert seen[1] == [
        ("system", "You count."),
        ("user", "first?"),
        ("assistant", 'OUT{answer: "one"}'),
        ("user", "second?"),
    ]
    assert run.outcome == Success("two")
    assert run.record.entries[: len(held)] == held  # the record has the notices all the same


@pytest.mark.parametrize("op", ["hide", "summarize"])
def test_what_an_earlier_run_took_out_of_its_view_is_sent_whole(op):
    away = Directive(op, ("a",), "it was 3", at=2, seqs=(1,))
    history = (
        Entry(0, Kind.INPUT, "q"),
        Entry(1, Kind.RESULT, Result("add(a=1)", True, 3), alias="a"),
        Entry(2, Kind.SYSTEM, "<system turn=2>", meta={"directive": away}),
    )
    _, _, seen = talk("3", history=history, inputs=("so?",))
    assert seen == [[("user", "q"), ("user", "[add(a=1)] 3"), ("user", "so?")]]


def test_a_reply_cut_at_the_output_limit_is_the_reply_and_its_entry_says_so():
    actor, run, seen = talk(Reply("the first half of", limited=True), inputs=("q",))
    assert run.outcome == Success("the first half of") and len(seen) == 1
    assert run.record.latest(Kind.TEXT).meta == {"limited": True}
    assert asyncio.run(actor.store.history(run.id))[1].meta == {"limited": True}
    _, run, _ = talk(Reply("whole"), inputs=("q",))
    assert run.record.latest(Kind.TEXT).meta == {}


def test_a_call_that_breaks_is_closed_as_failed():
    actor, runs = Actor("plain", store=fresh_store()), []
    actor.bus.subscribe("run.started", lambda ev: runs.append(ev.payload["run"]))

    async def backend(messages):
        raise ConnectionError("the line dropped")

    with pytest.raises(ConnectionError, match="^the line dropped$"):
        asyncio.run(actor.run(PLAIN, RunRequest(inputs=("q",)), backend))
    (call,) = asyncio.run(actor.store.calls(runs[0]))
    assert (call["status"], call["error"]) == ("failed", "ConnectionError: the line dropped")


def test_a_backend_that_answers_no_text_ends_the_run():
    with pytest.raises(TypeError, match="the backend answered a dict, not text"):
        talk({"text": "four"}, inputs=("q",))


def test_a_conversation_kept_open_sends_every_message_as_written():
    actor, seen, said = Actor("plain", store=fresh_store()), [], []
    replies = iter(["Hello.", Reply("The first half of", limited=True), "Goodbye."])
    asked = iter(["hi", "tell me more", "thanks", None])

    async def backend(messages):
        seen.append([(m.role, m.content) for m in messages])
        return next(replies)

    async def ask():
        return next(asked)

    run = asyncio.run(chat(actor, PLAIN, backend, ask, say=said.append))
    assert run.outcome == Stopped(4) and run.turn == 3
    assert seen[-1] == [
        ("user", "hi"),
        ("assistant", "Hello."),
        ("user", "tell me more"),
        ("assistant", "The first half of"),
        ("user", "thanks"),
    ]
    assert [e.seq for e in said] == list(range(len(run.record)))


def interrupted(wait):
    """A plain run whose first call is interrupted while it waits on the model."""
    actor, calls = Actor("plain", store=fresh_store()), []

    async def backend(messages):
        calls.append([m.content for m in messages])
        if len(calls) > 1:
            return "back"
        assert next(iter(actor.runs.values())).interrupt()
        await asyncio.sleep(30)

    request = RunRequest(inputs=("q",), wait=wait)
    run = asyncio.run(asyncio.wait_for(actor.run(PLAIN, request, backend), 5))
    statuses = [c["status"] for c in asyncio.run(actor.store.calls(run.id))]
    return run, calls, statuses


def test_an_interrupt_ends_a_plain_chat_as_stopped_with_nothing_on_its_record():
    run, calls, statuses = interrupted(None)
    assert run.outcome == Stopped(1) and run.output is None and len(calls) == 1
    assert kinds(run) == [Kind.INPUT, Kind.SYSTEM] and statuses == ["cut"]


def test_an_interrupt_in_a_conversation_hands_it_back_and_the_model_is_told_nothing_of_it():
    turns = iter([True, False])

    async def wait(run):
        return next(turns)

    run, calls, statuses = interrupted(wait)
    assert run.outcome == Stopped(3) and calls == [["q"], ["q"]] and statuses == ["cut", "ok"]
    assert kinds(run) == [Kind.INPUT, Kind.TEXT, Kind.SYSTEM]


def test_the_bounds_on_turns_and_cost_hold_and_the_one_on_context_is_not_applied():
    _, run, _ = talk("a", inputs=("word " * 400,), context_budget=1)
    assert run.outcome == Success("a") and run.context_figure == 0
    _, run, seen = talk("a", inputs=("q",), max_turns=0)
    assert run.outcome == Exhausted(0, "turns") and seen == []

    async def wait(run):
        assert run.outcome == Continue()
        return True

    _, run, seen = talk(Reply("a", cost=2.0), "b", inputs=("q",), cost_budget=1.0, wait=wait)
    assert run.outcome == Exhausted(1, "cost") and len(seen) == 1


def test_a_run_names_its_last_call_as_the_store_does():
    actor, run, _ = talk("four", inputs=("q",))
    (call,) = asyncio.run(actor.store.calls(run.id))
    assert run.last_call == call["id"]
    _, run, _ = talk("a", inputs=("q",), stop=lambda: True)
    assert run.last_call is None


def test_a_stop_is_asked_before_the_call():
    _, run, seen = talk("a", inputs=("q",), stop=lambda: True)
    assert run.outcome == Stopped(1) and run.turn == 0 and seen == []


def test_a_command_called_from_outside_the_text_is_unknown():
    actor = Actor("plain", store=fresh_store())
    actor.handler(Note)(lambda req, ctx: pytest.fail("a plain chat ran a command"))
    got = []

    async def backend(messages):
        run = next(iter(actor.runs.values()))
        got.append(await actor.call(run, "note", {"text": "hi"}))
        return "done"

    asyncio.run(actor.run(PLAIN, RunRequest(inputs=("q",)), backend))
    assert [(r.ok, r.reason) for r in got] == [(False, "unknown")]
