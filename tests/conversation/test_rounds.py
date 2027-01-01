"""`operate` and the two forms of ReAct: what they ask and return, the tools a model may call in them, the one run
they are, and what a program may do between two rounds (ADR-0159)."""

import asyncio
import json
from contextlib import aclosing

import pytest
from pydantic import BaseModel, create_model, model_validator

from lionagi._errors import ExecutionError
from lionagi.conversation import Branch
from lionagi.conversation._operation import streamed
from lionagi.conversation.model import iModel
from lionagi.ln import AlcallParams
from lionagi.operations.fields import Instruct
from lionagi.operations.react import ReActAnalysis
from lionagi.runtime.runstore import StoreError
from lionagi.runtime.spec import spec_name

from ._programs import Gate, Kept, New, as_in_1x, command, dumped, held, kept, out, settle
from .test_operations import JSON, PROSE, TOM, Cat
from .test_tools import add, broken, later, results


def calls(name, **arguments):
    return {"function": name, "arguments": arguments}


def says(text, *asked, more=False):
    """One round as the model writes it."""
    answer = {"analysis": text, "extension_needed": more}
    if not asked:
        return json.dumps(answer)
    return "\n".join([*commands(asked), out(spec_name(ReActAnalysis), **answer)])


def commands(asked):
    return [command(f"c{n}", a["function"], **a["arguments"]) for n, a in enumerate(asked)]


ANSWER = {"answer": "done"}
DONE = json.dumps(ANSWER)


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
            {"field_models": [create_model("Mood", mood=str)]},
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

    form = (
        bool(asked.keys() & {"response_format", "field_models"}) and "skip_validation" not in asked
    )
    got, sent, messages = await as_in_1x(ask, *answers, system="You count.", form=form)
    if isinstance(holds, dict):
        assert holds.items() <= got.items()
    else:
        assert got == holds
    assert len(messages) == 2 + len(sent) == 2 + len(answers)


async def test_an_operation_may_be_asked_in_one_object():
    async def ask(branch):
        await branch.operate(instruct={"instruction": "one", "guidance": "Be brief."})
        asked = {"instruct": {"instruction": "two"}, "include_token_usage_to_model": False}
        return await branch.ReAct(**asked)

    got, sent, _ = await as_in_1x(ask, "an answer", says("look"), DONE, form=True)
    assert got == "done" and "Be brief." in str(sent[0]) and len(sent) == 3
    b = New("an answer").branch
    await b.operate(instruct={"instruction": "one"})
    assert (await b.actor.store.history(b.messages[-1].metadata["run"]))[0].content.endswith("one")


@pytest.mark.parametrize("instruct", [{"instruction": "one"}, Instruct(instruction="one")])
async def test_the_run_says_what_was_asked_in_one_object(instruct):
    store = Kept()
    await New("an answer", store=store).branch.operate(instruct=instruct)
    assert (await store.history(store.opened[0]))[0].content == "one"


@pytest.mark.parametrize("name", ["instruction", "guidance", "context"])
async def test_what_is_given_beside_an_instruct_wins(name):
    own = {"instruction": "own task", "guidance": "own guide", "context": "own facts"}
    made = New("an answer")
    await made.branch.operate(instruct=own, **{name: "said beside"})
    shown = str(made.sent[0])
    assert "said beside" in shown and own.pop(name) not in shown
    assert all(text in shown for text in own.values())


async def test_react_may_be_given_no_instruction():
    async def ask(branch):
        return await branch.ReAct(guidance="Be brief.", include_token_usage_to_model=False)

    got, sent, _ = await as_in_1x(ask, says("a"), DONE, form=True)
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
async def test_an_answer_with_nothing_in_it_is_given_as_the_text_unless_it_is_to_go_on(goes_on):
    b, how = New(says("a"), '{"name": null}').branch, {"continue_after_failed_response": goes_on}
    got = await b.ReAct(instruction="one", response_format={"name": str}, **how)
    assert got == ({"name": None} if goes_on else '{"name":null}')


async def test_an_answer_that_fails_in_the_program_is_the_text_of_the_last_turn():
    class Never(BaseModel):
        name: str

        @model_validator(mode="after")
        def _raises(self):
            raise RuntimeError("not now")

    b = New(says("a"), JSON).branch
    assert await b.ReAct(instruction="one", response_format=Never) == JSON


async def test_there_are_no_more_than_a_hundred_rounds_after_the_first(caplog):
    made = New(*[says("a", more=True)] * 101, DONE)
    assert await made.branch.ReAct(instruction="one", max_extensions=150) == "done"
    assert made.answers == [] and "defaulting to 100" in caplog.text


async def test_an_effort_is_said_in_every_round_after_the_first(monkeypatch):
    asked, made = [], New(says("a", more=True), says("b"), DONE)

    def backend(self, options=None, **_):
        asked.append(dict(options or {}))
        return made

    monkeypatch.setattr(iModel, "backend", backend)
    b = Branch(chat_model="openai/m")
    assert await b.ReAct(instruction="one", reasoning_effort="low", guidance="Be kind.") == "done"
    told = "Quick concise reasoning."
    asked_last = [[m for m in sent if m["role"] == "user"][-1] for sent in made.sent]
    assert [told in str(message) for message in asked_last] == [False, True, False]
    assert asked == [{}, {"reasoning_effort": "low"}, {}]


