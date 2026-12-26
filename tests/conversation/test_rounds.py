"""`operate` and the two forms of ReAct: what they ask and return, the tools a model may call in them, the one run
they are, and what a program may do between two rounds (ADR-0159)."""

import asyncio
import json
from contextlib import aclosing

import pytest
from pydantic import BaseModel

from lionagi._errors import ExecutionError
from lionagi.conversation import Branch
from lionagi.conversation._operation import streamed
from lionagi.conversation.model import iModel
from lionagi.hooks.bus import HookBus, HookPoint
from lionagi.ln import AlcallParams
from lionagi.models import FieldModel
from lionagi.operations.fields import Instruct
from lionagi.operations.ReAct.utils import Analysis, ReActAnalysis
from lionagi.runtime.record import Kind
from lionagi.runtime.runstore import StoreError

from ._programs import Gate, Kept, New, Old, echo, settle
from .test_operations import JSON, PROSE, TOM, Cat, Observer, kept
from .test_tools import add, broken, later, results


def calls(name, **arguments):
    return {"function": name, "arguments": arguments}


def says(text, *asked, more=False):
    """One round as the model writes it."""
    given = {"action_requests": list(asked)} if asked else {}
    return json.dumps({"analysis": text, "extension_needed": more, **given})


ANSWER = {"answer": "done"}
DONE = json.dumps(ANSWER)


def dumped(got):
    if isinstance(got, list):
        return [dumped(one) for one in got]
    return got.model_dump() if isinstance(got, BaseModel) else got


async def on_both(ask, *answers, tools=(), **given):
    """What `ask` returns or raises, what the model was sent and what the Branch keeps: the same on both."""
    seen = []
    for kind in (Old, New):
        made = kind(*answers, **given)
        made.branch.register_tools(list(tools))
        try:
            got = dumped(await ask(made.branch))
        except Exception as e:
            got = f"{type(e).__name__}: {e}"
        seen.append((got, made.sent, kept(made.branch)))
    assert seen[0] == seen[1]
    return seen[1]


# --- what is asked and returned ------------------------------------------------------------------

REASON = {"title": "why", "content": "because"}


@pytest.mark.parametrize(
    "asked, answers, holds",
    [
        ({}, ["an answer"], "an answer"),
        ({"response_format": Cat, "guidance": "Be brief.", "context": [1]}, [JSON], TOM),
        ({"response_format": Cat}, [PROSE, JSON], TOM),
        ({"response_format": Cat, "reason": True}, [json.dumps({**TOM, "reason": REASON})], TOM),
        (
            {"field_models": [FieldModel(name="mood", annotation=str)]},
            ['{"mood": "calm"}'],
            {"mood": "calm"},
        ),
        ({"response_format": Cat, "skip_validation": True}, [PROSE], PROSE),
        ({"response_format": Cat, "handle_validation": "return_value"}, [PROSE] * 5, PROSE),
        ({"response_format": Cat, "handle_validation": "return_none"}, [PROSE] * 5, None),
    ],
)
async def test_operate_asks_and_returns_what_1x_does(asked, answers, holds):
    async def ask(branch):
        return await branch.operate(instruction="one", **asked)

    got, sent, messages = await on_both(ask, *answers, system="You count.")
    if isinstance(holds, dict):
        assert holds.items() <= got.items()
    else:
        assert got == holds
    assert sent and len(messages) == 3


async def test_an_operation_may_be_asked_in_one_object():
    async def ask(branch):
        await branch.operate(instruct={"instruction": "one", "guidance": "Be brief."})
        asked = {"instruct": {"instruction": "two"}, "include_token_usage_to_model": False}
        return await branch.ReAct(**asked)

    got, sent, _ = await on_both(ask, "an answer", says("look"), DONE)
    assert got == "done" and "Be brief." in str(sent[0]) and len(sent) == 3
    b = New("an answer").branch
    await b.operate(instruct={"instruction": "one"})
    assert (await b.actor.store.history(b.messages[-1].metadata["run"]))[0].content.endswith("one")


