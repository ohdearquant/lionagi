"""What `Branch.run` keeps of the runtime below it: effects, privileges, the view and the bounds."""

from __future__ import annotations

import asyncio

import pytest
from pydantic import BaseModel

from lionagi._errors import ExecutionError
from lionagi.conversation import Branch
from lionagi.protocols.messages import ActionRequest, ActionResponse
from lionagi.runtime.actor import Handler, Reply


class Model:
    """Answers in order, and keeps what it was shown."""

    def __init__(self, *answers):
        self.answers, self.shown = list(answers), []

    def __call__(self, view):
        self.shown.append([m.content for m in view])
        return self.answers.pop(0)


class Look(BaseModel):
    """Look at one thing."""

    n: int


class Change(BaseModel):
    """Change one thing."""

    n: int


class Open(BaseModel):
    """Open the vault."""


def calls(*asked):
    return " ".join(f"<lact c{i}>{call}</lact>" for i, call in enumerate(asked))


async def everything(run):
    return [message async for message in run]


class Work:
    """Handlers whose calls say when they begin and end."""

    def __init__(self):
        self.said, self.under_way, self.most = [], 0, 0

    async def __call__(self, request, _):
        self.under_way += 1
        self.most = max(self.most, self.under_way)
        self.said.append(("begun", request.n))
        await asyncio.sleep(0.03 * (3 - request.n))  # the first asked for ends last
        self.said.append(("ended", request.n))
        self.under_way -= 1
        return request.n


async def test_calls_that_only_read_are_made_together_and_told_of_in_their_order():
    work, turns = Work(), []
    model = Model(calls("look(n=0)", "look(n=1)", "look(n=2)"), "done")
    branch = Branch(
        chat_model=model, tools=[Handler(Look, work, effect="read")], on_turn=turns.append
    )
    messages = await everything(branch.run("Go", tools=True))
    assert work.most == 3
    assert [n for what, n in work.said if what == "ended"] == [2, 1, 0]
    asked = [m.content.arguments["n"] for m in messages if isinstance(m, ActionRequest)]
    got = {
        m.content.action_request_id: m.content.output
        for m in messages
        if isinstance(m, ActionResponse)
    }
    assert asked == [0, 1, 2]
    assert [
        got[str(m.id)] if str(m.id) in got else got[m.id]
        for m in messages
        if isinstance(m, ActionRequest)
    ] == [0, 1, 2]
    assert [[c.result for c in turn.calls] for turn in turns] == [[], [0, 1, 2], []]


async def test_a_call_that_writes_waits_for_the_ones_before_it():
    work = Work()
    model = Model(calls("look(n=0)", "change(n=1)", "look(n=2)"), "done")
    tools = [Handler(Look, work, effect="read"), Handler(Change, work)]
    await everything(Branch(chat_model=model, tools=tools).run("Go", tools=True))
    assert work.most == 1
    assert [n for what, n in work.said if what == "begun"] == [0, 1, 2]


async def test_a_program_that_leaves_before_the_calls_are_made_ends_the_run():
    work = Work()
    model = Model(calls("look(n=0)", "look(n=1)"), "done")
    branch = Branch(chat_model=model, tools=[Handler(Look, work, effect="read")])
    run = branch.run("Go", tools=True)
    async for message in run:
        if isinstance(message, ActionRequest):
            break
    await run.aclose()
    assert work.said == []
    assert len(model.shown) == 1


async def opened(*_):
    return "open"


def vault(*answers, **given):
    tool = Handler(Open, opened, frozenset({"vault"}))
    return Branch(chat_model=Model(*answers), tools=[tool], **given)


def outputs(branch):
    return [m.content.output for m in branch.messages if isinstance(m, ActionResponse)]


async def test_a_tool_that_requires_a_privilege_runs_where_the_branch_has_it():
    branch = vault(calls("open()"), "done", privileges=["vault"])
    await everything(branch.run("Go", tools=True))
    await branch.act({"function": "open", "arguments": {}})
    await branch.clone().act({"function": "open", "arguments": {}})
    assert outputs(branch) == ["open", "open"]
    again = branch.clone()
    await again.act({"function": "open", "arguments": {}})
    assert outputs(again) == ["open"] * 3
    assert "vault" not in str(branch.to_dict()["metadata"])
    assert Branch.from_dict(branch.to_dict(), chat_model=Model()).actor.privileges == frozenset()


@pytest.mark.parametrize("given", [{}, {"privileges": ["other"]}])
async def test_a_tool_that_requires_a_privilege_the_branch_has_not_is_refused(given):
    branch = vault(calls("open()"), "done", **given)
    await everything(branch.run("Go", tools=True))
    [refused] = outputs(branch)
    assert refused["error"] == "open requires ['vault']"


def test_privileges_are_names_not_a_text():
    with pytest.raises(TypeError, match="pass \\('vault',\\) for one"):
        vault(privileges="vault")


async def test_a_result_a_long_run_took_out_of_view_can_be_brought_back():
    async def look(request, _):
        return f"page {request.n}: " + "word " * 30_000

    model = Model(
        calls("look(n=1)"),
        "<lact x1>look(n=2)</lact>",
        '<lact x2>context.show(refs=["c0"])</lact>',
        '<lact x3>context.show(refs=["nobody"])</lact>',
        "<lact x4>context.show(what=1)</lact>",  # refused before it is run
        "done",
    )
    branch = Branch(chat_model=model, tools=[Handler(Look, look, effect="read")])
    messages = await everything(branch.run("Go", tools=True))

    def pages(view):
        return [n for n in (1, 2) if any(f"page {n}: " + "word " * 1000 in str(c) for c in view)]

    assert [pages(view) for view in model.shown[:3]] == [[], [1], [2]]
    assert 1 in pages(model.shown[3])
    # they move the model's view and are no calls of the conversation
    assert [m.content.function for m in messages if isinstance(m, ActionRequest)] == ["look"] * 2
    assert "nobody" in str(model.shown[4][-1])
    assert "x4" in str(model.shown[5][-1])


async def test_a_handler_taken_to_another_branch_does_what_it_did():
    async def look(request, _):
        return f"saw {request.n}"

    asked = {"function": "look", "arguments": {"n": 1}}
    first = Branch(chat_model=Model(), tools=[Handler(Look, look)])
    clone = first.clone()
    other = Branch(chat_model=Model(), tools=list(clone.tools.values()))
    copied = clone.tools["look"].model_copy()
    another = Branch(chat_model=Model(), tools=[copied])
    assert another.tools["look"] is copied
    for branch in (first, clone, other, another):
        [answer] = await branch.act(asked)
        assert answer.output == "saw 1"


@pytest.mark.parametrize(
    ("bound", "reason"),
    [({"time_budget": 0.02}, "time"), ({"cost_budget": 1.0}, "cost"), ({"max_turns": 1}, "turns")],
)
async def test_a_run_ends_at_the_bound_the_program_set(bound, reason):
    async def look(request, _):
        await asyncio.sleep(0.05)
        return request.n

    model = Model(Reply(calls("look(n=1)"), cost=1.5), "done")
    branch = Branch(chat_model=model, tools=[Handler(Look, look)])
    with pytest.raises(ExecutionError, match="the model gave no answer in 1 turns: ") as raised:
        await everything(branch.run("Go", tools=True, **bound))
    assert raised.value.details["reason"] == reason
    assert len(model.shown) == 1