async def test_what_is_said_of_the_answer_is_for_the_answer_alone():
    given = {"clear_messages": True, "guidance": "Be brief.", "nobody": 1}
    made = New(says("a"), DONE, system="You count.")
    assert await made.branch.ReAct(instruction="one", response_kwargs=given) == "done"
    assert ["Be brief." in str(sent) for sent in made.sent] == [False, True]
    assert held(made.branch) == ["System", "Instruction", "AssistantResponse"]
    assert given == {"clear_messages": True, "guidance": "Be brief.", "nobody": 1}


def test_a_round_may_leave_its_analysis_out():
    """Its calls would be lost with it if it had to have one."""
    assert ReActAnalysis.model_validate({"extension_needed": True}).analysis == ""


async def test_a_reason_alone_is_a_form():
    made = New(json.dumps({"reason": REASON}))
    got = await made.branch.operate(instruction="one", reason=True)
    assert list(type(got).model_fields) == ["reason"] and got.reason.title == "why"


async def test_a_context_whose_round_was_removed_is_shown_again():
    async def ask(branch):
        async def clear(b, number):
            b.msgs.clear()

        given = {"context": {"menu": "soup"}, "include_token_usage_to_model": False}
        return await branch.ReAct(instruction="one", between_rounds=clear, **given)

    _, sent, _ = await as_in_1x(ask, says("a", more=True), says("b"), DONE, form=True)
    assert [str(request).count("soup") for request in sent] == [1, 1, 1]


@pytest.mark.parametrize("strategy", ["concurrent", "sequential"])
async def test_the_tools_the_model_asks_for_are_called_as_in_1x(strategy):
    asked = [calls("add", a=1), calls("later", text="x"), calls("broken", text="way")]
    answer = "\n".join([*commands(asked), out("cat", **TOM)])

    async def ask(branch):
        got = await branch.operate(
            instruction="one", response_format=Cat, actions=True, action_strategy=strategy
        )
        assert got.action_responses[-1].output["error"] == "no way"
        got.action_responses[-1].output = None  # 1.x did not say that the call had failed
        return got

    got, (sent,), messages = await as_in_1x(ask, answer, tools=[add, later, broken], form=True)
    assert [r["output"] for r in got["action_responses"]] == [3, {"said": "x"}, None]
    assert "Says it after the others" in str(sent)
    assert (
        sorted(kind for kind, _ in messages[2:]) == ["ActionRequest"] * 3 + ["ActionResponse"] * 3
    )


async def test_the_calls_may_be_left_to_the_program():
    made = New(command("c", "add", a=1), tools=[add])
    got = await made.branch.operate(instruction="one", actions=True, invoke_actions=False)
    assert dumped(got) == {
        "action_required": True,
        "action_requests": [calls("add", a=1)],
        "action_responses": [],
    }
    assert held(made.branch) == ["Instruction", "AssistantResponse"]
    assert (await made.branch.act(got.action_requests))[0].output == 3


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
        ({"reasoning_effort": "high"}, [says("a"), DONE], "done"),
    ],
)
async def test_react_asks_and_returns_what_1x_does(how, answers, holds):
    async def ask(branch):
        given = {"include_token_usage_to_model": False, **how}
        return await branch.ReAct(instruction="one", **given)

    got, sent, _ = await as_in_1x(ask, *answers, tools=[add], system="You count.", form=True)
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
    (said, rounds), sent, _ = await as_in_1x(ask, *answers, form=True)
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

    got, _, _ = await as_in_1x(ask, command("c", "stall"), tools=[stall], form=True)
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
        return command("c", "secret")

    store = Kept()
    b = Branch(chat_model=model, tools=[add], store=store)
    if when == "before":
        b.register_tools(secret)
    b.before(lambda run, call, request: heard.append(call.name))
    got = await b.operate(
        instruction="one", actions=True, tools=["add"] if when == "before" else None
    )
    (answer,) = got.action_responses
    why = "unknown command 'secret'"
    assert answer.output["error"] == why and ran == []
    assert heard == []
    requested, settled = b.actor.bus.events("command.")
    assert requested.payload["name"] == "secret"
    assert (settled.payload["reason"], settled.payload["execution"]) == ("unknown", "not executed")
    assert [kind for kind, _ in kept(b)][2:] == ["ActionRequest", "ActionResponse"]
    assert why in kept(b)[-1][1] and await results(store, store.opened[0]) == []
    # the program may call it
    (answer,) = await b.act(calls("secret"))
    assert answer.output == "told" and heard == ["secret"]


