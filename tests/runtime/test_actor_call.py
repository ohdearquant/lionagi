"""`Actor.call`: a command from outside the model's text, such as a command-line agent's tool call
over MCP (lionagi ADR-0157 D6), takes every command's path and lands one RESULT on the record."""

from __future__ import annotations

import asyncio

import pytest
from pydantic import BaseModel

from lionagi.runtime import Actor, Kind, Profile, Run, RunRequest


class Note(BaseModel):
    text: str


class Slow(BaseModel):
    pass


class Squat(BaseModel):
    pass


def _actor(name: str):
    actor = Actor(name)
    entered = asyncio.Event()

    @actor.handler(Note, effect="pure")
    def note(req, ctx):
        return f"noted {req.text}"

    @actor.handler(Slow)
    async def slow(req, ctx):
        entered.set()
        await asyncio.Event().wait()

    run = Run(actor, actor.check(Profile("p")), RunRequest())
    actor.runs[run.id] = run
    return actor, run, entered


def _results(run: Run) -> list:
    return [e for e in run.record.entries if e.kind is Kind.RESULT]


def test_a_call_lands_under_its_alias_and_a_name_already_held_is_suffixed():
    actor, run, _ = _actor("t-call-alias")

    async def main():
        return [await actor.call(run, "note", {"text": t}, alias="x") for t in ("a", "b")]

    first, second = asyncio.run(main())
    assert (first.ok, first.value, second.value) == (True, "noted a", "noted b")
    rows = _results(run)
    assert [e.alias for e in rows] == ["x", "x_1"]
    assert [e.content for e in rows] == [first, second]
    assert run.pending == {}


def test_a_call_on_a_run_not_live_or_under_a_record_name_is_refused():
    actor, run, _ = _actor("t-call-refused")
    other = Run(actor, actor.check(Profile("p")), RunRequest())  # never started

    async def main():
        with pytest.raises(ValueError, match="not a live run"):
            await actor.call(other, "note", {"text": "a"})
        with pytest.raises(ValueError, match="starts with _"):
            await actor.call(run, "note", {"text": "a"}, alias="_r0")

    asyncio.run(main())
    assert _results(run) == [] and _results(other) == []


def test_a_call_whose_name_is_taken_while_it_runs_answers_that_its_result_did_not_land():
    actor, run, _ = _actor("t-call-taken")

    @actor.handler(Squat)
    def squat(req, ctx):
        ctx.run.record.append(Kind.TEXT, "squatter", alias=ctx.alias)
        return "done"

    result = asyncio.run(actor.call(run, "squat", {}, alias="x"))
    assert (result.ok, result.reason, result.error) == (
        False,
        "failed",
        "its result did not land on the record",
    )
    assert _results(run) == []
    assert [alias for alias, _ in run.failed] == ["x"]
    assert run.pending == {}


def test_a_call_stepped_outside_a_task_is_refused_before_it_holds_a_name():
    actor, run, _ = _actor("t-call-no-task")

    async def main():
        loop = asyncio.get_running_loop()
        said = loop.create_future()

        def step():  # a loop callback: the loop runs, and no task is current
            coro = actor.call(run, "note", {"text": "a"})
            try:
                coro.send(None)
            except RuntimeError as e:
                said.set_result(str(e))
            except BaseException as e:  # any other end fails the test
                said.set_exception(e)

        loop.call_soon(step)
        return await said

    assert asyncio.run(main()) == "Actor.call runs inside a task"
    assert _results(run) == [] and run.pending == {}


def test_a_call_cancelled_while_its_handler_runs_lands_as_cancelled_and_is_raised_on():
    actor, run, entered = _actor("t-call-cancel")

    async def main():
        task = asyncio.create_task(actor.call(run, "slow", {}))
        await asyncio.wait_for(entered.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(main())
    (row,) = _results(run)
    assert (row.content.ok, row.content.reason, row.meta["execution"]) == (
        False,
        "cancelled",
        "completion unknown",
    )
    assert run.pending == {}