@pytest.mark.parametrize("instruct", [{"instruction": "one"}, Instruct(instruction="one")])
async def test_the_run_says_what_was_asked_in_one_object(instruct):
    store = Kept()
    await New("an answer", store=store).branch.operate(instruct=instruct)
    assert (await store.history(store.opened[0]))[0].content == "one"


async def test_react_may_be_given_no_instruction():
    async def ask(branch):
        return await branch.ReAct(guidance="Be brief.", include_token_usage_to_model=False)

    got, sent, _ = await on_both(ask, says("a"), DONE)
    assert got == "done" and len(sent) == 2


async def test_the_options_of_a_request_reach_every_round(monkeypatch):
    asked, answers = [], [says("a", more=True), says("b"), DONE, "an answer"]

    def backend(self, options=None, **_):
        asked.append(dict(options or {}))
        return lambda view: answers.pop(0)

    monkeypatch.setattr(iModel, "backend", backend)
    b = Branch(chat_model="openai/m")
    assert await b.ReAct(instruction="one", seed=3) == "done"
    assert await b.operate(instruction="one", seed=4) == "an answer"
    assert [options["seed"] for options in asked] == [3, 3, 3, 4]


@pytest.mark.parametrize("goes_on", [False, True])
async def test_a_round_with_nothing_in_it_ends_the_loop_unless_it_is_to_go_on(monkeypatch, goes_on):
    first = ReActAnalysis(analysis="a", extension_needed=True)
    said = [first, {"analysis": None}, Analysis(answer="done")]

    async def operate(*_, **__):
        return said.pop(0)

    monkeypatch.setattr("lionagi.operations.operate.operate.operate", operate)
    options = {"max_extensions": 1, "continue_after_failed_response": goes_on}
    loop = New().branch.ReAct(instruction="one", **options)
    if goes_on:
        assert await loop == "done"
    else:
        with pytest.raises(ValueError, match="continue_after_failed_response=True"):
            await loop


async def test_a_context_whose_round_was_removed_is_shown_again():
    async def ask(branch):
        async def clear(b, number):
            b.msgs.clear_messages()

        given = {"context": {"menu": "soup"}, "include_token_usage_to_model": False}
        return await branch.ReAct(instruction="one", between_rounds=clear, **given)

    _, sent, _ = await on_both(ask, says("a", more=True), says("b"), DONE)
    assert [str(request).count("soup") for request in sent] == [1, 1, 1]


@pytest.mark.parametrize("strategy", ["concurrent", "sequential"])
async def test_the_tools_the_model_asks_for_are_called_as_in_1x(strategy):
    asked = [calls("add", a=1), calls("later", text="x"), calls("broken", text="way")]
    answer = json.dumps({**TOM, "action_required": True, "action_requests": asked})

    async def ask(branch):
        return await branch.operate(
            instruction="one", response_format=Cat, actions=True, action_strategy=strategy
        )

    got, (sent,), messages = await on_both(ask, answer, tools=[add, later, broken])
    assert [r["output"] for r in got["action_responses"]] == [3, {"said": "x"}, None]
    assert "Says it after the others" in str(sent)
    assert (
        sorted(kind for kind, _ in messages[2:]) == ["ActionRequest"] * 3 + ["ActionResponse"] * 3
    )


async def test_the_calls_may_be_left_to_the_program():
    answer = json.dumps({"action_required": True, "action_requests": [calls("add", a=1)]})

    async def ask(branch):
        return await branch.operate(instruction="one", actions=True, invoke_actions=False)

    got, _, messages = await on_both(ask, answer, tools=[add])
    assert got == answer and len(messages) == 2


@pytest.mark.parametrize(
    "how, answers, holds",
    [
        ({}, [says("look"), DONE], "done"),
        ({"context": {"menu": "soup"}}, [says("a", more=True), says("b"), DONE], "done"),
        ({"tools": True}, [says("a", calls("add", a=1), more=True), says("b"), DONE], "done"),
        ({"tools": ["add"]}, [says("a", calls("add", a=1)), DONE], "done"),
        ({"max_extensions": 1}, [says("a", more=True), says("b", more=True), DONE], "done"),
        ({"extension_allowed": False}, [says("a", more=True), DONE], "done"),
        ({"response_format": Cat}, [says("a"), JSON], TOM),
        ({"interpret": True}, ["a clearer one", says("a"), DONE], "done"),
        ({"reasoning_effort": "high"}, [says("a"), DONE], "done"),
    ],
)
async def test_react_asks_and_returns_what_1x_does(how, answers, holds):
    async def ask(branch):
        given = {"include_token_usage_to_model": False, **how}
        return await branch.ReAct(instruction="one", **given)

    got, sent, _ = await on_both(ask, *answers, tools=[add], system="You count.")
    assert got == holds and len(sent) == len(answers)
    if "context" in how:
        assert [str(request).count("soup") for request in sent] == [1, 1, 1]


