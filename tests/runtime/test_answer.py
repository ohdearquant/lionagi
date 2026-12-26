"""A run that ends with its model's answer (`RunRequest.answer`, ADR-0159 D5): the first turn with text and no
command is the output, and what may have been meant as a command is asked about once."""

import asyncio
import json

import pytest
from pydantic import BaseModel

from lionagi.runtime import Actor, Exhausted, Kind, Profile, Reply, RunRequest, Success
from lionagi.runtime.lndl import guidance, prose
from tests.runtime.stores import store as fresh_store

__all__ = ()

pytestmark = pytest.mark.usefixtures("each_store")

AGAIN = "your last turn was not taken as your answer: "
BLANK = "your last turn held no command and no text; "
CODE = "Use this:\n\n    if x:\n        go()\n\n<lvar a>1</lvar>\n  done "


class Note(BaseModel):
    """Write a note."""

    text: str


def ask(*replies, profile=None, **request):
    """One run of the replies: the run, the notes written, and what each call was sent."""
    actor, said, seen, notes = Actor("a", store=fresh_store()), iter(replies), [], []
    actor.heard = []
    actor.bus.subscribe("command.requested", lambda ev: actor.heard.append(dict(ev.payload)))

    @actor.handler(Note)
    def note(req, ctx):
        notes.append(req.text)
        return f"kept {req.text}"

    async def backend(messages):
        seen.append([(m.role, m.content) for m in messages])
        return next(said)

    request = RunRequest(inputs=("q",), answer=True, **request)
    run = asyncio.run(actor.run(profile or Profile("p"), request, backend))
    return run, notes, seen


def row(run) -> tuple:
    held = asyncio.run(run.actor.store.result(run.id))
    return held["outcome"], held["output"] and json.loads(held["output"]), held["turns"]


def test_the_first_turn_of_text_is_the_output():
    run, notes, seen = ask("four")
    assert run.outcome == Success("four") and run.output == "four" and notes == []
    assert row(run) == ("success", "four", 1)
    ((role, system), *_) = seen[0]
    assert role == "system" and "OUT{" not in system and "note: Write a note." in system
    assert "Two constructs" in system and "is your answer: it ends the run." in system


def test_a_turn_with_a_command_goes_on_and_what_it_says_beside_it_is_no_answer():
    run, notes, seen = ask('I look first. <lact n1>note(text="a")</lact>', "It is noted.")
    assert notes == ["a"] and row(run) == ("success", "It is noted.", 2)
    assert "n1 (_r" in seen[1][-1][1] and "kept a" in seen[1][-1][1]
    heard = {"run": run.id, "alias": "n1", "name": "note", "args": {"text": "a"}}
    assert run.actor.heard == [heard]


def test_the_answer_is_the_text_as_it_was_written_without_its_tags():
    run, _, _ = ask(CODE)
    assert run.output == "Use this:\n\n    if x:\n        go()\n\n\n  done"
    whole = "  indented\n\n\n\nlast  "
    assert ask(whole)[0].output == whole == prose(whole)


@pytest.mark.parametrize(
    ("written", "told"),
    [
        (
            "I write <note>x</note>",
            "<note> is not a command call, write <lact a1>note(...)</lact>; ",
        ),
        ("See <lact a1> for it", ""),
        ("It is 4. OUT{answer: 4}", ""),
    ],
)
def test_text_that_may_have_been_a_command_is_asked_about_once(written, told):
    run, notes, seen = ask(written, written)
    assert notes == [] and row(run)[0] == "success" and run.turn == 2
    assert run.output == written.replace(" OUT{answer: 4}", "")
    asked = f"{AGAIN}{told}if it was your answer, write it again"
    assert asked in seen[1][-1][1]
    if "OUT" in written:
        said = "OUT: this run fills no output; a turn with text and no command is the answer"
        assert said in seen[1][-1][1]


def test_a_command_between_two_doubted_turns_asks_again():
    doubted = "I write <note>x</note>"
    run, notes, seen = ask(doubted, '<lact n1>note(text="a")</lact>', doubted, doubted)
    assert run.turn == 4 and notes == ["a"] and AGAIN in seen[1][-1][1] and AGAIN in seen[3][-1][1]
    assert AGAIN not in seen[2][-1][1]


def test_a_tag_quoted_in_code_is_text():
    text = "Write `<note>` as `<lact a1>note(...)</lact>`, or OUT{} at last"
    run, _, seen = ask(text.replace("`<note>`", "a tag"))
    assert len(seen) == 1 and run.output.startswith("Write a tag as `<lact a1>")


def test_a_turn_without_text_is_no_answer_and_a_row_of_them_ends_the_run():
    run, _, seen = ask(" \n", "<lvar a>1</lvar>", "four")
    assert run.output == "four"
    assert BLANK in seen[1][-1][1] and BLANK in seen[2][-1][1]
    run, _, seen = ask("", "", "", "never asked")
    assert run.outcome == Exhausted(3, "idle") and run.output is None and len(seen) == 3


def test_a_reply_stopped_at_the_output_limit():
    run, _, seen = ask(Reply("a long answer, cut", limited=True))
    assert run.output == "a long answer, cut" and len(seen) == 1
    assert run.record.latest(Kind.TEXT).meta["limited"] is True
    cut = Reply('I write <lact n1>note(text="a', limited=True)
    run, notes, seen = ask(
        cut, cut, "short"
    )  # it may be the start of a call, however often it comes
    assert run.output == "short" and notes == [] and len(seen) == 3
    assert "stopped at the output limit" in seen[1][-1][1] and AGAIN not in seen[1][-1][1]


@pytest.mark.parametrize(
    "said",
    [
        {"emits": (Note,)},
        {"accept": lambda run, out: None},
        {"wait": lambda run: False},
        {"profile": Profile("p", language="plain")},
        {"profile": Profile("p", language="program")},
    ],
)
def test_a_request_that_ends_another_way_is_refused(said):
    with pytest.raises(ValueError, match="`answer` ends a run with its model's text"):
        ask("four", **said)


def test_the_guidance_without_an_answer_is_as_it_was():
    assert "Three constructs" in guidance() and "OUT{name: [a1, ...]}" in guidance()
    assert "OUT" not in guidance(answer=True)
