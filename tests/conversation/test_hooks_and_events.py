"""The hooks and the events of a Session and its Branches (ADR-0161)."""

import asyncio
import json
import re
from contextlib import aclosing, suppress
from dataclasses import FrozenInstanceError, fields
from pathlib import Path

import pytest
from pydantic import BaseModel

from lionagi._errors import InputTokenCapError, RequestRefusedError
from lionagi.backends import openrouter
from lionagi.conversation import Branch, Session, iModel
from lionagi.conversation._messages import Messages
from lionagi.operations.node import create_operation
from lionagi.protocols.action.tool import ActionGovernanceDeniedError, Tool
from lionagi.protocols.flow_requests import EscalationRequest, SpawnRequest
from lionagi.protocols.messages import ActionRequest, ActionResponse
from lionagi.runtime import Handler, Result
from lionagi.runtime.record import Kind
from lionagi.runtime.spec import spec_name
from lionagi.session.control import LoopDirective

from ._programs import IMAGE, Kept, New, _as_sent, echo
from .test_flow import asks, calls, graph
from .test_rounds import DONE, says
from .test_run import Served, everything

REFERENCE = Path(__file__).parents[2] / "docs" / "reference" / "agent-hooks.md"


class Deletes:
    """A tool, and what it deleted."""

    def __init__(self):
        self.gone = []

    def tool(self):
        def delete(path: str) -> str:
            """Deletes a file."""
            self.gone.append(path)
            return f"deleted {path}"

        return delete


class Answer(BaseModel):
    text: str


class Unreadable(BaseModel):
    """Arguments that cannot be written down."""

    def model_dump(self, mode="python", **_):
        if mode == "json":  # for the run's record
            return {}
        raise RuntimeError("no")


def request(path="notes.txt"):
    return {"function": "delete", "arguments": {"path": path}}


def told(session, pattern="*"):
    return [event.kind for event in session.bus.events(pattern)]


async def by_act(monkeypatch, tool):
    branch = Branch(chat_model=echo, tools=[tool])
    return branch, lambda b: b.act(request()), lambda: None


async def by_operate(monkeypatch, tool):
    answer = json.dumps({"action_required": True, "action_requests": [request()]})
    made = New(answer, tools=[tool])
    return made.branch, lambda b: b.operate(instruction="tidy", actions=True), lambda: None


async def by_react(monkeypatch, tool):
    made = New(says("look", request()), DONE, tools=[tool])
    return made.branch, lambda b: b.ReAct(instruction="tidy", tools=True), lambda: made.sent[1:]


async def by_run(monkeypatch, tool):
    made = New('<lact a>delete(path="notes.txt")</lact>', "Done.", tools=[tool])
    return made.branch, lambda b: everything(b.run("tidy", tools=True)), lambda: made.sent[1:]


async def by_a_native_call(monkeypatch, tool):
    asked = {"name": "delete", "arguments": '{"path": "notes.txt"}'}
    served = Served(
        {"content": None, "tool_calls": [{"id": "1", "type": "function", "function": asked}]},
        {"content": "Done."},
    )
    monkeypatch.setattr(openrouter._transport, "_open", served)
    model = iModel(model="openai/m", api_key="a.made.up.key", native_tools=True)
    branch = Branch(chat_model=model, tools=[tool])
    return branch, lambda b: everything(b.run("tidy", tools=True)), lambda: served.bodies[1:]


# --- before and after ----------------------------------------------------------------------------


@pytest.mark.parametrize("refuses", [True, False])
@pytest.mark.parametrize("way", [by_act, by_operate, by_react, by_run, by_a_native_call])
async def test_every_way_to_call_a_tool_asks_the_sessions_hook_once(monkeypatch, way, refuses):
    files, asked = Deletes(), []
    branch, call, sent_after = await way(monkeypatch, files.tool())
    session = Session(default_branch=branch)

    @session.before
    async def guard(run, call, arguments):
        asked.append((call.name, arguments.path))
        return "files are kept, ask the person" if refuses else None

    await asyncio.wait_for(call(branch), 5)
    assert asked == [("delete", "notes.txt")]
    assert files.gone == ([] if refuses else ["notes.txt"])
    said = str([m.output for m in branch.messages if m.class_name() == "ActionResponse"])
    assert ("refused: files are kept, ask the person" in said) is refuses
    if (later := sent_after()) is not None:  # the model reads it
        assert ("files are kept, ask the person" in str(later)) is refuses
    # one call is told once, whatever way it was made
    assert told(session, "command.") == ["command.requested", "command.settled"]
    (settled,) = session.bus.events("command.settled")
    assert (settled.payload["ok"], settled.payload["reason"]) == (
        (False, "refused") if refuses else (True, None)
    )