@pytest.mark.parametrize("stream", [False, True], ids=["returned", "streamed"])
async def test_react_gives_every_round_and_asks_the_program_between_them(stream):
    async def ask(branch):
        rounds = []

        async def between(b, number):
            rounds.append((b is branch, number))
            return "and the other half" if number == 1 else None

        given = {"between_rounds": between, "include_token_usage_to_model": False}
        if stream:
            got = [said async for said in branch.ReActStream(instruction="one", **given)]
        else:
            got = await branch.ReAct(instruction="one", return_analysis=True, **given)
        return [dumped(got), rounds]

    answers = [says("a", more=True), says("b", more=True), says("c"), DONE]
    (said, rounds), sent, _ = await on_both(ask, *answers)
    assert [r["analysis"] for r in said[:-1]] == ["a", "b", "c"] and said[-1] == ANSWER
    assert rounds == [(True, 1), (True, 2)]
    assert "and the other half" in str(sent[1])


async def test_a_round_that_takes_too_long_in_a_tool_is_a_timeout():
    async def stall() -> None:
        """Waits."""
        await asyncio.Event().wait()

    async def ask(branch):
        limit = AlcallParams(retry_timeout=0.05)
        return await branch.operate(instruction="one", actions=True, call_params=limit)

    answer = json.dumps({"action_required": True, "action_requests": [calls("stall")]})
    got, _, _ = await on_both(ask, answer, tools=[stall])
    assert got == "TimeoutError: Function call timed out after 0.05s"


# --- the tools of a turn -------------------------------------------------------------------------


@pytest.mark.parametrize("when", ["before", "as the model is asked"])
async def test_a_tool_the_turn_was_not_offered_is_not_run_and_nobody_is_asked(when):
    ran, heard = [], []

    def secret() -> str:
        """Tells."""
        ran.append(1)
        return "told"

    def model(view):
        if when != "before":
            b.register_tools(secret)
        return json.dumps({"action_required": True, "action_requests": [calls("secret")]})

    class Gated(Observer):
        async def authorize(self, action):
            heard.append(action)
            return True

    store, bus = Kept(), HookBus()
    b = Branch(chat_model=model, tools=[add], store=store)
    if when == "before":
        b.register_tools(secret)
    b._observer = Gated()
    b.attach_hook_bus(bus)
    for point in (HookPoint.TOOL_PRE, HookPoint.TOOL_POST, HookPoint.TOOL_ERROR):
        bus.on(point, lambda **said: heard.append(said))
    got = await b.operate(
        instruction="one", actions=True, tools=["add"] if when == "before" else None
    )
    (answer,) = got.action_responses
    why = "secret is not a tool this turn was offered; the tools are: add"
    assert answer.output["error"] == why and ran == []
    assert [h for h in heard if getattr(h, "function", None) or "tool_name" in str(h)] == []
    assert [kind for kind, _ in kept(b)][2:] == ["ActionRequest", "ActionResponse"]
    assert why in kept(b)[-1][1] and await results(store, store.opened[0]) == []
    # the program may call it
    (answer,) = await b.act(calls("secret"))
    assert answer.output == "told"


async def test_react_offers_each_round_what_it_was_given():
    made = New(says("a", calls("later", text="x"), calls("add", a=1)), DONE)
    b = made.branch
    b.register_tools([add, later])
    assert await b.ReAct(instruction="one", tools=["add"]) == "done"
    told = [text for kind, text in kept(b) if kind == "ActionResponse"]
    assert "later is not a tool this turn was offered" in str(told[0]) and "3" in str(told[1])
    assert "Says it after" not in str(made.sent)


