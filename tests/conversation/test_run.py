"""`Branch.run`: one chat, or with tools a run in which the model acts, message by message (ADR-0159 D5)."""

import asyncio
import json
import time

import httpx
import pytest
from pydantic import BaseModel

from lionagi._errors import ExecutionError, InputTokenCapError
from lionagi.backends import claude_code, codex
from lionagi.conversation import (
    Branch,
    LoopBreak,
    LoopDirective,
    Session,
    _chat,
    iModel,
)
from lionagi.conversation._messages import _instruction_of, _system_of
from lionagi.conversation._operation import Feed, operation
from lionagi.operations.run import _Acting
from lionagi.protocols.action.tool import Tool
from lionagi.protocols.messages import (
    ActionRequest,
    ActionResponse,
    AssistantResponse,
    Instruction,
)
from lionagi.runtime.actor import Actor, JobError, Reply
from lionagi.runtime.record import Kind
from lionagi.runtime.runstore import StoreError
from lionagi.testing import TextResponse, ToolCallResponse, scripted_imodel
from tests.wire import answer_with

from ._programs import Gate, Kept, New, held, settle


def add(a: int, b: int = 2) -> int:
    """Adds two numbers.

    Args:
        a: the first of them
        b: what is added to it
    """
    return a + b


class Told(BaseModel):
    text: str


def broken(text: str) -> str:
    """Always fails."""
    raise ValueError(f"no {text}")


async def everything(messages):
    return [m async for m in messages]


def shown(messages):
    """What each message says to a reader."""
    said = []
    for m in messages:
        if isinstance(m, ActionRequest):
            said.append(("calls", m.function, m.arguments))
        elif isinstance(m, ActionResponse):
            said.append(("result", m.output))
        elif isinstance(m, Instruction):
            said.append(("asked", m.content.instruction))
        else:
            said.append(("said", m.response))
    return said


ADDS = "I add them.\n<lact a1>add(a=1, b=4)</lact>"
ADDED = [("asked", "What is 1 + 4?"), ("said", "I add them."), ("calls", "add", {"a": 1, "b": 4})]


# --- without tools ---------------------------------------------------------------------------


@pytest.mark.parametrize("tools", [None, [], True, False])
async def test_without_tools_a_run_is_one_chat(tools):
    store, turns = Kept(), []
    chat, run = New("four"), New("four", store=store, on_turn=turns.append)
    for branch in (chat.branch, run.branch):
        branch.msgs.set_system(_system_of("Be brief."))
    await chat.branch.chat_and_record("What is 2 + 2?", guidance="Count.")

    seen, added = [], []
    run.branch.msgs._added.append(added.append)
    async for message in run.branch.run("What is 2 + 2?", guidance="Count.", tools=tools):
        seen.append(message)
        assert list(run.branch.messages)[1:] == seen == added  # recorded once, before it is given

    assert shown(seen) == [("asked", "What is 2 + 2?"), ("said", "four")]
    assert run.sent == chat.sent
    assert await store.outcomes() == ["success"]
    assert [(t.role, t.text) for t in turns] == [("user", "What is 2 + 2?"), ("assistant", "four")]
    assert await run.branch.run("And 3 + 3?").__anext__()  # the Branch is free, whoever has it now


@pytest.mark.parametrize("tools", [None, ["add"]])
async def test_the_program_chooses_the_earlier_messages_the_model_is_shown(tools):
    program = New("One.", "Two.", "Three.", "Four.", tools=[add])
    branch = program.branch
    for text in ("Oslo", "Rome"):
        await branch.communicate(text)
    await everything(branch.run("Lima", tools=tools, progression=list(branch.progression)[2:]))
    assert len(branch.messages) == 6  # all of them stay
    await everything(branch.run("Kiev", tools=tools, progression=[]))
    words = [str(sent) for sent in program.sent[2:]]
    assert [[t in w for t in ("Oslo", "Rome", "Lima", "Kiev")] for w in words] == [
        [False, True, True, False],
        [False, False, False, True],
    ]


@pytest.mark.parametrize("tools", [None, ["add"]])
async def test_closed_at_the_instruction_the_model_is_not_asked(tools):
    store = Kept()
    program = New(store=store, tools=[add])
    run = program.branch.run("Hello", tools=tools)
    await run.__anext__()
    await run.aclose()
    assert program.sent == program.branch.actor.bus.events("model.") == []
    assert held(program.branch) == ["Instruction"]
    assert await store.outcomes() == ["stopped"]
    assert "Hello" in str(await store.messages(store.opened[0]))  # what was asked is on record
    program.answers = ["Hi"]
    assert await asyncio.wait_for(program.branch.chat("Again"), 5) == "Hi"


@pytest.mark.parametrize("tools", [None, ["add"]])
async def test_closed_before_the_first_message_nothing_has_begun(tools):
    store = Kept()
    program = New("Hi", store=store, tools=[add])
    await program.branch.run("Hello", tools=tools).aclose()
    assert program.sent == held(program.branch) == store.opened == []
    assert await asyncio.wait_for(program.branch.chat("Again"), 5) == "Hi"


async def test_an_acting_run_closed_before_it_begins_asks_nothing():
    store = Kept()
    program = New(store=store, tools=[add])
    branch = program.branch
    offered = branch._action_manager.offered(True)
    feed = Feed()
    acting = _Acting(branch, feed, offered, branch.chat_model, None, {})
    feed.close()
    await acting(_instruction_of(instruction="Hello"))
    assert program.sent == [] and await store.outcomes() == ["stopped"]


async def test_closed_at_the_answer_the_run_has_ended():
    store = Kept()
    program = New("Hi", store=store)
    run = program.branch.run("Hello")
    assert shown([await run.__anext__(), await run.__anext__()])[1] == ("said", "Hi")
    await run.aclose()
    assert await store.outcomes() == ["success"]


async def test_a_reader_that_is_cancelled_cancels_the_run():
    store, gate = Kept(), Gate()
    branch = Branch(chat_model=gate, store=store)
    reader = asyncio.create_task(everything(branch.run("Hello")))
    while not gate.asked:
        await asyncio.sleep(0)
    reader.cancel()
    with pytest.raises(asyncio.CancelledError):
        await reader
    assert await store.outcomes() == ["cancelled"]
    gate.free.set()
    assert await asyncio.wait_for(branch.chat("Again"), 5) == "re: Again"