async def test_react_offers_each_round_what_it_was_given():
    made = New(says("a", calls("later", text="x"), calls("add", a=1)), DONE)
    b = made.branch
    b.register_tools([add, later])
    assert await b.ReAct(instruction="one", tools=["add"]) == "done"
    told = [text for kind, text in kept(b) if kind == "ActionResponse"]
    assert "unknown command 'later'" in "".join(told) and "Output: 3" in "".join(told)
    assert "Says it after" not in str(made.sent)


# --- one run -------------------------------------------------------------------------------------


async def shape(store):
    """The first run, its steps, and the tools called on it or on a step."""
    first = store.opened[0]
    row = await store.result(first)
    steps = await store.steps(first)
    tools = [e for run in (first, *(s["run_id"] for s in steps)) for e in await results(store, run)]
    return row, [(s["name"], s["outcome"]) for s in steps], [e.content.spec for e in tools]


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
    assert steps == [("run", "success")] * 3 and tools == ["add"]
    # a call is a run of its own, as it is in `run`
    assert len(store.opened) == 5 and (await store.history(store.opened[0]))[0].content == "one"
    (result,) = await results(store, store.opened[1])  # the round it was called in
    assert result.content.value == 3


async def test_a_command_line_agent_is_asked_as_any_other_model(monkeypatch):
    monkeypatch.setattr(iModel, "backend", lambda self, *_, **__: lambda view: JSON)
    store = Kept()
    b = Branch(chat_model="claude_code/sonnet", store=store)
    got = await b.operate(instruction="one", response_format=Cat)
    assert dumped(got) == TOM and b.chat_model.is_cli
    assert (await shape(store))[1] == [("run", "success")]


@pytest.mark.parametrize(
    "name, value, why",
    [
        ("operative", object(), "name the form as response_format"),
        ("exclude_fields", ["a"], "name the form as response_format"),
        ("stream_persist", True, "the Branch's store keeps the record"),
        ("persist_dir", "x", "the Branch's store keeps the record"),
        ("snapshot_dir", "x", "the Branch's store keeps the record"),
        ("verbose_analysis", True, "it is verbose="),
        ("include_token_usage_to_model", True, "the provider's cache never applies"),
        ("request_model", Cat, "name the form as response_format"),
        ("operative_model", Cat, "name the form as response_format"),
        ("imodel", "openai/m", "it is chat_model="),
        ("middle", len, "call a function of your own"),
        ("interpret", True, "ask for a clearer prompt with `chat`"),
        ("interpret_model", "openai/m", "ask for a clearer prompt with `chat`"),
    ],
)
async def test_an_argument_of_1x_that_is_gone_is_refused_by_name(name, value, why):
    made = New("an answer")
    for operation in (made.branch.communicate, made.branch.operate, made.branch.ReAct):
        with pytest.raises(TypeError, match=name) as refused:
            await operation(instruction="one", **{name: value})
        assert why in str(refused.value)
    with pytest.raises(TypeError, match=name):
        await anext(made.branch.ReActStream(instruction="one", **{name: value}))
    assert made.sent == [] and len(made.branch.messages) == 0
    assert await made.branch.operate(instruction="one", **{name: None}) == "an answer"


async def test_react_shows_no_action_display():
    with pytest.raises(
        TypeError, match="ReAct.. no longer accepts 'verbose_action': 1.x did not use it"
    ):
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
    answers = [says("a", calls("add", a=1), more=True), says("b"), DONE]
    given = {"tools": True, "include_token_usage_to_model": False}
    stream = New(*answers, tools=[add]).branch.ReActStream(instruction="one", **given)
    *rounds, last = [dumped(r) async for r in stream]
    assert [r["analysis"] for r in rounds] == ["a", "b"] and last == ANSWER
    results = [[a["output"] for a in r["action_responses"]] for r in rounds]
    assert results == [[3], []] and [r["action_required"] for r in rounds] == [True, False]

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
    store = Kept()
    b = New(says("look here"), DONE, store=store).branch
    got = [r async for r in b.ReActStream(instruction="one", verbose=True)]
    assert got[0].analysis == "look here" and got[1].answer == "done"
    assert "look here" in capsys.readouterr().out
    row, _, _ = await shape(store)
    assert json.loads(row["output"]) == ANSWER  # the answer, and not the text printed of it


async def test_closing_it_early_ends_the_loop_and_frees_the_branch():
    store = Kept()
    made = New(says("a", more=True), "after", store=store)
    async with aclosing(made.branch.ReActStream(instruction="one")) as rounds:
        async for _ in rounds:
            break
    row, steps, _ = await shape(store)
    assert row["outcome"] == "cancelled" and steps == [("run", "success")]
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


async def test_what_the_program_raises_as_it_is_told_a_turn_is_raised_to_who_reads():
    def on_turn(turn):
        if turn.role == "assistant":
            raise RuntimeError("no room")

    rounds = New(says("a", more=True), on_turn=on_turn).branch.ReActStream(instruction="one")
    with pytest.raises(RuntimeError, match="no room"):
        await anext(rounds)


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
    got, sent, _ = await as_in_1x(ask, *answers, form=True)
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
