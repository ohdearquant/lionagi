"""A turn's view is built from what the run has rendered already: an entry is rendered once, a hidden one
keeps no text, and what a handler does later to a value leaves what the model was shown as it was."""

import asyncio
from collections import Counter
from typing import Any

import pytest
from pydantic import BaseModel

import lionagi.runtime.actor as actor_module
from lionagi.runtime import Actor, Kind, Profile, RunRequest, Success
from tests.runtime.stores import store as fresh_store

__all__ = ()

pytestmark = pytest.mark.usefixtures("each_store")


class Rows(BaseModel):
    """Read one page of rows."""

    n: int


class Spoil(BaseModel):
    """Change an earlier result where it is held."""

    name: str


class Take(BaseModel):
    """Change what a pointer brought."""

    page: Any


READ_A = "<lact a>rows(n=1)</lact>"
READ_B = "<lact b>rows(n=2)</lact>"
DONE = 'OUT{answer: "done"}'


def play(*turns: str, watch=lambda run: None):
    """Run the turns; the run, and the messages each call was handed. `watch` sees the run at each call."""
    actor = Actor("v", store=fresh_store())

    @actor.handler(Rows, effect="read")
    def rows(req, ctx):
        return {"page": [req.n] * 3}

    @actor.handler(Spoil)
    def spoil(req, ctx):
        ctx.get(req.name)["page"].append("spoiled")
        return "changed"

    @actor.handler(Take)
    def take(req, ctx):
        req.page["page"].append("spoiled")
        return "changed"

    said, seen = iter(turns), []

    async def backend(messages):
        seen.append(messages)
        watch(next(iter(actor.runs.values())))
        return next(said)

    request = RunRequest(inputs=("go",), max_turns=len(turns))
    run = asyncio.run(actor.run(Profile("p"), request, backend))
    assert isinstance(run.outcome, Success)
    return run, seen


def shown(messages, run, alias: str) -> str:
    entry = run.record.get(alias)
    return next(m.content for m in messages if m.name == entry.name)


def test_an_entry_that_stays_in_view_is_rendered_once(monkeypatch):
    rendered, real = Counter(), actor_module._message

    def counted(run, entry):
        rendered[entry.name] += 1
        return real(run, entry)

    monkeypatch.setattr(actor_module, "_message", counted)
    run, seen = play(READ_A, READ_B, DONE)
    assert set(rendered.values()) == {1}
    assert set(rendered) == {m.name for m in seen[-1][1:]}
    # each view is the one before it, the same messages in the same places, then what is new
    for before, after in ((seen[0], seen[1]), (seen[1], seen[2])):
        assert len(after) > len(before)
        assert all(a is b for a, b in zip(before, after, strict=False))
    assert {m.run for m in seen[-1]} == {run.id}


def test_the_guidance_is_written_once_for_a_run(monkeypatch):
    asked, real = [], actor_module.lndl.guidance

    def counted(*args, **kwargs):
        asked.append(args)
        return real(*args, **kwargs)

    monkeypatch.setattr(actor_module.lndl, "guidance", counted)
    _, seen = play(READ_A, READ_B, DONE)
    assert len(seen) == 3 and len(asked) == 1
    assert seen[0][0].role == "system" and "Read one page of rows." in seen[0][0].content


def test_a_hidden_entry_keeps_no_text_and_is_whole_again_when_shown():
    kept = []

    def watch(run):
        entry = run.record.get("a")
        kept.append(entry is not None and entry.seq in run.rendered)

    run, seen = play(
        READ_A,
        '<lact h>context.hide(refs=["a"])</lact>',
        '<lact s>context.show(refs=["a"])</lact>',
        '<lact i>context.hide(refs=["a"])</lact>',
        DONE,
        watch=watch,
    )
    whole = shown(seen[1], run, "a")
    assert '{"page": [1, 1, 1]}' in whole
    placeholder = shown(seen[2], run, "a")
    assert placeholder.startswith("[hidden;") and " a rows ~" in placeholder
    assert shown(seen[3], run, "a") == whole and shown(seen[4], run, "a") == placeholder
    assert kept == [False, True, False, True, False]


def test_a_value_changed_where_it_is_held_does_not_change_what_the_model_was_shown():
    run, seen = play(READ_A, '<lact c>spoil(name="a")</lact>', DONE)
    assert run.record.get("c").kind is Kind.RESULT and run.record.get("c").content.ok
    assert "spoiled" not in shown(seen[1], run, "a")
    assert shown(seen[2], run, "a") == shown(seen[1], run, "a")


@pytest.mark.parametrize("spoil", ['spoil(name="a")', "take(page=*a)"], ids=["get", "argument"])
def test_what_a_handler_is_given_of_an_earlier_result_is_its_own_to_change(spoil):
    # hidden and shown again, the entry is rendered anew from what the record holds
    run, seen = play(
        READ_A,
        f"<lact c>{spoil}</lact>",
        '<lact h>context.hide(refs=["a"])</lact>',
        '<lact s>context.show(refs=["a"])</lact>',
        DONE,
    )
    assert run.record.get("c").content.value == "changed"
    assert run.record.get("a").content.value == {"page": [1, 1, 1]}
    assert shown(seen[4], run, "a") == shown(seen[1], run, "a")