async def test_every_branch_of_a_session_and_every_copy_has_its_hooks():
    files = Deletes()
    session = Session()
    session.before(lambda run, call, arguments: "no")
    late = Branch(tools=[files.tool()])
    assert late.actor.shared == ([], [])  # the actor is there before the Branch joins
    session.include_branches(late)
    copies = [late.clone(), late.clone().clone(), session.split(late), session.new_branch()]
    copies[-1].register_tools(files.tool())
    for branch in (late, *copies):
        with pytest.raises(ActionGovernanceDeniedError, match="^refused: no$"):
            await branch.act(request(), suppress_errors=False)
    asked = [{"action_request": request(name)} for name in "ab"]
    session.default_branch = late
    await session.flow(graph(one=calls("act", **asked[0]), two=calls("act", **asked[1])))
    assert files.gone == [] and len(session.branches) > 4  # the flow ran them on copies

    session.befores.clear()
    await late.act(request())
    assert files.gone == ["notes.txt"]


async def test_a_branch_that_leaves_loses_the_hooks_and_is_not_heard():
    files, heard = Deletes(), []
    branch = Branch(tools=[files.tool()])
    session = Session(default_branch=branch)
    session.before(lambda run, call, arguments: "no")
    branch.actor.bus.subscribe("command.settled", lambda event: heard.append(event.payload["ok"]))
    await branch.act(request())
    before = len(session.bus.log)
    session.remove_branch(branch)
    await branch.act(request())
    assert files.gone == ["notes.txt"] and heard == [False, True]
    assert len(session.bus.log) == before

    other = Session(default_branch=branch)
    other.include_branches(branch)  # once more, and it is still heard once
    await branch.act(request())
    assert told(other, "command.settled") == ["command.settled"] and len(session.bus.log) == before


async def test_the_sessions_hooks_come_first_and_each_sees_what_the_one_before_left():
    files, seen = Deletes(), []
    branch = Branch(tools=[files.tool()])
    session = Session(default_branch=branch)

    @branch.before
    def last(run, call, arguments):
        seen.append(arguments.path)
        return {"path": arguments.path + ".old"}

    @session.before
    def first(run, call, arguments):
        seen.append(arguments.path)
        return {"path": "copy"}

    @branch.after
    def closing(run, call, arguments, result):
        seen.append(result.value)
        return Result(result.spec, True, value="done")

    @session.after
    def noting(run, call, arguments, result):
        seen.append((arguments.path, result.value))

    (answer,) = await branch.act(request())
    assert files.gone == ["copy.old"] and answer.output == "done"
    assert seen == ["notes.txt", "copy", ("copy.old", "deleted copy.old"), "deleted copy.old"]
    session.befores.remove(first)
    session.afters.remove(noting)
    await branch.act(request())
    assert files.gone[1:] == ["notes.txt.old"] and len(seen) == 6


@pytest.mark.parametrize("when", ["before", "after"])
async def test_what_a_hook_raises_is_on_the_record_and_only_its_class_is_told(when):
    files, store = Deletes(), Kept()
    made = New(
        '<lact a>delete(path="notes.txt")</lact>', "Done.", tools=[files.tool()], store=store
    )
    session = Session(default_branch=made.branch)

    def broken(*_):
        raise LookupError("/home/me/private")

    getattr(session, when)(broken)
    await everything(made.branch.run("tidy", tools=True))
    assert files.gone == ([] if when == "before" else ["notes.txt"])
    said = str([m.output for m in made.branch.messages if m.class_name() == "ActionResponse"])
    assert ("refused: broken failed, LookupError" in said) is (when == "before")
    assert ("deleted notes.txt" in said) is (when == "after")  # the result stands
    outside = [made.sent, made.branch.to_dict(), session.to_dict(), session.bus.log]
    outside.append([log.to_dict() for log in made.branch.logs])
    assert "private" not in str(outside)
    entries = [e for run in store.opened for e in await store.history(run)]
    kept = [e.meta["hook_failures"] for e in entries if "hook_failures" in e.meta]
    assert kept == [["broken: LookupError: /home/me/private"]]


async def test_what_on_turn_raises_at_a_prompt_keeps_the_model_from_being_asked():
    def told_of(turn):
        raise PermissionError("not that")

    made = New("never", on_turn=told_of)
    session = Session(default_branch=made.branch)
    with pytest.raises(PermissionError, match="not that"):
        await made.branch.communicate("Tell me.")
    assert made.sent == [] and told(session, "model.") == []