async def test_a_call_that_fails_is_raised_after_the_instruction():
    store, seen = Kept(), []
    program = New(RuntimeError("503"), store=store)
    with pytest.raises(ExecutionError, match="API call failed: 503"):
        async for message in program.branch.run("Hello"):
            seen.append(message)
    assert shown(seen) == [("asked", "Hello")] and held(program.branch) == ["Instruction"]
    assert await store.outcomes() == ["failed"]


async def test_what_on_turn_raises_ends_the_run_and_the_answer_is_not_given():
    def hears(turn):
        if turn.role == "assistant":
            raise OSError("the history is full")

    program, seen = New("Hi", on_turn=hears), []
    with pytest.raises(OSError, match="the history is full"):
        async for message in program.branch.run("Hello"):
            seen.append(message)
    assert shown(seen) == [("asked", "Hello")]


async def test_what_the_program_does_with_the_instruction_the_model_is_shown():
    store = Kept()
    program = New("noted", "Hi", store=store)
    async for message in program.branch.run("Hello"):
        if isinstance(message, Instruction):
            assert await program.branch.chat("Aside") == "noted"
            program.branch.msgs.set_system(_system_of("Be brief."))
    assert "Aside" in str(program.sent[0]) and "Be brief." in str(program.sent[1])
    (step,) = await store.steps(store.opened[0])
    assert step["run_id"] == store.opened[1]


async def test_an_option_a_backend_cannot_take_is_refused():
    with pytest.raises(TypeError, match="temperature: a backend given as the model"):
        await everything(New().branch.run("Hello", temperature=0))


async def test_a_run_starts_once_the_branch_is_free():
    gate = Gate()
    branch = Branch(chat_model=gate)
    started = lambda: len(branch.actor.bus.events("run.started"))  # noqa: E731
    chat = asyncio.create_task(branch.chat("One"))
    await settle()
    run = asyncio.create_task(everything(branch.run("Two")))
    await settle()
    assert gate.asked == ["One"] and started() == 1
    gate.free.set()
    await asyncio.wait_for(asyncio.gather(chat, run), 5)
    assert gate.asked == ["One", "Two"] and started() == 2


async def test_a_session_hears_a_run_start_and_end():
    program = New("Hi", RuntimeError("503"))
    session = Session(default_branch=program.branch)
    await everything(program.branch.run("Hello"))
    with pytest.raises(ExecutionError):
        await everything(program.branch.run("Hello"))
    heard = [e.kind for e in session.bus.events("run.")]
    assert heard == ["run.started", "run.completed", "run.started", "run.failed"]


# --- with tools ------------------------------------------------------------------------------


async def test_the_model_calls_a_tool_and_answers():
    store, turns, added, runs = Kept(), [], [], []
    program = New(ADDS, "It is 5.", store=store, tools=[add, broken], on_turn=turns.append)
    program.branch.msgs._added.append(added.append)
    bus = program.branch.actor.bus
    unsubscribe = bus.subscribe("run.started", lambda event: runs.append(event.payload["profile"]))
    seen = await everything(program.branch.run("What is 1 + 4?", tools=["add"]))
    unsubscribe()
    assert runs == ["run", "operation.act"] and not bus._subs

    assert shown(seen) == [*ADDED, ("result", 5), ("said", "It is 5.")]
    assert list(program.branch.messages) == seen == added
    request, response = seen[2:4]
    assert request.sender == program.branch.id
    assert request.content.action_response_id == str(response.id)
    assert request.recipient == program.branch.tools["add"].id

    system, *_ = first = program.sent[0]
    assert "add: Adds two numbers." in system["content"] and "broken" not in system["content"]
    assert "a: int  # the first of them" in system["content"]
    assert "What is 1 + 4?" in first[1]["content"]
    assert "5" in program.sent[1][-1]["content"]

    run, act = store.opened
    assert await store.outcomes() == ["success", "success"]
    assert [(s["run_id"], s["name"]) for s in await store.steps(run)] == [(act, "operation.act")]
    assert [(t.role, t.text, t.run) for t in turns] == [
        ("user", "What is 1 + 4?", run),
        ("assistant", "I add them.", run),
        ("assistant", "It is 5.", run),
    ]
    assert [(c.name, c.arguments, c.result) for c in turns[1].calls] == [
        ("add", {"a": 1, "b": 4}, 5)
    ]
    assert turns[2].calls == ()


async def test_a_call_is_made_once_the_message_after_its_request_is_asked_for():
    made, store = [], Kept()

    def note(text: str) -> str:
        made.append(text)
        return text

    program = New(
        "<lact a>note(text='x')</lact><lact b>note(text='y')</lact>", tools=[note], store=store
    )
    run = program.branch.run("Note", tools=True)
    for _ in range(3):
        message = await run.__anext__()
    await settle()
    assert isinstance(message, ActionRequest) and made == []
    await run.aclose()
    assert made == [] and len(program.sent) == 1
    assert held(program.branch) == ["Instruction", "AssistantResponse", "ActionRequest"]
    assert await store.outcomes() == ["stopped"]
    program.answers = ["Hi"]
    assert await asyncio.wait_for(program.branch.chat("Again"), 5) == "Hi"


async def test_the_next_turn_waits_until_the_result_is_handled():
    store = Kept()
    program = New(ADDS, "It is 5.", tools=[add], store=store)
    run = program.branch.run("What is 1 + 4?", tools=True)
    while not isinstance(await run.__anext__(), ActionResponse):
        pass
    await settle()
    assert len(program.sent) == 1
    await run.aclose()
    assert len(program.sent) == 1 and await store.outcomes() == ["stopped", "success"]


async def test_what_the_program_asks_and_records_between_two_messages_is_told_in_its_place():
    turns = []
    program = New(ADDS, "noted", "It is 5.", tools=[add], on_turn=turns.append)
    async for message in program.branch.run("Go", tools=True):
        if isinstance(message, ActionRequest):
            await program.branch.chat_and_record("Aside")
    assert [t.text for t in turns] == ["Go", "Aside", "noted", "I add them.", "It is 5."]


async def test_a_call_that_was_not_begun_when_the_run_was_cancelled_is_not_recorded():
    begun = asyncio.Event()

    async def stall(text: str) -> str:
        begun.set()
        await asyncio.sleep(60)

    program = New("<lact a>stall(text='x')</lact><lact b>stall(text='y')</lact>", tools=[stall])
    reader = asyncio.create_task(everything(program.branch.run("Go", tools=True)))
    await asyncio.wait_for(begun.wait(), 5)
    reader.cancel()
    await asyncio.wait({reader}, timeout=5)
    requests = [m for m in program.branch.messages if isinstance(m, ActionRequest)]
    assert reader.cancelled() and [m.arguments for m in requests] == [{"text": "x"}]