# --- one run -------------------------------------------------------------------------------------


async def shape(store):
    """The first run, its steps, and the tools called on it."""
    first = store.opened[0]
    row = await store.result(first)
    steps = [(s["name"], s["outcome"]) for s in await store.steps(first)]
    return row, steps, [e.content.spec for e in await results(store, first)]


async def alone(store):
    """Whether the last run is one of its own."""
    steps = await store.steps(store.opened[0])
    return store.opened[-1] not in [s["run_id"] for s in steps]


async def test_the_rounds_and_their_tools_are_one_run():
    store = Kept()
    b = New(says("a", calls("add", a=1), more=True), says("b"), DONE, store=store).branch
    b.register_tools(add)
    assert await b.ReAct(instruction="one") == "done"
    row, steps, tools = await shape(store)
    assert (row["profile"], row["outcome"], row["output"]) == (
        "operation.ReAct",
        "success",
        '"done"',
    )
    assert steps == [("chat", "success")] * 3 and tools == ["add"]
    assert len(store.opened) == 4 and (await store.history(store.opened[0]))[0].content == "one"
    entries = await store.history(store.opened[0])
    assert [e.content.value for e in entries if e.kind is Kind.RESULT] == [3]


async def test_a_command_line_agent_is_asked_as_any_other_model(monkeypatch):
    monkeypatch.setattr(iModel, "backend", lambda self, *_, **__: lambda view: JSON)
    store = Kept()
    b = Branch(chat_model="claude_code/sonnet", store=store)
    got = await b.operate(instruction="one", response_format=Cat)
    assert dumped(got) == TOM and b.chat_model.is_cli
    assert (await shape(store))[1] == [("chat", "success")]


async def test_a_session_and_the_hook_bus_hear_what_they_hear_in_1x():
    heard = []
    for kind in (Old, New):
        b = kind(says("a", calls("add", a=1), more=True), says("b"), DONE, JSON).branch
        b.register_tools(add)
        b._observer, bus, told = Observer(), HookBus(), []
        for point in (HookPoint.USER_PROMPT_SUBMIT, HookPoint.TOOL_PRE, HookPoint.TOOL_POST):

            async def hear(_point=point, _told=told, **said):
                _told.append(_point.name)

            bus.on(point, hear)
        b.attach_hook_bus(bus)
        await b.ReAct(instruction="one", tools=True, include_token_usage_to_model=False)
        await b.operate(instruction="two", response_format=Cat)
        heard.append(([n for n in b._observer.names if n != "APICalling"], told))
    assert heard[0] == heard[1]
    assert heard[1][1].count("USER_PROMPT_SUBMIT") == 2


@pytest.mark.parametrize(
    "name, value, why",
    [
        ("operative", object(), "name the form as response_format"),
        ("exclude_fields", ["a"], "name the form as response_format"),
        ("stream_persist", True, "the Branch's store keeps the record"),
        ("persist_dir", "x", "the Branch's store keeps the record"),
        ("snapshot_dir", "x", "the Branch's store keeps the record"),
        ("verbose_analysis", True, "it is verbose="),
        ("include_token_usage_to_model", True, "include_token_usage_to_model is not in lionagi 2"),
    ],
)
async def test_an_argument_of_1x_that_is_gone_is_refused_by_name(name, value, why):
    made = New("an answer")
    for operation in (made.branch.operate, made.branch.ReAct):
        with pytest.raises(TypeError, match=name) as refused:
            await operation(instruction="one", **{name: value})
        assert why in str(refused.value)
    with pytest.raises(TypeError, match=name):
        await anext(made.branch.ReActStream(instruction="one", **{name: value}))
    assert made.sent == [] and len(made.branch.messages) == 0
    assert await made.branch.operate(instruction="one", **{name: None}) == "an answer"


async def test_react_shows_no_action_display():
    with pytest.raises(TypeError, match="ReAct takes no verbose_action: 1.x did not use it"):
        await New().branch.ReAct(instruction="one", verbose_action=True)
    b = New(says("a"), DONE).branch
    assert await b.ReAct(instruction="one", verbose_action=False) == "done"


