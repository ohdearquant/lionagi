"""The tools of a Branch: what a call of one returns and records, who may refuse or change it, and the run it is
in (ADR-0159 D4)."""

import asyncio
import dataclasses
import json
import pkgutil
from types import SimpleNamespace
from typing import Annotated

import pytest
from pydantic import AfterValidator, BaseModel, Field

from lionagi.conversation import Branch, Session
from lionagi.conversation._chat import Admission, working
from lionagi.conversation._tools import RevalidationDeniedError
from lionagi.protocols.action.tool import ActionGovernanceDeniedError, Tool
from lionagi.protocols.messages import ActionRequest
from lionagi.runtime.actor import Handler
from lionagi.runtime.record import Kind
from lionagi.runtime.runstore import StoreError

from ._programs import Kept, New, came_of, command, echo, held, settle


def add(a: int, b: int = 2) -> int:
    """Adds."""
    return a + b


async def later(text: str) -> dict:
    """Says it after the others had their turn."""
    await asyncio.sleep(0)
    return {"said": text}


def broken(text: str) -> str:
    """Fails."""
    raise LookupError(f"no {text}")


def asks(name, **arguments):
    return {"function": name, "arguments": arguments}


def plain(got):
    return [r.model_dump() for r in got] if isinstance(got, list) else got


def a_branch(*tools, model=echo, **given):
    store = given.pop("store", None) or Kept()
    return Branch(chat_model=model, tools=list(tools), store=store, **given), store


async def called(branch, name, **arguments):
    """What the tool returned, or what it raised."""
    (answer,) = await branch.act(asks(name, **arguments), suppress_errors=False)
    return answer.output


async def results(store, run):
    return [e for e in await store.history(run) if e.kind is Kind.RESULT]


# --- what a call returns and records -------------------------------------------------------------


@pytest.mark.parametrize("later", [False, True])
async def test_a_tool_that_yields_runs_and_gives_all_that_it_yielded(later):
    ran = []

    def lines(n: int):
        """Some lines."""
        for i in range(n):
            yield f"line {i}"
        ran.append(n)

    async def lines_later(n: int):
        """Some lines."""
        for line in lines(n):
            await asyncio.sleep(0)
            yield line

    tool = lines_later if later else lines
    branch, _ = a_branch(tool)
    assert await called(branch, tool.__name__, n=2) == ["line 0", "line 1"]
    assert ran == [2]


async def test_a_tool_that_raises_after_it_yielded_has_failed():
    def halfway(n: int):
        """Fails after the first."""
        yield n
        raise LookupError("no more")

    branch, _ = a_branch(halfway)
    with pytest.raises(LookupError, match="no more"):
        await called(branch, "halfway", n=1)


@pytest.mark.parametrize(
    "asked, outputs",
    [
        (asks("add", a=1), [3]),
        (ActionRequest(content=asks("add", a=1, b=5)), [6]),
        ([asks("later", text="x"), asks("add", a=1)], [{"said": "x"}, 3]),
        pytest.param(
            [asks("nobody"), asks("add", a=2)],
            [{"error": "Function nobody is not registered."}, 4],
            id="asked5-outputs5",
        ),
        pytest.param(
            asks(None, a=1), [{"error": "the call names no function"}], id="asked6-outputs6"
        ),
        pytest.param([], [], id="asked7-outputs7"),
    ],
)
@pytest.mark.parametrize("strategy", ["concurrent", "sequential"])
async def test_a_call_returns_its_output_and_keeps_its_request_beside_its_result(
    asked, outputs, strategy
):
    branch, _ = a_branch(add, later, broken)
    got = plain(await branch.act(asked, strategy=strategy))
    messages = list(branch.messages)
    for request, response in zip(messages[::2], messages[1::2], strict=True):
        assert request.content.action_response_id == str(response.id)
    assert len(got) == len(outputs) == len(messages) // 2
    for said, output in zip(got, outputs, strict=True):
        if isinstance(output, dict) and "error" in output:
            assert output["error"] in said["output"]["error"]
        else:
            assert said["output"] == output