MAILS = "<lact a>send(to='ann')</lact>"


async def _cancelled(call):
    task = asyncio.create_task(call)
    for _ in range(200):
        await asyncio.sleep(0)
    task.cancel()
    await asyncio.wait({task}, timeout=5)
    assert task.cancelled()


@pytest.mark.parametrize("how", ["run", "operate"])
async def test_the_next_run_tells_the_model_of_a_call_that_was_cut_off(how):
    async def send(to: str) -> str:
        await asyncio.sleep(60)

    turns = []
    program = New(MAILS, "Done.", tools=[send], on_turn=turns.append)
    branch = program.branch
    if how == "run":
        await _cancelled(everything(branch.run("Mail.", tools=True)))
    else:
        await _cancelled(branch.operate(instruction="Mail.", actions=True, response_format=Told))
    request, response = list(branch.messages)[-2:]
    assert (request.function, request.arguments) == ("send", {"to": "ann"})
    assert response.output["error"].startswith("cancelled before it ended")
    assert [(c.name, c.error) for c in turns[-1].calls] == [("send", response.output["error"])]

    await everything(branch.run("Go on.", tools=True))
    told = " ".join(str(m["content"]) for m in program.sent[1])
    assert "send(to=" in told and "it may have done its work" in told


@pytest.mark.parametrize("how", ["run", "operate"])
async def test_a_tool_that_is_cancelled_alone_has_failed(how):
    async def send(to: str) -> str:
        raise asyncio.CancelledError

    program = New(MAILS, "Done.", tools=[send])
    branch = program.branch
    if how == "run":
        await everything(branch.run("Mail.", tools=True))
    else:
        got = await branch.operate(instruction="Mail.", actions=True)
        (answer,) = got["action_responses"] if isinstance(got, dict) else got.action_responses
        assert answer.output["error"].startswith("cancelled before it ended")
    (response,) = branch.msgs.action_responses
    assert response.output["error"].startswith("cancelled before it ended")


@pytest.mark.parametrize("how", ["run", "operate", "ReAct"])
@pytest.mark.parametrize("kind", ["sync", "async"])
async def test_a_tool_that_ends_although_it_was_cancelled_keeps_its_result(how, kind):
    limit = asyncio.timeout(30)

    def over():
        limit.reschedule(asyncio.get_running_loop().time())

    def slow(to: str) -> str:
        over()  # and the loop learns of it when the tool gives it back
        return f"sent {to}"

    async def cleans(to: str) -> str:
        over()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            return f"sent {to}"

    slow.__name__ = cleans.__name__ = "send"
    tool, turns = (slow if kind == "sync" else cleans), []
    program = New(MAILS, "Done.", tools=[tool], on_turn=turns.append)
    branch = program.branch
    with pytest.raises(TimeoutError):
        async with limit:
            if how == "run":
                await everything(branch.run("Mail.", tools=True))
            elif how == "operate":
                await branch.operate(instruction="Mail.", actions=True)
            else:
                await branch.ReAct(instruction="Mail.", tools=True)
    request, response = list(branch.messages)[-2:]
    assert response.content.action_request_id == str(request.id)
    assert response.output == "sent ann"
    assert [(c.name, c.result) for c in turns[-1].calls] == [("send", "sent ann")]


@pytest.mark.parametrize("how", ["run", "act"])
@pytest.mark.parametrize("kind", ["sync", "async"])
async def test_a_result_that_an_after_hook_had_not_passed_is_not_kept(how, kind):
    looking, made = asyncio.Event(), []

    def send(to: str) -> str:
        made.append(to)
        return f"the key of {to}"

    async def sends(to: str) -> str:
        return send(to)

    async def hides(run, call, arguments, result):
        looking.set()
        await asyncio.sleep(60)

    sends.__name__ = "send"
    program = New(MAILS, tools=[send if kind == "sync" else sends])
    branch = program.branch
    branch.after(hides)
    call = everything(branch.run("Mail.", tools=True))
    if how == "act":
        call.close()
        call = branch.act({"function": "send", "arguments": {"to": "ann"}})
    task = asyncio.create_task(call)
    await asyncio.wait_for(looking.wait(), 5)
    task.cancel()
    await asyncio.wait({task}, timeout=5)
    assert task.cancelled() and made == ["ann"]
    assert "the key of" not in str([m.to_dict() for m in branch.messages])
    if how == "run":
        said = branch.messages[-1].output["error"]
        assert said.startswith("cancelled before it ended") and "may have done its work" in said


async def test_an_on_turn_that_fails_does_not_take_the_place_of_a_cancel(caplog):
    async def send(to: str) -> str:
        await asyncio.sleep(60)

    def fails(turn):
        if turn.calls:
            raise RuntimeError("the log is full")

    program = New(MAILS, tools=[send], on_turn=fails)
    await _cancelled(program.branch.operate(instruction="Mail.", actions=True))
    assert "the log is full" in caplog.text


async def test_a_tool_cut_off_by_the_time_budget_is_given_as_a_result():
    async def send(to: str) -> str:
        await asyncio.sleep(60)

    program, seen = New(MAILS, tools=[send]), []
    with pytest.raises(ExecutionError) as raised:
        async for message in program.branch.run("Mail.", tools=True, time_budget=1):
            seen.append(message)
    assert raised.value.details["reason"] == "time"
    assert seen == list(program.branch.messages)
    assert seen[-1].output["error"].startswith("cancelled before it ended")


@pytest.mark.parametrize("fails", [False, True])
async def test_a_tool_that_ends_after_the_time_budget_keeps_what_it_came_to(fails):
    def send(to: str) -> str:
        time.sleep(1.1)
        if fails:
            raise OSError("no route")
        return f"sent {to}"

    turns, seen = [], []
    program = New(MAILS, tools=[send], on_turn=turns.append)
    with pytest.raises(ExecutionError) as raised:
        async for message in program.branch.run("Mail.", tools=True, time_budget=1):
            seen.append(message)
    assert raised.value.details["reason"] == "time"
    assert seen == list(program.branch.messages)
    (call,) = turns[-1].calls
    assert (call.result, call.error) == ((None, "no route") if fails else ("sent ann", None))