async def test_a_last_answer_the_store_did_not_take_stops_the_loop():
    class Full(Kept):
        async def open(self, run, **how):
            if len(self.opened) == 2:
                raise StoreError("the disk is full", "invalid")
            await super().open(run, **how)

    b = New(says("a"), DONE, store=Full()).branch
    with pytest.raises(StoreError, match="the disk is full"):
        await b.ReAct(instruction="one")


# --- one round at a time -------------------------------------------------------------------------


async def test_the_rounds_are_given_as_they_come_and_the_answer_last():
    async def ask(branch):
        given = {"tools": True, "include_token_usage_to_model": False}
        return [dumped(r) async for r in branch.ReActStream(instruction="one", **given)]

    answers = [says("a", calls("add", a=1), more=True), says("b"), DONE]
    got, _, _ = await on_both(ask, *answers, tools=[add])
    assert [r["analysis"] for r in got[:2]] == ["a", "b"] and got[2] == ANSWER

    store = Kept()
    made = New(*answers, store=store)
    made.branch.register_tools(add)
    asked = []
    async for _ in made.branch.ReActStream(instruction="one"):
        await settle()
        asked.append(len(made.sent))  # the next round waits to be asked for
    assert asked == [1, 2, 3]
    row, steps, tools = await shape(store)
    assert (row["profile"], row["outcome"]) == ("operation.ReActStream", "success")
    assert json.loads(row["output"]) == ANSWER and len(steps) == 3 and tools == ["add"]


async def test_the_rounds_may_be_shown_as_they_come(capsys):
    b = New(says("look here"), DONE).branch
    got = [r async for r in b.ReActStream(instruction="one", verbose=True)]
    assert got[0].analysis == "look here" and got[1].answer == "done"
    assert "look here" in capsys.readouterr().out


async def test_closing_it_early_ends_the_loop_and_frees_the_branch():
    store = Kept()
    made = New(says("a", more=True), "after", store=store)
    async with aclosing(made.branch.ReActStream(instruction="one")) as rounds:
        async for _ in rounds:
            break
    row, steps, _ = await shape(store)
    assert row["outcome"] == "cancelled" and steps == [("chat", "success")]
    assert await made.branch.chat("two") == "after"
    assert await alone(store) and made.branch._lent == [] and store.closed[1] == store.opened[0]


async def test_closing_it_early_closes_what_gives_the_rounds():
    closed = []

    async def make():
        try:
            yield 1
            yield 2
        finally:
            closed.append(True)

    async with aclosing(streamed(New().branch, "count", "one", make)) as items:
        async for _ in items:
            break
    assert closed == [True]


async def test_what_the_program_raises_as_the_loop_is_closed_is_raised():
    def on_turn(turn):
        if turn.role == "assistant":
            raise RuntimeError("no room")

    rounds = New(says("a", more=True), on_turn=on_turn).branch.ReActStream(instruction="one")
    assert (await anext(rounds)).analysis == "a"
    with pytest.raises(RuntimeError, match="no room"):
        await rounds.aclose()


async def test_cancelling_who_reads_ends_the_loop():
    gate, store = Gate(), Kept()
    b = Branch(chat_model=gate, store=store)

    async def read():
        async for _ in b.ReActStream(instruction="one"):
            raise AssertionError("nothing was answered")

    task = asyncio.create_task(read())
    await settle()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await settle()
    assert await store.outcomes() == ["cancelled", "cancelled"]
    gate.free.set()
    assert await b.chat("two") == "re: two"


async def test_what_a_round_raises_is_raised_to_who_reads():
    store = Kept()
    b = New(says("a", more=True), RuntimeError("no route"), "after", store=store).branch
    got = []
    with pytest.raises(ExecutionError, match="no route"):
        async for r in b.ReActStream(instruction="one"):
            got.append(r.analysis)
    assert got == ["a"] and (await shape(store))[0]["outcome"] == "failed"
    assert await b.chat("two") == "after"


async def in_this_task(branch, text):
    return await branch.communicate(text)


async def in_a_new_task(branch, text):
    return await asyncio.create_task(branch.communicate(text))


async def in_an_older_task(branch, text):
    branch.metadata["asked"].put_nowait(text)
    return await branch.metadata["answered"].get()


