"""A run whose request says how an answer is read from a text (`RunRequest.read`, ADR-0163 D5), and what its model is
told of the language."""

import asyncio
import json

import pytest
from pydantic import BaseModel

from lionagi.runtime import Actor, Exhausted, Profile, RunRequest, Success
from lionagi.runtime.lndl import form_guidance
from tests.runtime.stores import store as fresh_store

__all__ = ()

pytestmark = pytest.mark.usefixtures("each_store")


class Sum(BaseModel):
    """What it comes to."""

    total: int


class Note(BaseModel):
    """Write a note."""

    text: str


def read(text):
    if text == "odd":
        raise ValueError("it is odd")
    return {"sum": json.loads(text)} if text.startswith("{") else None


def ask(*replies, specs=None, **request):
    """One run of the replies, and what each call was sent."""
    actor, said, seen = Actor("a", store=fresh_store()), iter(replies), []
    actor.handler(Note)(lambda req, ctx: f"kept {req.text}")

    async def backend(messages):
        seen.append([m.content for m in messages])
        return next(said)

    request = RunRequest(inputs=("q",), emits=(Sum,), read=read, **request)
    return asyncio.run(actor.run(Profile("p", specs=specs), request, backend)), seen


@pytest.mark.parametrize("answer", ['{"total": 3}', "OUT{sum: {total: 3}}"])
def test_an_answer_is_taken_in_the_language_or_as_it_is_read(answer):
    run, _ = ask(answer)
    assert isinstance(run.outcome, Success) and run.output == {"sum": Sum(total=3)}


def test_what_is_wrong_with_a_text_is_said_and_the_run_goes_on():
    run, seen = ask("four", "odd", '{"total": "x"}', '{"total": 3}')
    assert isinstance(run.outcome, Success) and run.turn == 4
    told = "your last turn gave no answer: write it as OUT{sum: {field: value, ...}}"
    for said, last in zip((told, "it is odd", "total"), seen[1:], strict=True):
        assert said in last[-1]


def test_a_text_beside_a_command_is_not_read():
    run, seen = ask('{"total": 1} <lact n1>note(text="a")</lact>', '{"total": 3}')
    assert run.output == {"sum": Sum(total=3)} and "kept a" in seen[1][-1]


def test_what_was_read_passes_accept():
    def accept(run, fields):
        return None if fields["sum"].total == 3 else "count again"

    run, seen = ask('{"total": 1}', '{"total": 3}', accept=accept)
    assert run.output == {"sum": Sum(total=3)} and "count again" in seen[1][-1]


def test_a_row_of_texts_without_an_answer_ends_the_run():
    run, seen = ask(*["four"] * 4)
    assert run.outcome == Exhausted(3, "idle") and len(seen) == 3


def test_the_model_is_told_only_how_to_call_and_how_to_answer():
    _, seen = ask("OUT{sum: {total: 3}}")
    system = seen[0][0]
    assert form_guidance("sum", commands=True) in system and "Three constructs" not in system
    assert "Write a note." in system and "What it comes to." in system


def test_a_model_without_commands_is_told_only_how_to_answer():
    _, seen = ask("OUT{sum: {total: 3}}", specs=frozenset())
    system = seen[0][0]
    assert form_guidance("sum", commands=False) in system and "What it comes to." in system
    assert "<lact" not in system and "COMMANDS" not in system