@pytest.mark.parametrize("way", ["chat", "interpret", "parse", "rewriting", "clone"])
async def test_what_on_turn_is_not_asked_about(way):
    """The ways a prompt reaches a model past it. A function as the model hears them all."""
    heard = []

    def told_of(turn):
        raise PermissionError("not that")

    def model(messages):
        heard.append(str(messages))
        return '{"text": "Hello."}'

    branch = Branch(chat_model=model, on_turn=told_of)
    if way == "chat":
        await branch.chat("Tell me.")
    elif way == "interpret":
        await branch.interpret("Tell me.")
    elif way == "parse":
        await branch.parse(
            "Tell me.", response_format=Answer, max_retries=1, handle_validation="return_none"
        )
    elif way == "clone":
        await branch.clone().communicate("Tell me.")
    else:
        with pytest.raises(PermissionError):
            await branch.ReAct({"instruction": "Tell me."}, interpret=True)
    assert len(heard) == 1 and "Tell me." in heard[0]


@pytest.mark.parametrize("way", ["chat", "communicate", "parse"])
async def test_a_function_as_the_model_hears_no_request_to_another_model(way):
    heard = []

    def guarded(messages):
        raise PermissionError("not that")

    def other(messages):
        heard.append(str(messages))
        return '{"text": "Hello."}'

    branch = Branch(chat_model=guarded, parse_model=other)
    if way == "parse":
        await branch.parse("Tell me.", response_format=Answer)
    elif way == "chat":
        await branch.chat("Tell me.", imodel=other)
    else:
        await branch.communicate("Tell me.", chat_model=other)
    assert len(heard) == 1 and "Tell me." in heard[0]


# --- before_model --------------------------------------------------------------------------------


WAYS = {
    "chat": lambda b: b.chat("Tell me."),
    "communicate": lambda b: b.communicate("Tell me."),
    "operate": lambda b: b.operate(instruction="Tell me.", response_format=Answer),
    "parse": lambda b: b.parse("Tell me.", response_format=Answer),
    "interpret": lambda b: b.interpret("Tell me."),
    "run": lambda b: everything(b.run("Tell me.")),
    "run with tools": lambda b: everything(b.run("Tell me.", tools=True)),
    "clone": lambda b: b.clone().communicate("Tell me."),
    "clone of a clone": lambda b: b.clone().clone().chat("Tell me."),
}


@pytest.mark.parametrize("refuses", [True, False])
@pytest.mark.parametrize("way", WAYS)
async def test_every_request_to_a_model_asks_the_sessions_hook_once(way, refuses):
    made, asked = New('{"text": "Hello."}'), []
    session = Session(default_branch=made.branch)

    @session.before_model
    async def guard(run, model, messages):
        assert isinstance(messages, tuple)  # nothing can be put in or taken out
        asked.append((run.id, model, _all_as_sent(messages)))
        return "not that" if refuses else None

    if refuses:
        with pytest.raises(RequestRefusedError, match="^not that$"):
            await WAYS[way](made.branch)
        assert made.sent == []
    else:
        await WAYS[way](made.branch)
        assert [messages for _, _, messages in asked] == made.sent  # what it saw is what was sent
    ((run, model, messages),) = asked
    assert model is made and "Tell me." in str(messages)
    if "clone" not in way:
        assert run == session.bus.events("run.started")[-1].payload["run"]


def _all_as_sent(messages):
    return [{"role": m.role, "content": _as_sent(m)} for m in messages]


def _assigns_quietly(part):
    for field in fields(part):
        with suppress(FrozenInstanceError):
            setattr(part, field.name, "other")


@pytest.mark.parametrize("quiet", [True, False])
async def test_a_hook_cannot_change_what_the_guard_before_it_let_through(quiet):
    """What the provider gets is what the Session's guard was shown, whatever a Branch's hook after it does."""
    made, shown = New("Hello.", "Hello."), []
    session = Session(default_branch=made.branch)
    await made.branch.communicate("Who are you?")
    made.sent.clear()
    session.before_model(lambda run, model, messages: shown.append(_all_as_sent(messages)))

    @made.branch.before_model
    def changes(run, model, messages):
        for message in messages:
            if not quiet:
                message.content = "other"
            for part in (message, *(p for p in message.parts if not isinstance(p, str))):
                _assigns_quietly(part)
        for kept in made.branch.messages:  # the conversation, from which the request was made
            kept.content = type(kept.content)()

    ask = made.branch.chat("Tell me.", images=[IMAGE])
    if quiet:
        assert await ask == "Hello."
        assert made.sent == shown and IMAGE in str(shown) and "Who are you?" in str(shown)
    else:
        with pytest.raises(RequestRefusedError, match="^changes failed, FrozenInstanceError$"):
            await ask
        assert made.sent == [] and len(shown) == 1