@pytest.mark.parametrize(
    ("asked", "why"),
    [
        (
            asks("broken", text="way"),
            "no way",
        ),  # 1.x returned None, as a tool that says nothing does
        (asks("add"), "invalid arguments: a: Field required"),
    ],
)
@pytest.mark.parametrize("strategy", ["concurrent", "sequential"])
async def test_a_call_that_fails_says_so_in_what_is_returned_and_recorded(asked, why, strategy):
    branch, _ = a_branch(add, broken)
    (said,) = await branch.act(asked, strategy=strategy)
    assert why in said.output["error"]
    assert why in branch.messages[-1].content.output["error"]


@pytest.mark.parametrize(
    "asked",
    [asks("broken", text="way"), asks("nobody"), [asks("add", a=1), asks("broken", text="x")]],
)
async def test_what_a_tool_raises_is_raised_when_that_is_asked_for(asked):
    async def ask(branch):
        branch.register_tools([add, later, broken])
        return plain(await branch.act(asked, strategy="sequential", suppress_errors=False))

    got, _, messages = await came_of(ask)
    assert got.startswith(("LookupError: no ", "ValueError: Function nobody"))


async def test_the_caller_gets_the_tools_own_object_and_the_run_a_copy():
    made = {"rows": [1]}

    def table() -> dict:
        """The table."""
        return made

    b, store = a_branch(table)
    got = await called(b, "table")
    assert got is made
    made["rows"].append(2)
    (entry,) = await results(store, store.opened[0])
    assert entry.content.value == {"rows": [1]}


class NoText:
    def __str__(self):
        raise RuntimeError("it has none")

    __repr__ = __str__


def deep():
    value = "leaf"
    for _ in range(50_000):
        value = [value]
    return value


@pytest.mark.parametrize("make, kept", [(NoText, "<NoText>"), (deep, None)])
@pytest.mark.usefixtures("no_collection")
async def test_a_result_the_run_cannot_hold_is_still_the_tools_result(make, kept):
    made = make()

    def odd() -> object:
        """Something else."""
        return made

    b, store = a_branch(odd)
    assert await called(b, "odd") is made
    assert await store.outcomes() == ["success"]
    (entry,) = await results(store, store.opened[0])
    if kept is None:
        assert entry.content.error.startswith("the result cannot be captured, RecursionError")
    else:
        assert entry.content.value == kept


# --- what a tool may be, and its arguments -------------------------------------------------------


async def test_a_tool_has_one_model_and_each_call_one_check(monkeypatch):
    made, checked = [], []
    for module in ("lionagi.handlers.function", "lionagi.operations.run"):
        create = pkgutil.resolve_name(f"{module}:create_model")

        def count(*given, _module=module, _create=create, **fields):
            made.append(_module.rpartition(".")[2])
            return _create(*given, **fields)

        monkeypatch.setattr(f"{module}.create_model", count)

    def double(a: Annotated[int, AfterValidator(lambda a: checked.append(a) or a)]) -> int:
        """Doubles."""
        return 2 * a

    turns = [answer for n in (1, 2, 3) for answer in (f"<lact a>double(a={n})</lact>", "Done.")]
    branch = New(*turns, tools=[double]).branch
    assert made == ["function"]
    for _ in range(3):
        async for _ in branch.run("Double it", tools=True):
            pass
    await branch.act(asks("double", a=4))
    assert checked == [1, 2, 3, 4]
    assert made == ["function", "run"]  # the second is what a run tells the model


async def test_the_words_of_a_schema_that_changed_are_told_in_the_next_run():
    made = New("Done.", "Done.", tools=[add])
    for said in ("Adds.", "Adds two numbers."):
        made.branch.tools["add"].tool_schema["function"]["description"] = said
        async for _ in made.branch.run("Add", tools=True):
            pass
        assert said in str(made.sent[-1])