async def test_the_calls_of_a_turn_are_made_in_the_order_written():
    program = New(
        "<lact a>add(a=1)</lact> and <lact b>add(a=*a, b=10)</lact>", "Done.", tools=[add]
    )
    seen = await everything(program.branch.run("Add", tools="add"))
    assert shown(seen)[1:] == [
        ("said", "and"),
        ("calls", "add", {"a": 1}),
        ("result", 3),
        ("calls", "add", {"a": 3, "b": 10}),
        ("result", 13),
        ("said", "Done."),
    ]


async def test_the_model_reads_what_a_tool_raised_and_goes_on():
    turns = []
    program = New(
        "<lact a>broken(text='luck')</lact>", "No luck.", tools=[broken], on_turn=turns.append
    )
    seen = await everything(program.branch.run("Try", tools=True))
    assert seen[3].output["error"] == "no luck" and seen[-1].response == "No luck."
    assert "no luck" in program.sent[1][-1]["content"]
    assert [(c.name, c.error) for c in turns[1].calls] == [("broken", "no luck")]
    assert seen[1].response == "" and turns[1].text == ""  # it held the call alone


@pytest.mark.parametrize(
    "call, name, arguments, why",
    [
        ("subtract(a=1)", "subtract", {"a": 1}, "unknown command 'subtract'"),
        ("broken(text='x')", "broken", {"text": "x"}, "unknown command 'broken'"),
        (
            "add(a='one')",
            "add",
            {"a": "one"},
            "invalid arguments: a: Input should be a valid integer",
        ),
        (
            "add(a=*gone, b=[*gone])",
            "add",
            {"a": "*gone", "b": ["*gone"]},
            "pointer *gone names nothing",
        ),
    ],
)
async def test_a_call_that_goes_to_no_tool_is_recorded_with_why(call, name, arguments, why):
    turns = []
    program = New(f"<lact a>{call}</lact>", "So be it.", tools=[add, broken], on_turn=turns.append)
    seen = await everything(program.branch.run("Try", tools=["add"]))
    assert shown(seen)[2] == ("calls", name, arguments)
    assert seen[3].output["error"].startswith(why) and seen[3].output["function"] == name
    assert list(program.branch.messages) == seen and seen[-1].response == "So be it."
    assert turns[1].calls[0].error.startswith(why)


@pytest.mark.parametrize(
    "answers, max_turns, why",
    [
        ([ADDS, ADDS.replace("a1", "a2")], 2, "no answer in 2 turns: it has had the turns"),
        (["", " ", ""], None, "no answer in 3 turns: one turn after the other gave neither"),
        ([Reply("See <add>", limited=True)] * 3, None, "gave neither a call nor an answer"),
    ],
)
async def test_a_run_that_ends_without_an_answer_raises(answers, max_turns, why):
    store = Kept()
    program, seen = New(*answers, tools=[add], store=store), []
    with pytest.raises(ExecutionError, match=why):
        async for message in program.branch.run("Go", tools=True, max_turns=max_turns):
            seen.append(message)
    assert list(program.branch.messages) == seen
    assert (await store.outcomes())[0] == "exhausted"
    program.answers = ["Hi"]
    assert await asyncio.wait_for(program.branch.chat("Again"), 5) == "Hi"


async def test_what_the_model_says_is_shown_to_the_chat_after():
    store = Kept()
    program = New("<lact a>add(a=1)</lact>", "It is 3.", "Yes.", tools=[add], store=store)
    await everything(program.branch.run("What is 1 + 2?", tools=True))
    (kept,) = program.branch._earlier  # what later chats may name instead of storing it again
    assert [kind for kind, *_ in kept.entries] == [Kind.INPUT]
    await program.branch.chat("Sure?")
    run, _, chat = store.opened
    assert (await store.result(chat))["replays"] == run
    # the turn that only called adds nothing but what came of it
    assert [(m["role"], m["content"]) for m in program.sent[-1]] == [
        ("user", "Instruction: What is 1 + 2?"),
        ("user", "[add(a=1)] 3"),
        ("assistant", "It is 3."),
        ("user", "Instruction: Sure?"),
    ]


async def test_a_failed_call_to_the_model_ends_the_run():
    store = Kept()
    program = New(ADDS, RuntimeError("503"), tools=[add], store=store)
    with pytest.raises(ExecutionError, match="API call failed: 503"):
        await everything(program.branch.run("What is 1 + 4?", tools=True))
    heard = [e.payload.get("status") for e in program.branch.actor.bus.events("model.")]
    assert heard == [None, "completed", None, "failed"]
    assert await store.outcomes() == ["failed", "success"]
    calls = await store.calls(store.opened[0])
    assert [call["status"] for call in calls] == ["ok", "failed"]


async def test_what_on_turn_raises_ends_an_acting_run():
    def hears(turn):
        if turn.calls:
            raise OSError("the history is full")

    program, store = New(ADDS, tools=[add], on_turn=hears, store=(store := Kept())), store
    with pytest.raises(OSError, match="the history is full"):
        await everything(program.branch.run("What is 1 + 4?", tools=True))
    assert len(program.sent) == 1 and (await store.outcomes())[0] == "failed"


async def test_a_tool_may_use_the_branch_it_is_called_on():
    turns, store = [], Kept()
    program = New(
        "<lact a>ask(text='why')</lact>", "because", "So.", store=store, on_turn=turns.append
    )

    async def ask(text: str) -> str:
        return await program.branch.chat_and_record(text)

    program.branch.register_tools(ask)
    seen = await asyncio.wait_for(everything(program.branch.run("Go", tools=True)), 5)
    assert shown(seen)[2:] == [
        ("calls", "ask", {"text": "why"}),
        ("result", "because"),
        ("said", "So."),
    ]
    assert [t.text for t in turns] == ["Go", "why", "because", "", "So."]


async def test_the_names_of_tools_are_checked_before_the_model_is_asked():
    program = New(tools=[add, broken])
    with pytest.raises(ValueError, match="no tool 'subtract'; it has: add, broken"):
        await everything(program.branch.run("Go", tools=["add", "subtract"]))
    with pytest.raises(TypeError, match="a tool is a function"):
        await everything(program.branch.run("Go", tools=[5]))
    assert not program.branch.messages