async def test_a_refused_request_is_told_with_nothing_of_the_call_before_it():
    files, runs = Deletes(), []
    made = New('<lact a>delete(path="notes.txt")</lact>', "never", tools=[files.tool()])
    session = Session(default_branch=made.branch)

    @session.before_model
    def once(run, model, messages):
        runs.append(run.id)
        return "one request is enough" if len(runs) > 1 else None

    with pytest.raises(RequestRefusedError, match="one request is enough"):
        await everything(made.branch.run("tidy", tools=True))
    assert files.gone == ["notes.txt"] and len(made.sent) == 1
    assert runs == [session.bus.events("run.started")[0].payload["run"]] * 2
    first, second = (e.payload for e in session.bus.events("model.answered"))
    assert (first["status"], first["latency_ms"] is None) == ("completed", False)
    assert (second["status"], second["error"]) == ("error", "RequestRefusedError")
    assert second["latency_ms"] is None and second["tokens"] is None
    assert "one request is enough" not in str([e.payload for e in session.bus.log])


async def test_the_request_after_an_answer_that_cannot_be_used_is_asked_about_too():
    made, asked = New("<lact a>delete(</lact>", "Done.", tools=[Deletes().tool()]), []
    session = Session(default_branch=made.branch)
    session.before_model(lambda run, model, messages: asked.append(len(messages)))
    await everything(made.branch.run("tidy", tools=True))
    assert asked == [len(sent) for sent in made.sent] and len(asked) == 2


@pytest.mark.parametrize("interpret", [True, False])
async def test_react_stops_at_a_refused_request(interpret):
    """The rewriting of the instruction is a request of its own."""
    files, seen = Deletes(), []
    answers = ["Do tidy."] * interpret + [says("look", request()), DONE]
    made = New(*answers, tools=[files.tool()])

    @made.branch.before_model
    def few(run, model, messages):
        seen.append(1)
        return "enough" if len(seen) == len(answers) else None

    with pytest.raises(RequestRefusedError, match="^enough$"):
        await made.branch.ReAct({"instruction": "tidy"}, tools=True, interpret=interpret)
    assert len(made.sent) == len(answers) - 1 and files.gone == ["notes.txt"]


@pytest.mark.parametrize("handling", ["raise", "return_none", "return_value"])
async def test_parse_neither_repeats_nor_hides_a_refused_request(handling):
    made, asked = New(), []

    @made.branch.before_model
    def guard(run, model, messages):
        asked.append(1)
        return "not that"

    with pytest.raises(RequestRefusedError, match="^not that$"):
        await made.branch.parse(
            "Tell me.", response_format=Answer, max_retries=3, handle_validation=handling
        )
    assert len(asked) == 1


@pytest.mark.parametrize("handling", ["raise", "return_none", "return_value"])
async def test_parse_neither_repeats_nor_hides_a_request_over_the_models_tokens(
    monkeypatch, handling
):
    served = Served()
    monkeypatch.setattr(openrouter._transport, "_open", served)
    model = iModel(model="openai/m", api_key="a.made.up.key", max_input_tokens=5)
    session = Session(default_branch=Branch(parse_model=model))
    with pytest.raises(InputTokenCapError, match="refused before sending"):
        await session.default_branch.parse(
            "Tell me. " * 40, response_format=Answer, max_retries=3, handle_validation=handling
        )
    assert len(session.bus.events("model.asked")) == 1 and served.bodies == []


async def test_the_hook_is_asked_about_every_model_a_call_names():
    first, other = New(), New("Hello.", '{"text": "Hello."}')
    first.branch.parse_model = other
    seen = []
    first.branch.before_model(lambda run, model, messages: seen.append(model))
    await first.branch.chat("Tell me.", imodel=other)
    await first.branch.parse("Tell me.", response_format=Answer)
    assert seen == [other, other] and first.sent == []


async def test_the_sessions_model_hooks_come_first_and_one_can_be_taken_out():
    made, order = New(*"abcd"), []

    def named(name, says=None):
        def hook(run, model, messages):
            order.append(name)
            return says

        return hook

    made.branch.before_model(named("branch"))
    session = Session()
    session.before_model(named("session"))
    session.include_branches(made.branch)  # it joined after the hook was there
    await made.branch.chat("Tell me.")
    assert order == ["session", "branch"]

    no = session.before_model(named("no", "not that"))
    with pytest.raises(RequestRefusedError):
        await made.branch.chat("Tell me.")
    assert order[2:] == ["session", "no"]  # the first that refuses ends it
    session.model_befores.remove(no)
    await made.branch.chat("Tell me.")
    assert order[4:] == ["session", "branch"]

    copy = made.branch.clone()
    copy.before_model(named("copy"))
    session.remove_branch(made.branch)
    await made.branch.chat("Tell me.")
    assert order[6:] == ["branch"]
    await copy.chat("Tell me.")
    assert order[7:] == ["session", "branch", "copy"]
    assert "model_befores" not in str(session.to_dict()) + str(made.branch.to_dict())