async def test_arguments_are_given_as_the_function_declares_them():
    seen = []

    def note(count: int, tags: list[str] = ["none"], *, loud: bool = False) -> None:  # noqa: B006
        """Notes."""
        seen.append((count, tags, loud))

    b, _ = a_branch(note)
    await called(b, "note", count="3", tags=("a",))
    await called(b, "note", count=4, loud=True)
    assert seen == [(3, ["a"], False), (4, ["none"], True)]
    assert seen[1][1] is note.__defaults__[0]  # what is not given is the function's own default


@pytest.mark.parametrize(
    "arguments, why",
    [
        ({"a": "one"}, "invalid arguments: a: Input should be a valid integer"),
        ({"a": 1, "c": 3}, "invalid arguments: c: Extra inputs are not permitted"),
    ],
)
async def test_arguments_the_function_does_not_take_are_refused_before_it_runs(arguments, why):
    ran = []

    def add(a: int, b: int = 2) -> int:
        """Adds."""
        ran.append(a)

    b, store = a_branch(add)
    with pytest.raises(RevalidationDeniedError, match=why):
        await called(b, "add", **arguments)
    (answer,) = await b.act(asks("add", **arguments))
    assert why in answer.output["error"] and ran == []
    assert held(b) == ["ActionRequest", "ActionResponse"] * 2
    (entry,) = await results(store, store.opened[0])
    assert (entry.content.ok, entry.content.reason) == (False, "invalid")


class Sum(BaseModel):
    a: int


@pytest.mark.parametrize("options", [None, Sum])
async def test_arguments_changed_after_the_call_was_made_are_checked_when_it_runs(options):
    ran = []

    def add(a: int) -> int:
        """Adds."""
        ran.append(a)
        return a

    b, _ = a_branch(Tool(func_callable=add, request_options=options))
    call = b._action_manager.match_tool(asks("add", a=1))
    call.arguments["a"] = "one"
    done = await b._action_manager.invoke(call)
    assert "a: Input should be a valid integer" in str(done.execution.error)
    assert ran == [] and done.status.value == "failed"


class Point(BaseModel):
    """Where it is."""

    x: int
    y: int = 0


async def test_a_model_is_a_tool_that_returns_itself():
    b, _ = a_branch(Point)
    assert b.tools["Point"].tool_schema["function"]["description"] == "Where it is."
    assert await called(b, "Point", x="2") == Point(x=2)


class Line(BaseModel):
    """From where."""

    start: Point
    label: str = ""


class Look(BaseModel):
    """Looks for a text."""

    text: str = Field(description="What to look for.")


def look_nowhere(req, ctx):
    return "nothing"


async def test_a_handler_is_a_tool():
    def look(req, ctx):
        return f"{req.text} at {ctx.alias}"

    b, store = a_branch(Handler(Look, look))
    function = b.tools["look"].tool_schema["function"]
    assert function["description"] == "Looks for a text."
    assert function["parameters"]["properties"]["text"]["description"] == "What to look for."
    assert await called(b, "look", text="it") == "it at look"

    b, store = a_branch(Handler(Look, look, frozenset({"disk"})))
    with pytest.raises(ActionGovernanceDeniedError, match=r"look requires \['disk'\]"):
        await called(b, "look", text="it")


async def test_a_handler_may_be_among_the_tools_to_offer():
    b, _ = a_branch()
    handler = Handler(Look, look_nowhere)
    for _ in range(2):
        assert b._action_manager.offered([handler]) == [b.tools["look"]]
    with pytest.raises(ValueError, match="already registered"):
        b._action_manager.offered([Handler(Look, lambda req, ctx: "")])
    assert await called(b, "look", text="it") == "nothing"


async def test_an_answer_another_actor_owes_is_waited_for():
    other = Branch(chat_model=echo, store=Kept()).actor

    def ask(req, ctx):
        ctx.run.asked["h"] = (ctx.alias, asyncio.get_running_loop().create_future())
        ctx.run.asked["h"][1].set_result("the answer")
        return dataclasses.replace(other_handle, id="h")

    from lionagi.runtime.actor import Handle

    other_handle = Handle(*[None] * len(dataclasses.fields(Handle)))
    b, _ = a_branch(Handler(Look, ask))
    assert await called(b, "look", text="it") == "the answer" and other is not b.actor