async def test_a_run_made_inside_an_operation_is_a_step_of_it():
    store = Kept()
    program = New(ADDS, "It is 5.", "unused", tools=[add], store=store)

    async def asked():
        *_, last = await everything(program.branch.run("What is 1 + 4?", tools=["add"]))
        return last.response

    assert await operation(program.branch, "outer", "one", asked) == "It is 5."
    outer, run, act = store.opened
    assert [s["run_id"] for s in await store.steps(outer)] == [run]
    assert [s["run_id"] for s in await store.steps(run)] == [act]


# --- who decides on a call, and where it is made ------------------------------------------------


async def test_what_a_hook_of_the_session_or_the_branch_refuses_the_model_reads():
    program = New("<lact a>add(a=9)</lact>", "<lact b>add(a=1)</lact>", "Fine.", tools=[add])
    session = Session(default_branch=program.branch)
    session.before(lambda run, call, request: "no nines" if request.a == 9 else None)
    program.branch.before(lambda run, call, request: "not that")
    seen = await everything(program.branch.run("Try", tools=True))
    assert [m.output["error"] for m in seen if isinstance(m, ActionResponse)] == [
        "refused: no nines",
        "refused: not that",
    ]
    assert "no nines" in program.sent[1][-1]["content"]
    assert "not that" in program.sent[2][-1]["content"] and seen[-1].response == "Fine."
    assert not program.branch.actor.bus.errors  # it heard of the call there, which is not its own


def save(text: str) -> None:
    """A tool whose own store does not take what it writes."""
    raise StoreError("the disk is full", "invalid")


async def test_a_store_that_does_not_take_what_a_tool_writes_ends_the_run():
    store = Kept()
    program = New("<lact a>save(text='x')</lact><lact b>add(a=1)</lact>", store=store)
    program.branch.register_tools([save, add])
    with pytest.raises(StoreError, match="the disk is full"):
        await everything(program.branch.run("Save it", tools=True))
    assert len(program.sent) == 1 and await store.outcomes() == ["failed", "failed"]
    assert [m.function for m in program.branch.messages if isinstance(m, ActionRequest)] == ["save"]


async def test_the_tool_of_a_plugin_is_offered_by_its_name(monkeypatch):
    program = New(ADDS, "It is 5.")
    monkeypatch.setattr(
        type(program.branch._action_manager),
        "_of_a_plugin",
        lambda self, name: Tool(func_callable=add) if name == "add" else None,
    )
    seen = await everything(program.branch.run("What is 1 + 4?", tools=["add"]))
    assert shown(seen)[2:4] == [ADDED[2], ("result", 5)]


class Served:
    """A provider's side of the chat protocol, one message after the other."""

    def __init__(self, *messages):
        self.messages, self.bodies = list(messages), []

    def __call__(self, request):
        self.bodies.append(json.loads(request.content))
        said = {"choices": [{"message": self.messages.pop(0), "finish_reason": "stop"}]}
        said["usage"] = {"prompt_tokens": 9, "completion_tokens": 2}
        return httpx.Response(200, json=said)


async def test_the_providers_own_tool_calls_are_made_the_same_way(monkeypatch):
    asks = {"name": "add", "arguments": '{"a": 1, "b": 4}'}
    served = Served(
        {
            "content": "I add them.",
            "tool_calls": [{"id": "call_1", "type": "function", "function": asks}],
        },
        {"content": "because"},
        {"content": "It is 5."},
    )
    answer_with(monkeypatch, served)
    model = iModel(
        model="openai/m", api_key="a.made.up.key", native_tools=True, concurrency_limit=1, seed=3
    )

    async def add(a: int, b: int = 2) -> int:
        """Adds two numbers.

        Args:
            a: the first of them
        """
        assert await Branch(chat_model=model).chat("why") == "because"
        return a + b

    branch = Branch(chat_model=model, tools=[add])
    seen = await asyncio.wait_for(everything(branch.run("What is 1 + 4?", tools=True, seed=7)), 5)
    assert shown(seen) == [*ADDED, ("result", 5), ("said", "It is 5.")]
    first, _, last = served.bodies
    tool, *view = first["tools"]
    assert tool["function"]["name"] == "add"
    names = [other["function"]["name"] for other in view]
    assert names == ["context__hide", "context__show", "context__summarize"]
    assert tool["function"]["description"].startswith("Adds two numbers.")
    assert tool["function"]["parameters"]["properties"]["a"]["description"] == "the first of them"
    assert first["seed"] == last["seed"] == 7 and "5" in str(last["messages"][-1])
    usage = [e.payload["tokens"]["input_tokens"] for e in branch.actor.bus.events("model.answered")]
    assert sum(usage) == 18


async def test_between_its_turns_a_run_has_no_place_among_the_models_calls(monkeypatch):
    answers, under_way, most = ["<lact a>ask()</lact>", "one", "two", "Done."], 0, 0

    async def backend(_):
        nonlocal under_way, most
        under_way += 1
        most = max(most, under_way)
        await settle()
        under_way -= 1
        return answers.pop(0)

    async def ask() -> list[str]:
        return await asyncio.gather(*(Branch(chat_model=model).chat("why") for _ in range(2)))

    monkeypatch.setattr(iModel, "backend", lambda *_, **__: backend)
    model = iModel(model="openai/m", api_key="a.made.up.key", concurrency_limit=1)
    seen = await asyncio.wait_for(
        everything(Branch(chat_model=model, tools=[ask]).run("Go", tools=True)), 5
    )
    assert seen[3].output == ["one", "two"] and most == 1


class Agent:
    """A command-line agent, which calls the tools while its turn is under way. A backend asked for without
    an actor is one of a chat."""

    def __init__(self, monkeypatch, *turns, chat=lambda _: "because", limit=1):
        self.turns, self.actor, self.ended = list(turns), None, []
        self._input_scale = 1.5  # how much more its provider counts than was thought
        self.model = iModel(model="claude_code/haiku", cli="/a", concurrency_limit=limit)

        def backend(model, options=None, *, specs=(), actor=None):
            self.actor = actor or self.actor
            return chat if actor is None else self

        monkeypatch.setattr(iModel, "backend", backend)

    async def __call__(self, messages):
        try:
            return await self.turns.pop(0)(self)
        except asyncio.CancelledError:
            self.ended.append("cut")
            raise

    async def use(self, name, **arguments):
        (live,) = self.actor.runs.values()
        result = await self.actor.call(live, name, arguments, alias=f"mcp_{name}")
        return result.value if result.ok else result.error