async def test_a_model_hook_that_raises_or_says_neither_refuses():
    made = New()

    @made.branch.before_model
    def broken(run, model, messages):
        raise KeyError("/home/me/secret")

    with pytest.raises(RequestRefusedError, match="^broken failed, KeyError$") as raised:
        await made.branch.chat("Tell me.")
    assert isinstance(raised.value.__cause__, KeyError)

    made.branch.model_befores.clear()
    for said in (True, False, "", [], {}):
        made.branch.model_befores[:] = [lambda run, model, messages, said=said: said]
        with pytest.raises(RequestRefusedError):
            await made.branch.chat("Tell me.")
    assert made.sent == []


async def test_a_flow_asks_the_hook_and_the_operation_fails():
    made = New("never")
    session = Session(default_branch=made.branch)
    session.before_model(lambda run, model, messages: "not that")
    await session.flow(graph(one=asks("Tell me.")))
    assert made.sent == [] and told(session, "flow.operation.failed") == ["flow.operation.failed"]


async def test_a_hook_that_waits_holds_no_place_of_the_model(monkeypatch):
    monkeypatch.setattr(
        openrouter._transport, "_open", Served({"content": "second"}, {"content": "first"})
    )
    model = iModel(model="openai/m", api_key="a.made.up.key", concurrency_limit=1)
    slow, quick = Branch(chat_model=model), Branch(chat_model=model)
    asked, allowed = asyncio.Event(), asyncio.Event()

    @slow.before_model
    async def person(run, model, messages):
        asked.set()
        await allowed.wait()

    waits = asyncio.create_task(slow.chat("Tell me."))
    await asyncio.wait_for(asked.wait(), 5)
    assert await asyncio.wait_for(quick.chat("Tell me."), 5) == "second"
    allowed.set()
    assert await asyncio.wait_for(waits, 5) == "first"


# --- events --------------------------------------------------------------------------------------


async def test_an_event_names_the_branch_it_is_from_and_none_is_saved():
    session, heard = Session(), []
    branches = [session.new_branch(chat_model=echo, name=name) for name in "ab"]

    @session.on("run.completed")
    def note(event):
        heard.append(event.payload["branch"])

    for branch in branches:
        await branch.communicate("Hello.")
    assert [b for b in dict.fromkeys(heard)] == [str(branch.id) for branch in branches]
    names = [(b, k) for b in heard[:1] for k in ("run.started", "model.asked", "model.answered")]
    kinds = {(e.payload["branch"], e.kind) for e in session.bus.log}
    assert kinds >= {*names}
    assert "branch" not in branches[0].actor.bus.log[0].payload
    assert "model.asked" not in json.dumps(session.to_dict())
    assert Session.from_dict(session.to_dict()).bus.log == []


@pytest.mark.parametrize("fails", [False, True])
async def test_a_model_call_is_told_by_names_and_counts(fails):
    def backend(view):
        if fails:
            raise ConnectionError("the provider said a secret")
        return "Hello."

    session = Session(default_branch=Branch(chat_model=backend))
    if fails:
        with pytest.raises(Exception, match="a secret"):
            await session.default_branch.communicate("Hi")
    else:
        await session.default_branch.communicate("Hi")
    asked, answered = session.bus.events("model.")
    names = {
        "branch": str(session.default_branch.id),
        "model": "unknown",
        "provider": "unknown",
    }
    assert asked.payload == names
    latency = answered.payload.pop("latency_ms")
    status, error = ("failed", "ConnectionError") if fails else ("completed", None)
    assert latency >= 0
    assert answered.payload == {**names, "status": status, "tokens": None, "error": error}
    assert "secret" not in str(session.bus.log)


async def test_a_run_tells_of_calls_that_no_tool_was_there_for():
    made = New(
        '<lact a>delete()</lact><lact b>nothing(x=1)</lact><lact c>context.hide(refs=["a"])</lact>',
        "Done.",
        tools=[Deletes().tool()],
    )
    session = Session(default_branch=made.branch)
    await everything(made.branch.run("tidy", tools=True))
    settled = {e.payload["alias"]: e.payload for e in session.bus.events("command.settled")}
    assert [settled[a]["reason"] for a in "ab"] == ["invalid", "unknown"]
    assert settled["c"]["name"] == "context.hide"
    requested = {
        e.payload["alias"]: e.payload["args"] for e in session.bus.events("command.requested")
    }
    assert requested["b"] == {"x": 1} and requested.keys() == settled.keys()