async def test_a_tool_with_request_options_is_given_the_fields_that_were_set():
    def anything(**given):
        """Takes what it is given."""
        return given

    b, _ = a_branch(Tool(func_callable=anything, request_options=Point))
    assert await called(b, "anything", x="2") == {"x": 2}
    b, _ = a_branch(Tool(func_callable=anything, request_options=Line))
    assert await called(b, "anything", start={"x": "2"}) == {"start": {"x": 2}}


async def test_a_function_that_takes_a_model_is_given_one():
    def across(point: Point) -> int:
        """Says how far across."""
        return point.x

    b, _ = a_branch(across)
    assert await called(b, "across", point={"x": "2"}) == 2


@pytest.mark.parametrize("name", ["_hidden", "__", "run_more", "out", "context_hide"])
async def test_a_tool_may_have_the_name_of_a_command(name):
    def tool() -> str:
        """Returns."""
        return "the tool's"

    tool.__name__ = name
    b, store = a_branch(tool)
    assert await called(b, name) == "the tool's"
    [kept] = await results(store, store.opened[0])
    assert kept.content.spec == name and kept.alias == (name.lstrip("_") or "call")


def positional(a, /):
    """Takes one."""


def many(*a):
    """Takes many."""


def open_ended(**a):
    """Takes any."""


def unknown(a: "Nowhere"):  # noqa: F821
    """Takes what nobody declared."""


@pytest.mark.parametrize(
    "tool, why",
    [
        (positional, "positional: parameter 'a'"),
        (many, "many: parameter 'a'"),
        (open_ended, "open_ended: parameter 'a'"),
        (unknown, "Nowhere"),
        ({"server": {"command": "x"}}, "a tool of an MCP server"),
        (5, "a function, a pydantic model, a Tool or a Handler, not 5"),
        (None, "a Handler, not None"),
    ],
)
def test_a_tool_that_could_not_be_called_is_refused_as_it_is_registered(tool, why):
    b, _ = a_branch()
    with pytest.raises((TypeError, NameError), match=why):
        b.register_tools(tool)
    assert b.tools == {}


def other(a: str) -> str:
    """Says."""
    return f"another {a}"


other.__name__ = "add"


@pytest.mark.parametrize("operation", ["run", "operate", "ReAct"])
async def test_an_operation_offers_the_function_it_is_given_or_none(operation):
    b = Branch(chat_model=echo, tools=[add], store=Kept())
    more = {"actions": True} if operation == "operate" else {}
    asked = getattr(b, operation)(instruction="Add.", tools=[other], **more)
    with pytest.raises(ValueError, match="Tool add is already registered"):
        [m async for m in asked] if operation == "run" else await asked
    assert b.tools["add"].func_callable is add and not b.messages


class Alike:
    """A function object that is equal to every other."""

    def __init__(self, name: str) -> None:
        self.__name__ = name

    def __call__(self, a: str) -> str:
        return self.__name__

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Alike)

    __hash__ = None

    def read(self, a: str) -> str:
        return a


async def test_a_tool_that_only_equals_another_is_not_taken_for_it():
    one, two = Alike("one"), Alike("two")
    branch, _ = a_branch(one, one.read)
    offered = branch._action_manager.offered
    assert [t.function for t in offered([two, one, one.read])] == ["two", "one", "read"]
    with pytest.raises(ValueError, match="read is already registered"):
        offered(two.read)


async def test_a_tool_put_in_the_place_of_another_is_the_one_called():
    b, _ = a_branch(add)
    with pytest.raises(ValueError, match="already registered"):
        b.register_tools(other)
    assert await called(b, "add", a=1) == 3
    b.register_tools(other, update=True)
    assert await called(b, "add", a="x") == "another x"
    b.register_tools(Handler(Look, look_nowhere))
    b.register_tools(Handler(Look, lambda req, ctx: "there"), update=True)
    assert await called(b, "look", text="it") == "there"