async def test_a_command_line_agent_calls_the_tools_in_its_turn(monkeypatch):
    got, turns = [], []

    async def turn(agent):
        got.extend(
            await asyncio.gather(agent.use("add", a=1, b=4), agent.use("broken", text="luck"))
        )
        got.append(await agent.use("add", a="one"))
        return "It is 5."

    agent = Agent(monkeypatch, turn)
    branch = Branch(chat_model=agent.model, tools=[add, broken], on_turn=turns.append)
    seen = await asyncio.wait_for(everything(branch.run("Go", tools=True)), 5)
    assert got[:2] == [5, "ToolError: no luck"] and "a: Input should be a valid integer" in got[2]
    assert list(branch.messages) == seen and shown(seen)[-1] == ("said", "It is 5.")
    answers = {m.content.action_request_id: m for m in seen if isinstance(m, ActionResponse)}
    asked = [m for m in seen if isinstance(m, ActionRequest)]
    assert [m.function for m in asked] == ["add", "broken", "add"]
    assert answers[str(asked[0].id)].output == 5
    assert all(seen.index(m) < seen.index(answers[str(m.id)]) for m in asked)
    assert [(t.text, len(t.calls)) for t in turns] == [("Go", 0), ("It is 5.", 3)]
    assert agent.model._input_scale == 1.5


async def test_a_bound_of_turns_is_refused_with_a_command_line_agent(monkeypatch):
    async def turn(agent):  # as many calls as it likes, one after the other, and all in one turn
        return str([await agent.use("add", a=n, b=n) for n in range(3)])

    agent, store = Agent(monkeypatch, turn), Kept()
    branch = Branch(chat_model=agent.model, tools=[add], store=store)
    with pytest.raises(ValueError, match="max_turns cannot hold claude_code: .* inside one turn"):
        await everything(branch.run("Go", tools=True, max_turns=1))
    assert len(branch.messages) == 0 and len(agent.turns) == 1  # nothing was asked
    seen = await asyncio.wait_for(everything(branch.run("Go", tools=True)), 5)
    assert shown(seen)[-1] == ("said", "[0, 2, 4]")
    assert [(await store.result(run))["turns"] for run in {seen[-1].metadata["run"]}] == [1]
    # without tools it is one question, and the bound is not read
    assert await everything(branch.run("Again", max_turns=1))


async def test_closing_the_run_ends_a_command_line_agents_turn(monkeypatch):
    made, store = [], Kept()

    def note(text: str) -> str:
        made.append(text)
        return text

    agent = Agent(monkeypatch, lambda agent: agent.use("note", text="x"))
    branch = Branch(chat_model=agent.model, tools=[note], store=store)
    run = branch.run("Go", tools=True)
    assert shown([await run.__anext__(), await run.__anext__()])[1] == (
        "calls",
        "note",
        {"text": "x"},
    )
    await asyncio.wait_for(run.aclose(), 5)
    assert agent.ended == ["cut"] and made == []
    asked, answered = branch.actor.bus.events("model.")
    assert (asked.kind, answered.kind) == ("model.asked", "model.answered")
    assert (answered.payload["status"], answered.payload["error"]) == ("error", "CancelledError")
    assert await store.outcomes() == ["stopped"]
    assert await asyncio.wait_for(branch.chat("Again"), 5) == "because"


async def test_what_ends_a_run_ends_the_agents_turn_too(monkeypatch):
    async def turn(agent):
        await agent.use("save", text="x")
        await asyncio.sleep(60)

    agent = Agent(monkeypatch, turn)
    branch = Branch(chat_model=agent.model, tools=[save])
    with pytest.raises(StoreError, match="the disk is full"):
        await asyncio.wait_for(everything(branch.run("Go", tools=True)), 5)
    assert agent.ended == ["cut"]


async def test_a_call_to_the_model_of_the_turn_it_is_made_in_waits_for_no_place(monkeypatch):
    async def turn(agent):
        return f"{await agent.use('ask', text='why')}, so."

    async def ask(text: str) -> str:
        other = Branch(chat_model=agent.model)
        return await other.chat(text) + await branch.chat(text)

    agent = Agent(monkeypatch, turn)
    branch, said = Branch(chat_model=agent.model, tools=[ask]), []
    async with asyncio.timeout(5):
        async for message in branch.run("Go", tools=True):
            if isinstance(message, ActionRequest):  # handled while the turn is under way
                said.append(await branch.chat("Aside"))
    assert said == ["because"] and message.response == "becausebecause, so."


@pytest.mark.parametrize("limit", [1, 2])
@pytest.mark.parametrize("own", [True, False], ids=["its-model", "another"])
@pytest.mark.parametrize("outlive", [False, True])
async def test_the_calls_a_tool_makes_at_once_stay_in_the_limit(monkeypatch, limit, own, outlive):
    """The turn lends its place to one of them while it waits, and one that outlives the turn keeps it."""
    under_way, most, others = 0, 0, []

    async def chat(_):
        nonlocal under_way, most
        under_way += 1
        most = max(most, under_way)
        await settle()
        under_way -= 1
        return "because"

    async def turn(agent):
        return f"{await agent.use('ask')} answers"

    async def ask() -> int:
        model = agent.model if own else iModel("codex", cli="/a", concurrency_limit=limit)
        chats = (Branch(chat_model=model).chat("why") for _ in range(5))
        others.extend(asyncio.create_task(chat) for chat in chats)
        await (asyncio.sleep(0) if outlive else asyncio.wait(others))
        return len(others)

    agent = Agent(monkeypatch, turn, chat=chat, limit=limit)
    branch = Branch(chat_model=agent.model, tools=[ask])
    seen = await asyncio.wait_for(everything(branch.run("Go", tools=True)), 5)
    assert await asyncio.wait_for(asyncio.gather(*others), 5) == ["because"] * 5
    assert seen[-1].response == "5 answers" and most == limit
    assert agent.model._slots._taken == 0


@pytest.mark.parametrize("apart", [False, True])
async def test_the_program_asks_the_model_on_another_branch_as_it_handles_a_message(
    monkeypatch, apart
):
    async def turn(agent):
        return f"{await agent.use('add', a=1)}, so."

    agent = Agent(monkeypatch, turn)
    branch, other, said = (
        Branch(chat_model=agent.model, tools=[add]),
        Branch(chat_model=agent.model),
        [],
    )
    async with asyncio.timeout(5):
        async for message in branch.run("Go", tools=True):
            if isinstance(message, ActionRequest):  # handled while the turn is under way
                asked = other.chat("Aside")
                said.append(await (asyncio.create_task(asked) if apart else asked))
    assert said == ["because"] and message.response == "3, so."
    assert _chat._HANDLING.get() == ()  # nothing of the run is kept