@pytest.mark.parametrize(
    ("function", "arguments", "reason"),
    [
        ("delete", {}, "invalid"),
        ("nothing", {"x": 1}, "unknown"),
        ("", {}, "invalid"),
        ("delete", Unreadable(), "invalid"),
        (["delete"], {}, "invalid"),
    ],
)
async def test_a_call_that_goes_to_no_tool_is_told_once(function, arguments, reason):
    deletes = Deletes()
    session = Session(default_branch=Branch(tools=[deletes.tool()]))
    branch = session.default_branch

    asked = {"function": function, "arguments": arguments}
    await branch.act(asked, suppress_errors=True)
    requested, settled = session.bus.events("command.")
    name = function if isinstance(function, str) else ""
    call = {"branch": str(branch.id), "run": None, "name": name, "alias": name or "call"}
    args = arguments if isinstance(arguments, dict) else {}
    assert requested.payload == {**call, "args": args}
    ended = {"ok": False, "reason": reason, "execution": "not executed"}
    assert settled.payload == {**call, **ended}
    assert deletes.gone == []


async def test_a_tool_of_a_plugin_is_known_by_its_name(monkeypatch):
    session, deletes = Session(), Deletes()
    manager = session.default_branch._action_manager
    tool = Tool(func_callable=deletes.tool())
    monkeypatch.setattr(manager, "_resolve_plugin_tool", lambda name: tool)
    await session.default_branch.act({"function": "delete", "arguments": {}}, suppress_errors=True)
    assert [e.payload["reason"] for e in session.bus.events("command.settled")] == ["invalid"]


@pytest.mark.parametrize("reason", ["cancelled", "failed"])
async def test_a_call_that_ends_before_the_actor_has_it_is_told_once(monkeypatch, reason):
    deletes = Deletes()
    session = Session(default_branch=Branch(tools=[deletes.tool()]))
    branch = session.default_branch
    late = reason == "cancelled"

    async def waits(calling):
        await asyncio.sleep(60)

    def breaks(tool):
        raise TypeError("no such tool")

    if late:
        monkeypatch.setattr(branch._action_manager, "_call", waits)
    else:
        monkeypatch.setattr(branch._action_manager, "command", breaks)
    with pytest.raises(TimeoutError if late else TypeError):
        async with asyncio.timeout(0.05 if late else None):
            await branch.act(request(), suppress_errors=False)
    requested, settled = session.bus.events("command.")
    assert requested.payload["args"] == {"path": "notes.txt"}
    assert (settled.payload["reason"], settled.payload["execution"]) == (reason, "not executed")
    assert deletes.gone == []


@pytest.mark.parametrize("way", ["close", "cancel"])
async def test_a_call_the_program_did_not_wait_for_is_told_once(way):
    deletes = Deletes()
    made = New('<lact a>delete(path="notes.txt")</lact>', "Done.", tools=[deletes.tool()])
    session = Session(default_branch=made.branch)
    async with aclosing(made.branch.run("tidy", tools=True)) as stream:
        async for message in stream:
            if isinstance(message, ActionRequest):
                if way == "close":
                    break
                made.branch.control(LoopDirective.CANCEL)
    requested, settled = session.bus.events("command.")
    assert requested.payload["args"] == {"path": "notes.txt"}
    assert (settled.payload["reason"], settled.payload["execution"]) == (
        "cancelled",
        "not executed",
    )
    assert deletes.gone == []


async def test_a_call_whose_request_cannot_be_kept_is_told_as_failed(monkeypatch):
    deletes = Deletes()
    made = New('<lact a>delete(path="notes.txt")</lact>', "Done.", tools=[deletes.tool()])
    session = Session(default_branch=made.branch)
    keep = Messages.add

    def breaks(self, message):
        if isinstance(message, ActionRequest):
            raise OSError("no room")
        return keep(self, message)

    monkeypatch.setattr(Messages, "add", breaks)
    with suppress(Exception):
        async for _ in made.branch.run("tidy", tools=True):
            pass
    requested, settled = session.bus.events("command.")
    assert requested.payload["args"] == {"path": "notes.txt"}
    assert (settled.payload["reason"], settled.payload["execution"]) == ("failed", "not executed")
    assert deletes.gone == []