async def test_the_tool_of_a_plugin_is_called_the_same_way(monkeypatch):
    b, store = a_branch()
    monkeypatch.setattr(
        type(b._action_manager), "_of_a_plugin", lambda self, name: Tool(func_callable=add)
    )
    assert await called(b, "add", a="1") == 3 and b.tools == {}
    assert len(await results(store, store.opened[0])) == 1
    b.register_tools(other)
    assert await called(b, "add", a="x") == "another x"
    b._action_manager.registry.pop("add")
    assert await called(b, "add", a="1") == 3


# --- who may refuse or change a call -------------------------------------------------------------


async def test_a_hook_before_the_call_may_change_or_refuse_it():
    b, store = a_branch(add)

    @b.actor.before
    def check(run, call, request):
        return {"a": request.a * 10} if request.a < 5 else "too many"

    assert await called(b, "add", a=1) == 12
    with pytest.raises(ActionGovernanceDeniedError, match="^refused: too many$"):
        await called(b, "add", a=5)
    (entry,) = await results(store, store.opened[0])
    assert entry.meta["request"] == {"a": 10, "b": 2}


async def test_a_hook_after_the_call_may_put_another_result_in_its_place():
    b, store = a_branch(later, broken)
    seen, other = [], {}

    @b.actor.after
    async def redact(run, call, request, result):
        seen.append(call.name)
        return dataclasses.replace(result, **other) if other else None

    made = await called(b, "later", text="x")  # one that only looks changes nothing
    with pytest.raises(LookupError, match="no key"):
        await called(b, "broken", text="key")
    other["value"] = {"said": "---"}
    given = await called(b, "later", text="x")
    assert given == {"said": "---"} != made
    given["said"] = "changed by who asked"  # its own: the run holds what the hook put there
    assert [e.content.value for e in await results(store, store.opened[-1])] == [{"said": "---"}]
    other["value"], other["error"] = None, "it failed"
    with pytest.raises(RuntimeError, match="^it failed$"):
        await called(b, "broken", text="key")
    assert seen == ["later", "broken"] * 2


async def test_a_clone_has_the_hooks_and_one_given_to_it_later_is_its_own():
    b, _ = a_branch(add)
    b.actor.before(lambda run, call, request: "too many" if request.a > 5 else None)
    b.actor.after(lambda run, call, request, result: dataclasses.replace(result, value="---"))
    session = Session(default_branch=b)
    for copy in (b.clone(), session.split(b), b.clone().clone()):
        with pytest.raises(ActionGovernanceDeniedError, match="^refused: too many$"):
            await called(copy, "add", a=6)
        assert await called(copy, "add", a=1) == "---"
        copy.actor.before(lambda run, call, request: "nothing")
    assert await called(b, "add", a=1) == "---"


# --- the run -------------------------------------------------------------------------------------


async def test_the_calls_asked_for_together_are_one_run_with_a_result_for_each():
    b, store = a_branch(add, broken)
    await b.act([asks("add", a=1), asks("add", a=2), asks("broken", text="way")])
    (run,) = store.opened
    row = await store.result(run)
    assert (row["profile"], row["outcome"]) == ("operation.act", "success")
    asked, *_ = await store.history(run)
    assert json.loads(asked.content)[0] == asks("add", a=1)
    entries = await results(store, run)
    assert sorted(e.alias.split("_")[0] for e in entries) == ["add", "add", "broken"]
    assert sorted(str(e.content.value) for e in entries) == ["3", "4", "None"]


async def test_a_run_says_which_call_was_asked_for():
    b, store = a_branch(add)
    await b.act(asks("add", a=1))
    await b.act(ActionRequest(content=asks("add", a=1)))
    await b._action_manager.invoke(asks("add", a=1))
    assert len(store.opened) == 3
    for run in store.opened:
        asked, *_ = await store.history(run)
        assert json.loads(asked.content) == [asks("add", a=1)]