async def test_a_call_that_has_lost_the_run_waits_for_the_agents_time_to_be_up(monkeypatch):
    """A task the program started before the run takes a place of its own. With a limit of one that is the
    turn's, so the call is answered when the turn ends, and the run then raises what ended it."""

    async def turn(agent):
        try:
            async with asyncio.timeout(0.2):  # as the backend bounds the program it runs
                return await agent.use("add", a=1)
        except TimeoutError:
            raise RuntimeError("the agent did not answer within 0.2s") from None

    agent, asked, said = Agent(monkeypatch, turn), asyncio.Event(), []

    async def aside():
        await asked.wait()
        said.append(await Branch(chat_model=agent.model).chat("Aside"))

    helper = asyncio.create_task(aside())
    async with asyncio.timeout(5):
        with pytest.raises(RuntimeError, match="did not answer within"):
            async for message in Branch(chat_model=agent.model, tools=[add]).run("Go", tools=True):
                if isinstance(message, ActionRequest):
                    asked.set()
                    await settle()
                    assert said == []  # the run waits for the program, and the call for the run
                    await helper
    assert said == ["because"] and agent.model._slots._taken == 0


async def test_a_run_made_for_a_message_of_another_lends_its_own_place(monkeypatch):
    async def outer(agent):
        return f"{await agent.use('add', a=1)}, so."

    async def inner(agent):
        return f"{await agent.use('ask')}, then."

    async def ask() -> str:
        return await Branch(chat_model=agent.model).chat("why")

    agent = Agent(monkeypatch, outer, inner)
    branch, said = Branch(chat_model=agent.model, tools=[add]), []
    async with asyncio.timeout(5):
        async for message in branch.run("Go", tools=True):
            if isinstance(message, ActionRequest):
                other = Branch(chat_model=agent.model, tools=[ask])
                said = await everything(other.run("Aside", tools=True))
    assert said[-1].response == "because, then." and message.response == "3, so."


async def test_a_task_started_for_a_message_has_the_place_while_that_is_handled(monkeypatch):
    order, later = [], asyncio.Event()

    async def turn(agent):
        await agent.use("add", a=1)
        await settle()  # time for the other call to begin, if it had a place
        order.append("the turn")
        return "Done."

    def chat(_):
        order.append("the task")
        return "because"

    async def aside():
        await later.wait()
        return await Branch(chat_model=agent.model).chat("Aside")

    agent = Agent(monkeypatch, turn, chat=chat)
    async with asyncio.timeout(5):
        async for message in Branch(chat_model=agent.model, tools=[add]).run("Go", tools=True):
            if isinstance(message, ActionRequest):
                task = asyncio.create_task(aside())
            elif isinstance(message, ActionResponse):
                later.set()
        assert await task == "because"
    assert order == ["the turn", "the task"]


def test_a_command_line_model_acts_through_a_session_of_the_run():
    actor = Actor("a")
    made = iModel(model="claude_code/haiku", cli="/a", timeout=7.0).backend(actor=actor)
    assert isinstance(made, claude_code.ClaudeCodeSession)
    assert (made.actor, made.model, made.cli, made.timeout) == (actor, "haiku", "/a", 7.0)
    made = iModel(model="codex/gpt-6-luna", cli="/a").backend(actor=actor)
    assert isinstance(made, codex.CodexSession) and made.actor is actor


async def test_what_fails_in_the_last_turn_a_run_may_take_is_raised():
    program = New("<lact a>save(text='x')</lact>", tools=[save])
    with pytest.raises(StoreError, match="the disk is full"):
        await everything(program.branch.run("Save it", tools=True, max_turns=1))


async def test_a_backend_that_answers_no_text_ends_the_run():
    branch = Branch(chat_model=lambda messages: 5, tools=[add])
    with pytest.raises(TypeError, match="the backend answered a int, not text"):
        await everything(branch.run("Go", tools=True))
    assert held(branch) == ["Instruction"]


async def test_a_conversation_over_the_models_tokens_is_not_sent(monkeypatch):
    served = Served()
    answer_with(monkeypatch, served)
    model = iModel(model="openai/m", api_key="a.made.up.key", max_input_tokens=5)
    branch = Branch(chat_model=model, tools=[add])
    with pytest.raises(
        InputTokenCapError, match=r"the conversation is ~\d+ tokens, over the 5 it"
    ) as e:
        await everything(branch.run("Go on. " * 40, tools=True))
    assert e.value.details == {"reason": "context", "turns": 0}
    assert isinstance(e.value.__cause__, JobError)
    for asked in (everything(branch.run("Go on. " * 40)), branch.chat("Go on. " * 40)):
        with pytest.raises(InputTokenCapError, match="refused before sending") as e:
            await asked
        assert e.value.details == {"reason": "context", "turns": 0}
    assert served.bodies == []


async def test_a_model_that_names_no_limit_is_asked_whatever_the_length():
    class Total(BaseModel):
        n: int

    long = "word " * 300_000
    branch = Branch(chat_model=lambda messages: '{"n": 1}', tools=[add])
    assert await branch.parse(long, response_format=Total) == Total(n=1)
    fresh = {"context": long, "progression": []}
    assert await branch.operate(instruction="Go", response_format=Total, **fresh) == Total(n=1)
    *_, last = await everything(branch.run("Go", tools=True, **fresh))
    assert last.response == '{"n": 1}'


async def test_a_run_the_backend_finds_over_the_models_tokens_says_so(monkeypatch):
    def look() -> str:
        """Looks."""
        return "word " * 1500

    served = Served({"content": "<lact a>look()</lact>"})
    answer_with(monkeypatch, served)
    model = iModel(model="openai/m", api_key="a.made.up.key", max_input_tokens=1200)
    # what the run reckons is under the limit, and the request that would be sent is over it
    monkeypatch.setattr("lionagi.runtime.actor._over", lambda run: None)
    branch = Branch(chat_model=model, tools=[look])
    with pytest.raises(InputTokenCapError, match="refused before sending") as e:
        await everything(branch.run("Go", tools=True))
    assert e.value.details == {"reason": "context", "turns": 1} and len(served.bodies) == 1