@pytest.mark.parametrize("effect", ["write", "read"])
async def test_the_calls_after_an_error_that_ends_the_run_are_told_as_failed(monkeypatch, effect):
    class Look(BaseModel):
        """Looks at a file."""

        path: str

    looked = []

    async def look(request, context):
        looked.append(request.path)

    name = spec_name(Look)
    asked = "".join(f'<lact {a}>{name}(path="{a}.txt")</lact>' for a in "abc")
    made = New(asked, "Done.", tools=[Handler(Look, look, effect=effect)])
    session = Session(default_branch=made.branch)
    keep = Messages.add

    def breaks(self, message):
        if isinstance(message, ActionRequest):
            raise OSError("no room")
        return keep(self, message)

    monkeypatch.setattr(Messages, "add", breaks)
    with pytest.raises(OSError, match="no room"):
        async for _ in made.branch.run("look", tools=True):
            pass
    settled = [e.payload for e in session.bus.events("command.settled")]
    assert [(e["reason"], e["execution"]) for e in settled] == [("failed", "not executed")] * 3
    assert looked == []


# --- of a flow -----------------------------------------------------------------------------------


async def flows():
    """Sessions whose flows did all that can happen to an operation."""
    session, runs = Session(default_branch=Branch(chat_model=echo)), {}
    waiting = asyncio.Event()

    @session.operation()
    async def more(**_):
        return SpawnRequest(instruction="more", operation="communicate", assignee="me")

    @session.operation()
    async def stuck(**_):
        return EscalationRequest(reason="too hard", context={"route": "give_up"})

    @session.operation()
    async def breaks(**_):
        raise ValueError("no")

    @session.operation()
    async def pauses(**_):
        runs["executor"].pause()

    @session.on("flow.operation.paused")
    async def resume(event):
        runs["executor"].resume()

    @session.operation()
    async def waits(**_):
        waiting.set()
        await asyncio.sleep(60)

    def build(asked, emitter):
        given = {"instruction": asked.instruction}
        added = create_operation(asked.operation, parameters=given)
        added.metadata["assignee"] = asked.assignee
        return added

    both = graph(a=calls("more"), b=calls("stuck"))
    await session.flow(both, reactive=True, node_builder=build)
    await session.flow(
        graph(a=calls("breaks"), b=asks("b", "a")), needs_all_success=True, parallel=False
    )
    await session.flow(graph(a=calls("pauses"), b=asks("b", "a")), executor_ref=runs)
    cancelled = asyncio.create_task(session.flow(graph(a=calls("waits"))))
    await waiting.wait()
    cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    return session


async def test_a_flow_tells_of_each_operation_on_its_branch():
    session = Session(default_branch=Branch(chat_model=echo))
    await session.flow(graph(one=asks("one"), two=asks("two", "one")))
    events = [e for e in session.bus.events("flow.operation.") if e.payload["name"] == "two"]
    assert [e.kind.rpartition(".")[2] for e in events] == ["queued", "started", "completed"]
    first = session.bus.events("flow.operation.queued")[0].payload
    assert all(e.payload["depends_on"] == [first["operation"]] for e in events)
    assert {e.payload["branch"] for e in events} <= {str(b.id) for b in session.branches}
    assert first["parent_id"] is None and first["elapsed"] == 0.0


async def test_what_a_flow_adds_and_escalates_says_so():
    session = await flows()
    (spawned,) = session.bus.events("flow.operation.spawned")
    parent = session.bus.events("flow.operation.queued")[0].payload["operation"]
    assert (spawned.payload["parent_id"], spawned.payload["instruction"]) == (parent, "more")
    assert (spawned.payload["assignee"], spawned.payload["independent"]) == ("me", False)
    (escalated,) = session.bus.events("flow.operation.escalated")
    assert (escalated.payload["reason"], escalated.payload["route"]) == ("too hard", "give_up")
    assert escalated.payload["escalation_request"].reason == "too hard"


@pytest.mark.parametrize("streamed", [False, True])
async def test_a_flow_returns_once_the_handlers_are_done(streamed):
    session, done = Session(default_branch=Branch(chat_model=echo)), []
    branch = session.default_branch

    @session.on("flow.operation.completed")
    async def after(event):
        await asyncio.sleep(0.01)
        # the Branch is free by then, and a flow a handler starts does not wait for the handler
        done.append(await branch.chat("in a handler"))
        if len(done) == 1:
            await session.flow(graph(inner=asks("inner")))

    async def go():
        if not streamed:
            await session.flow(graph(one=asks("one")))
            return
        async with aclosing(session.flow_stream(graph(one=asks("one")))) as events:
            async for _ in events:
                pass

    await asyncio.wait_for(go(), 5)
    assert done == ["re: in a handler"] * 2 and not session.bus.errors


# --- the reference -------------------------------------------------------------------------------


def documented():
    """The kinds of the table, each with the fields of its payload."""
    rows = re.findall(r"^\| (`[a-z_.`, ]+`) \| (.*?) \|", REFERENCE.read_text(), re.MULTILINE)
    names = re.compile(r"`([a-z_.]+)`")
    return {kind: {*names.findall(has)} for row, has in rows for kind in names.findall(row)}