async def test_a_turn_says_which_of_its_calls_failed():
    def broken() -> str:
        """Breaks."""
        raise ValueError("no such city")

    def odd() -> dict:
        """Returns what reads like an error."""
        return {"error": "none", "function": "another"}

    def more() -> dict:
        """Returns more than an error."""
        return {"error": "none", "function": "more", "at": 1}

    async def calls(*names, before=None):
        told = []
        model = New("\n".join(command(f"c{n}", name) for n, name in enumerate(names)))
        b = Branch(chat_model=model, tools=[broken, odd, more], on_turn=told.append)
        if before:
            b.before(before)
        await b.operate(instruction="one", actions=True)
        return {call.name: (call.result, call.error) for call in told[1].calls}

    got = await calls("broken", "odd", "more", "nowhere")
    assert got["broken"] == (None, "no such city") and got["odd"] == (odd(), None)
    assert got["more"] == (more(), None)
    assert got["nowhere"][0] is None and "nowhere" in got["nowhere"][1]
    refused = await calls("odd", before=lambda run, call, arguments: "not now")
    assert refused == {"odd": (None, "refused: not now")}


async def test_calls_run_together_or_one_after_the_other():
    met, running, most = asyncio.Barrier(2), 0, 0

    async def meet() -> str:
        """Waits for the other."""
        async with asyncio.timeout(5):
            await met.wait()
        return "met"

    async def alone() -> None:
        """Counts who is here."""
        nonlocal running, most
        running += 1
        most = max(most, running)
        await settle()
        running -= 1

    b, _ = a_branch(meet, alone)
    assert [r.output for r in await b.act([asks("meet")] * 2)] == ["met"] * 2
    await b.act([asks("alone")] * 3, strategy="sequential")
    assert most == 1


async def test_a_result_is_a_row_before_the_operation_goes_on():
    seen = []

    class Told(Kept):
        async def flush(self, run):
            seen.append([e.alias for e in run.record.of_kind(Kind.RESULT)])
            return await super().flush(run)

    b, _ = a_branch(add, later, store=Told())
    await b.act([asks("add", a=1), asks("later", text="x")], strategy="sequential")
    assert ["add"] in seen and seen.index(["add"]) < len(seen) - 1


async def test_a_call_the_store_did_not_take_is_not_told_as_one_that_failed():
    ran = []

    class Full(Kept):
        async def flush(self, run):
            if run.record.of_kind(Kind.RESULT):
                raise StoreError("the disk is full", "invalid")
            return await super().flush(run)

    def act(a: int) -> int:
        """Acts on the world."""
        ran.append(a)
        return a

    b, _ = a_branch(act, store=Full())
    with pytest.raises(StoreError, match="the disk is full"):
        await b.act(asks("act", a=1))
    assert ran == [1] and held(b) == []


async def test_a_call_that_is_cancelled_is_so_on_its_run():
    started, ended = asyncio.Event(), []

    async def wait() -> None:
        """Waits."""
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            ended.append(True)

    b, store = a_branch(wait, add)
    call = asyncio.create_task(b.act(asks("wait")))
    await started.wait()
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    assert ended == [True] and await store.outcomes() == ["cancelled"]
    assert await called(b, "add", a=1) == 3


async def test_a_tool_may_chat_on_the_branch_it_is_called_on():
    async def ask(text: str) -> str:
        """Asks the model."""
        return await b.chat(text)

    b, store = a_branch(ask)
    assert await called(b, "ask", text="why") == "re: why"
    run, chat = store.opened
    assert [(s["run_id"], s["name"]) for s in await store.steps(run)] == [(chat, "chat")]


async def test_an_operation_made_inside_a_chat_is_a_step_of_it_with_a_run_of_its_own():
    async def model(view):
        if len(store.opened) == 1:
            seen.append(await called(b, "add", a=1))
            seen.append(await b.parse('{"x": 1, "y": 0}', response_format=Point))
            seen.append(await called(b, "add", a=2))
        return "an answer"

    seen = []
    b, store = a_branch(add, model=model)
    assert await b.chat("one") == "an answer"
    chat, *inside = store.opened
    assert [seen[0], seen[1].x, seen[2]] == [3, 1, 4]
    names = ["operation.act", "operation.parse", "operation.act"]
    assert [(s["run_id"], s["idx"], s["name"]) for s in await store.steps(chat)] == [
        (run, i, name) for i, (run, name) in enumerate(zip(inside, names, strict=True))
    ]
    assert len(await results(store, inside[0])) == 1 and await results(store, chat) == []
    assert await b.chat("two") == "an answer"  # and the Branch is free again