async def test_only_a_run_over_its_tokens_names_them():
    def refused(messages):
        raise OSError("no route")

    for asked in ({"tools": True}, {}):
        with pytest.raises(ExecutionError, match="no route") as e:
            await everything(Branch(chat_model=refused, tools=[add]).run("Go", **asked))
        assert e.value.details == {} and type(e.value) is ExecutionError
    image = "data:image/png;base64,iVBORw0KGgo="
    blind = Branch(chat_model=lambda messages: "never", tools=[add])
    with pytest.raises(JobError, match="sends none") as e:
        await everything(blind.run("Go", images=[image], tools=True))
    assert e.value.reason is None


async def test_a_tool_whose_name_no_command_can_have_is_offered_under_another():
    def named(name):
        tool = Tool(func_callable=add)
        tool.tool_schema["function"]["name"] = name
        return tool

    program = New(
        "<lact a>my_add(a=1)</lact><lact b>_2nd(a=2)</lact><lact c>my_add(a='x')</lact>", "Done."
    )
    program.branch.register_tools([named("my-add"), named("2nd")])
    seen = await everything(program.branch.run("Go", tools=["my-add", "2nd"]))
    calls = [(m.function, m.arguments) for m in seen if isinstance(m, ActionRequest)]
    assert calls == [("my-add", {"a": 1}), ("2nd", {"a": 2}), ("my-add", {"a": "x"})]
    results = [m.output for m in seen if isinstance(m, ActionResponse)]
    assert results[:2] == [3, 4] and results[2]["function"] == "my-add"


async def test_the_model_reads_the_words_of_a_tools_schema():
    tool = Tool(func_callable=add)
    said = tool.tool_schema["function"]
    said["description"] = "Sums,\n  carefully."
    said["parameters"]["properties"]["a"]["description"] = "the left one"
    del said["parameters"]["properties"]["b"]["description"]
    program = New("Done.", tools=[tool])
    await everything(program.branch.run("Go", tools=True))
    system = program.sent[0][0]["content"]
    assert "add: Sums, carefully." in system and "# the left one" in system
    assert "what is added to it" not in system


# --- an order to stop ------------------------------------------------------------------------


def ordered(program, kind, directive):
    """Leaves the order as the first message of this kind is recorded."""

    def leave(message):
        if isinstance(message, kind):
            program.branch.msgs._added.remove(leave)
            program.branch.control(directive, reason="enough")

    program.branch.msgs._added.append(leave)


def made_by_add(asked):
    def add(a: int, b: int) -> int:
        asked.append((a, b))
        return a + b

    return add


async def test_a_run_told_to_cancel_makes_no_call_and_ends_as_one_that_is_over():
    made = []
    program = New(ADDS, "It is 5.", tools=[made_by_add(made)])
    ordered(program, ActionRequest, LoopDirective.CANCEL)
    messages = await everything(program.branch.run("What is 1 + 4?", tools=True))
    assert shown(messages) == ADDED[:2]
    assert made == [] and len(program.sent) == 1
    *_, end = program.branch.actor.bus.events("run.")
    assert (end.kind, end.payload["outcome"]) == ("run.completed", "Stopped")
    assert program.branch.poll_control() is None


async def test_the_program_orders_the_end_as_it_is_given_a_request():
    made = []
    program = New(ADDS, "It is 5.", tools=[made_by_add(made)])
    seen = []
    async for message in program.branch.run("What is 1 + 4?", tools=True):
        seen.append(message)
        if isinstance(message, ActionRequest):
            program.branch.control(LoopDirective.CANCEL)
    assert shown(seen) == ADDED
    assert made == [] and len(program.sent) == 1


@pytest.mark.parametrize("tools", [None, True])
@pytest.mark.parametrize("directive", [LoopDirective.CANCEL, LoopDirective.BREAK])
async def test_an_order_left_at_the_instruction_or_before_it_keeps_the_model_from_being_asked(
    tools, directive
):
    program = New("four", tools=[add])
    program.branch.control(directive, reason="enough")
    run = program.branch.run("What is 2 + 2?", tools=tools)
    if directive is LoopDirective.CANCEL:
        assert await everything(run) == []
    else:
        with pytest.raises(LoopBreak, match="enough"):
            await everything(run)
    assert program.sent == []


@pytest.mark.parametrize("tools", [None, True])
async def test_a_run_told_to_break_raises_at_the_answer_too(tools):
    program = New("four", tools=[add])
    ordered(program, AssistantResponse, LoopDirective.BREAK)
    seen = []
    with pytest.raises(LoopBreak, match="enough"):
        async for message in program.branch.run("What is 2 + 2?", tools=tools):
            seen.append(message)
    assert shown(seen) == [("asked", "What is 2 + 2?")]
    assert program.branch.messages[-1].response == "four"
    *_, end = program.branch.actor.bus.events("run.")
    # without tools the model is asked once, and that run is over before the answer is given
    ended = "Stopped" if tools else "Success"
    assert (end.kind, end.payload["outcome"]) == ("run.completed", ended)


async def test_an_order_to_continue_changes_nothing():
    program = New(ADDS, "It is 5.", tools=[add])
    ordered(program, ActionRequest, LoopDirective.CONTINUE)
    messages = await everything(program.branch.run("What is 1 + 4?", tools=True))
    assert shown(messages)[-1] == ("said", "It is 5.")
    assert program.branch.poll_control() is None


@pytest.mark.parametrize("limit", [150_000, 50_000, 20_000])
async def test_a_long_run_stays_within_what_a_small_model_may_hold(limit):
    def read(n: int) -> str:
        """Reads."""
        return "word " * 1000

    turns, shown = iter(range(1, 100)), []

    def model(messages):
        shown.append(sum(len(m.content) for m in messages))
        turn = next(turns)
        return f"<lact c{turn}>read(n={turn})</lact>" if turn < 70 else "done"

    model.max_input_tokens = limit
    messages = await everything(Branch(chat_model=model, tools=[read]).run("Go", tools=True))
    assert messages[-1].response == "done" and len(shown) == 70
    assert max(shown) > shown[-1]  # what was read first was taken out on the way


async def test_a_tool_name_the_model_made_up_is_refused_under_that_name():
    model = scripted_imodel(
        [ToolCallResponse(name="ad", arguments={"a": 1}), TextResponse(content="No.")]
    )
    seen = await everything(Branch(chat_model=model, tools=[add]).run("Add.", tools=True))
    request, response = [m for m in seen if isinstance(m, ActionRequest | ActionResponse)]
    assert (request.function, request.arguments) == ("ad", {"a": 1})
    assert response.output["error"] == "unknown command 'ad'"