async def test_the_reference_names_the_kinds_lionagi_emits():
    emitted = {e.kind for e in (await flows()).bus.events("flow.")}
    for path in (Path(__file__).parents[2] / "lionagi").rglob("*.py"):
        emitted |= {*re.findall(r'bus\.emit\(\s*"([a-z_.]+)"', path.read_text())}
    assert documented().keys() == emitted


async def test_the_reference_names_the_fields_of_each_payload():
    session = await flows()
    made = New("<lact a>delete(path='x')</lact>", "Done.", tools=[Deletes().tool()])
    session.include_branches(made.branch)
    await everything(made.branch.run("tidy", tools=True))
    seen = {}
    for event in session.bus.log:
        seen.setdefault(event.kind, event.payload.keys() - {"branch"})
        assert event.payload.keys() - {"branch"} == seen[event.kind]
    table = documented()
    assert seen == {kind: table[kind] for kind in seen}
    assert table.keys() - seen.keys() == {"turn.retry", "inbox.queued", "inbox.answered"}


async def test_a_result_is_kept_as_the_hooks_left_it():
    store = Kept()
    branch = Branch(tools=[Deletes().tool()], store=store)
    branch.after(lambda run, call, arguments, result: Result(result.spec, True, value="---"))
    await branch.act(request())
    (entry,) = [e for e in await store.history(store.opened[0]) if e.kind is Kind.RESULT]
    assert entry.content.value == "---" and entry.meta["returned"]["value"] == "deleted notes.txt"


# the tools of a Branch and its hooks


async def test_a_call_runs_the_tool_it_was_matched_to_when_another_is_registered_meanwhile():
    started, go = asyncio.Event(), asyncio.Event()

    async def look(path: str) -> str:
        """Looks at a file."""
        started.set()
        await go.wait()
        return "old"

    def newer(path: str) -> str:
        """Looks at a file."""
        return "new"

    newer.__name__ = "look"
    branch = Branch(tools=[look])
    asked = {"function": "look", "arguments": {"path": "a"}}
    running = asyncio.create_task(branch.act(asked))
    await started.wait()
    branch.register_tools(newer, update=True)
    go.set()
    (first,) = await running
    (second,) = await branch.act(asked)
    assert (first.output, second.output) == ("old", "new")

    matched = branch._action_manager.match_tool(asked)  # the one registered now
    branch.register_tools(look, update=True)
    await branch._action_manager.invoke(matched)
    assert matched.response == "new"


async def test_arguments_that_are_not_valid_are_refused_before_any_hook_is_asked():
    asked = []

    def count(n: int) -> int:
        """Counts."""
        return n

    branch = Branch(tools=[count])
    session = Session(default_branch=branch)
    session.before(lambda run, call, arguments: asked.append("session"))
    branch.before(lambda run, call, arguments: asked.append("branch"))
    with pytest.raises(ActionGovernanceDeniedError):
        await branch.act({"function": "count", "arguments": {"n": "many"}}, suppress_errors=False)
    assert asked == []
    (answer,) = await branch.act({"function": "count", "arguments": {"n": 2}})
    assert asked == ["session", "branch"] and answer.output == 2


async def test_a_call_made_through_the_tools_of_a_branch_asks_the_sessions_hook():
    files = Deletes()
    branch = Branch(tools=[files.tool()])
    session = Session(default_branch=branch)
    session.before(lambda run, call, arguments: "no")
    calling = await branch._action_manager.invoke(
        {"function": "delete", "arguments": {"path": "a"}}
    )
    assert files.gone == [] and "refused: no" in str(calling.execution.error)
    session.befores.clear()
    calling = await branch._action_manager.invoke(
        {"function": "delete", "arguments": {"path": "a"}}
    )
    assert files.gone == ["a"] and calling.response == "deleted a"


@pytest.mark.parametrize("answer", [False, True, 0, ["no"]])
async def test_a_before_that_answers_what_it_does_not_know_refuses(answer):
    files = Deletes()
    branch = Branch(tools=[files.tool()])
    branch.before(lambda run, call, arguments: answer)
    with pytest.raises(ActionGovernanceDeniedError, match=f"returned {type(answer).__name__}"):
        await branch.act({"function": "delete", "arguments": {"path": "a"}}, suppress_errors=False)
    assert files.gone == []
    branch.actor.befores.clear()  # the branch that refused one call makes the next
    branch.before(lambda run, call, arguments: None)
    await branch.act({"function": "delete", "arguments": {"path": "a"}})
    assert files.gone == ["a"]