@pytest.mark.parametrize("way", [in_this_task, in_a_new_task, in_an_older_task])
@pytest.mark.parametrize("timed", [False, True])
async def test_the_program_may_call_the_branch_between_two_rounds(way, timed):
    async def ask(branch):
        async def worker():
            while True:
                answer = await branch.communicate(await branch.metadata["asked"].get())
                branch.metadata["answered"].put_nowait(answer)

        queues = {"asked": asyncio.Queue(), "answered": asyncio.Queue()}
        branch.metadata.update(queues)
        task = asyncio.create_task(worker())
        rounds = branch.ReActStream(instruction="one", include_token_usage_to_model=False)
        got = []
        while True:
            # which on CPython 3.11 asks for the item in a task of its own
            item = anext(rounds, None)
            item = await (asyncio.wait_for(item, 5) if timed else item)
            if item is None:
                break
            got.append(dumped(item))
            if len(got) == 1:
                got.append(await asyncio.wait_for(way(branch, "and you?"), 5))
        task.cancel()
        return got

    answers = [says("a", more=True), "I am well", says("b"), DONE]
    got, sent, _ = await on_both(ask, *answers)
    assert got[1] == "I am well" and got[3] == ANSWER and "I am well" in str(sent[2])

    store = Kept()
    b = New(*answers, "after", store=store).branch
    await ask(b)
    assert len((await shape(store))[1]) == 4  # it is a step of the loop
    assert await b.chat("two") == "after"
    assert await alone(store) and b._lent == []


@pytest.mark.parametrize("waits", [True, False])
async def test_calls_the_program_makes_in_two_tasks_during_one_item_take_turns(waits):
    store, seen, asked = Kept(), {}, ("and you?", "and they?")
    answers, rounds = ["first", "second"], [says("a", more=True), says("b"), DONE, "after"]

    async def model(view):
        for _ in range(5):  # time enough for the other task
            await asyncio.sleep(0)
        question = next((q for q in asked if q in str(view[-1])), None)
        seen[question] = str(view)
        return (answers if question else rounds).pop(0)

    b, tasks = Branch(chat_model=model, store=store), []
    async for r in b.ReActStream(instruction="one"):
        if said(r) == "a":
            tasks = [asyncio.create_task(b.communicate(q)) for q in asked]
            await (asyncio.gather(*tasks) if waits else asyncio.sleep(0))
    assert await asyncio.wait_for(asyncio.gather(*tasks), 5) == ["first", "second"]
    # the second was asked once the first was recorded
    assert "and you?" in seen["and they?"] and "first" in seen["and they?"]
    assert "and they?" not in seen["and you?"]
    assert await b.chat("two") == "after" and await alone(store) and b._lent == []


def said(item):
    return getattr(item, "analysis", None) or item.answer


async def test_a_loop_between_two_rounds_of_another_is_part_of_it():
    store = Kept()
    answers = [says("a", more=True), says("in"), '{"answer": "inner"}', says("b"), DONE]
    b = New(*answers, store=store).branch
    got = []
    async for r in b.ReActStream(instruction="one"):
        got.append(said(r))
        if len(got) == 1:
            got.extend([said(i) async for i in b.ReActStream(instruction="in")])
            got.append(await b.act(calls("nobody")) and "acted")
    assert got == ["a", "in", "inner", "acted", "b", "done"]
    row, steps, _ = await shape(store)
    assert row["outcome"] == "success" and len(steps) == 5 and len(store.opened) == 6


async def test_a_call_that_waits_for_the_loop_goes_on_waiting():
    store, gate, answers = Kept(), asyncio.Event(), [says("a", more=True), says("b"), DONE, "last"]

    async def model(view):
        await gate.wait()
        return answers.pop(0)

    b = Branch(chat_model=model, store=store)
    rounds = b.ReActStream(instruction="one")
    first = asyncio.create_task(anext(rounds))
    await settle()
    waits = asyncio.create_task(b.chat("two"))
    await settle()
    gate.set()
    assert said(await first) == "a"
    await settle()
    assert not waits.done()
    assert [said(r) async for r in rounds] == ["b", "done"]
    assert await waits == "last" and await alone(store)