async def test_a_chat_holds_its_branch_after_an_operation_made_inside_it():
    asked, free = [], asyncio.Event()

    async def model(view):
        asked.append(view[-1].content.splitlines()[0].removeprefix("Instruction: "))
        if asked == ["one"]:
            await b.act(asks("add", a=1))
            await free.wait()
        return "an answer"

    b, _ = a_branch(add, model=model)
    chats = [asyncio.create_task(b.chat(text)) for text in ("one", "two")]
    await settle()
    assert asked == ["one"]
    free.set()
    assert await asyncio.gather(*chats) == ["an answer"] * 2 and asked == ["one", "two"]


async def test_an_admission_made_inside_others_holds_the_branch_through_the_first():
    first = Admission(New().branch)
    first.run = "the chat's"
    with working(first, SimpleNamespace(id="an operation's")) as second:
        with working(second, SimpleNamespace(id="another's")) as third:
            assert (second.outer, third.outer) == (first, first)


async def test_a_chat_that_outlives_its_operation_calls_tools_on_a_run_of_their_own():
    left, got, ended = [], [], asyncio.Event()

    async def leave() -> str:
        """Leaves a chat behind."""
        left.append(asyncio.create_task(b.chat("late")))
        await settle()
        return "left"

    async def model(view):
        await ended.wait()
        got.append(await called(b, "add", a=1))
        return "an answer"

    b, store = a_branch(leave, add, model=model)
    assert await called(b, "leave") == "left"
    ended.set()
    assert await left[0] == "an answer" and got == [3]
    assert await store.outcomes() == ["success"] * 3
    assert [e.content.value for e in await results(store, store.opened[2])] == [3]


async def test_a_tool_called_by_a_task_left_behind_has_a_run_of_its_own():
    left = []

    async def leave() -> str:
        """Leaves a call behind."""
        left.append(asyncio.create_task(late()))
        return "left"

    async def late():
        await settle()
        return await called(b, "add", a=1)

    b, store = a_branch(leave, add)
    assert await called(b, "leave") == "left"
    assert await left[0] == 3 and len(store.opened) == 2


async def test_the_actor_of_a_branch_is_one():
    b = New("an answer").branch
    assert b.actor is b.actor
    heard = []
    b.actor.bus.subscribe("run.completed", lambda event: heard.append(event.payload["outcome"]))
    await b.chat("one")
    assert heard == ["Success"]


class _Row(BaseModel):
    name: str
    of: object = None


@pytest.mark.parametrize(
    ("value", "shown"),
    [
        (_Row(name="a"), '_Row {"name":"a","of":null}'),
        ([_Row(name="a")], 'list[1] [{"name": "a", "of": null}]'),
        ({"k": _Row(name="a")}, 'dict[1] {"k": {"name": "a", "of": null}}'),
        ({(1, 2): "v"}, 'dict[1] {"(1, 2)": "v"}'),
        # a field JSON cannot hold: the conversation ended with the serializer's error
        (_Row(name="a", of=int), "_Row \"name='a' of=<class 'int'>\""),
        (_Row(name="cut \ud83d"), '_Row {"name": "cut \ufffd", "of": null}'),
    ],
)
async def test_what_a_tool_returned_is_shown_as_json_whatever_it_holds(value, shown):
    def look() -> object:
        """Looks."""
        return value

    seen = []

    def model(messages):
        seen.append(messages[-1].content)
        return "<lact a>look()</lact>" if len(seen) == 1 else "done"

    branch = Branch(chat_model=model, tools=[look])
    assert [m async for m in branch.run("Look.", tools=True)][-1].response == "done"
    assert f"look): {shown}\n" in seen[1]
