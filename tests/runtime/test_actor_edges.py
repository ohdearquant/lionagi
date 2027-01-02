"""The paths of the actor a run takes less often: notes kept per profile, a handler's Context, a handler
registered as a plain callable, profiles refused before a run starts, backends and gates that do not
await, a conversation whose commands all landed, OUT{} forms that do not assemble, delegation whose ask
has ended or was cancelled, the fold stopping at half its budget, and a command task that leaves by a
door the loop does not watch."""

import asyncio
import dataclasses
import gc
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import BaseModel, Field

from lionagi.runtime import (
    Actor,
    Exhausted,
    Handle,
    Inbound,
    Kind,
    Profile,
    ProfileError,
    Record,
    Result,
    RunRequest,
    Stopped,
    Success,
)
from lionagi.runtime import actor as runtime
from lionagi.runtime.runstore import InMemoryRunStore, StoreError
from tests.runtime.stores import store as fresh_store
from tests.runtime.test_actor import (
    Answer,
    Ask,
    Done,
    Echo,
    Tally,
    _big_actor,
    _echo_actor,
    scripted,
)

pytestmark = pytest.mark.usefixtures("each_store")


class Boom(BaseModel):
    why: str


class Peek(BaseModel):
    name: str


class Stamp(BaseModel):
    text: str


class Join(BaseModel):
    parts: list[str]


class MakeTally(BaseModel):
    n: int = 3


class Loose(BaseModel):
    value: Any


class Letter(BaseModel):
    title: str
    body: str = ""
    signed: bool = Field(default=False, alias="isSigned")


class Halter(BaseModel):
    pass


class Pairs(BaseModel):
    pass


class Find(BaseModel):
    text: str


class Cut(BaseModel):
    target: str


class Halt(BaseException):
    pass


def results(run) -> dict:
    return {e.alias: e.content for e in run.record if e.kind is Kind.RESULT}


def notices(run) -> list[str]:
    return [e.content for e in run.record if e.kind is Kind.SYSTEM]


def once(actor: Actor, profile: Profile, *turns: str, **request):
    request.setdefault("inputs", ("go",))
    request.setdefault("max_turns", len(turns))
    return asyncio.run(actor.run(profile, RunRequest(**request), scripted(*turns)))


def test_a_handler_reads_a_value_and_emits_an_event_through_its_context(store):
    actor = Actor("edge-context", store=store)

    @actor.handler(Peek)
    async def peek(req: Peek, ctx):
        value = ctx.get(req.name)
        ctx.emit("peek.read", name=req.name)
        return value

    run = once(actor, Profile("p"), '<lvar v>seen</lvar><lact p1>peek(name="v")</lact>')
    assert run.resolve("p1") == "seen"
    (event,) = [e for e in actor.bus.log if e.kind == "peek.read"]
    assert event.payload == {"run": run.id, "alias": "p1", "name": "v"}


def test_register_takes_a_callable_carrying_its_spec_and_requires_and_refuses_anything_else(store):
    class Stamper:
        spec = Stamp
        requires = ("write",)

        def __call__(self, req: Stamp, ctx) -> str:
            return f"stamped {req.text}"

    class Inert:
        spec = Stamp

    class Loud:
        spec = dict

        def __call__(self, req, ctx) -> str:
            return "never"

    actor = Actor("edge-register", privileges=("write",), store=store)
    handler = actor.register(Stamper())
    assert handler.name == "stamp" and handler.requires == frozenset({"write"})
    turn = '<lact s1>stamp(text="x")</lact>'
    writer = once(actor, Profile("w", privileges=frozenset({"write"})), turn)
    assert results(writer)["s1"] == Result("stamp", True, value="stamped x")
    reader = once(actor, Profile("r"), turn)
    assert results(reader)["s1"] == Result(
        "stamp", False, error="stamp requires ['write']", reason="privilege"
    )
    for bad in (object(), Inert(), Loud()):
        with pytest.raises(
            TypeError, match=r"register\(\) takes a Handler or an object with a \.spec"
        ):
            actor.register(bad)


def test_a_profile_asking_beyond_its_actor_is_refused_before_the_run_starts():
    actor = _echo_actor("edge-check")
    called: list[int] = []

    def backend(messages) -> str:
        called.append(1)
        return "never"

    with pytest.raises(
        ProfileError, match=r"^p names specs this actor has no handler for: \['nope'\]$"
    ):
        asyncio.run(
            actor.run(Profile("p", specs=frozenset({"echo", "nope"})), RunRequest(), backend)
        )
    with pytest.raises(ProfileError, match=r"^p asks privileges beyond this actor: \['root'\]$"):
        asyncio.run(actor.run(Profile("p", privileges=frozenset({"root"})), RunRequest(), backend))
    assert called == [] and actor.bus.log == []


def test_a_backend_that_returns_its_text_directly_is_not_awaited(store):
    def backend(messages) -> str:
        return 'OUT{answer: "sync"}'

    run = asyncio.run(
        Actor("edge-sync", store=store).run(
            Profile("p"), RunRequest(inputs=("go",), max_turns=1), backend
        )
    )
    assert run.outcome == Success({"answer": "sync"})


def test_a_backend_that_hands_back_something_other_than_text_aborts_the_run(store):
    # lion1 ADR-0009/C1 has the backend hand back text; anything else is an abort with the outcome unset
    actor = Actor("edge-not-text", store=store)
    live = []

    def backend(messages):
        live.extend(actor.runs.values())
        return None

    with pytest.raises(TypeError):
        asyncio.run(actor.run(Profile("p"), RunRequest(inputs=("go",), max_turns=2), backend))
    (run,) = live
    assert run.outcome is None and actor.runs == {}
    assert run.record.latest(Kind.TEXT).content is None
    assert "run.completed" not in [e.kind for e in actor.bus.log]


def test_with_reply_on_commands_a_turn_whose_commands_all_landed_is_the_reply_and_a_failed_one_is_not():
    actor = _echo_actor("edge-reply-on-commands")

    @actor.handler(Boom)
    async def boom(req: Boom, ctx) -> str:
        raise RuntimeError(req.why)

    asked: list[int] = []
    mail = iter(["second", "third"])

    async def wait(run) -> bool:
        asked.append(run.turn)
        text = next(mail, None)
        if text is None:
            return False
        run.record.append(Kind.INPUT, text)
        return True

    run = once(
        actor,
        Profile("p"),
        '<lact a1>echo(text="one")</lact>',
        '<lact b1>boom(why="disk full")</lact>',  # failed: the model gets one more turn to read it
        "the disk is full",
        "bye",
        inputs=("first",),
        max_turns=5,
        wait=wait,
        reply_on_commands=True,
    )
    assert asked == [2, 4, 5]
    assert run.outcome == Stopped(5) and run.turn == 4
    # the false wait ends the run before a notification: the reply is the record's last entry before
    # the closure the outcome writes (ADR-0153/C1)
    *body, closure = run.record.entries
    assert closure.kind is Kind.SYSTEM and closure.content.startswith("<system closure")
    assert body[-1].kind is Kind.TEXT and run.record.latest(Kind.TEXT).content == "bye"
    assert [e.kind for e in body].count(Kind.SYSTEM) == 4


def test_an_awaitable_accept_gate_and_an_awaitable_after_hook_are_awaited():
    actor = _echo_actor("edge-awaited")
    judged: list[str] = []

    async def accept(run, output) -> str | None:
        judged.append(output["done"].summary)
        return "not yet" if len(judged) == 1 else None

    @actor.after
    async def shout(run, la, req, result):
        return Result(result.spec, True, value=result.value.upper()) if result.ok else None

    run = once(
        actor,
        Profile("p"),
        '<lact a1>echo(text="hi")</lact>OUT{done: {summary: "first", files: []}}',
        'OUT{done: {summary: "second", files: []}}',
        emits=(Done,),
        accept=accept,
    )
    assert results(run)["a1"] == Result("echo", True, value="HI")
    assert judged == ["first", "second"] and run.output["done"].summary == "second"
    assert "OUT{} refused: not yet" in notices(run)[1]


@pytest.mark.parametrize(
    "reasons, told",
    [
        (["not yet", "not yet"], "(the same error 2 turns running): OUT{} refused: not yet"),
        (["not yet", "still not"], "could not be read: OUT{} refused: still not"),
    ],
)
def test_the_same_refusal_on_consecutive_turns_is_told_with_its_count(reasons, told):
    judged = iter([*reasons, None])
    finish = 'OUT{done: {summary: "s", files: []}}'
    run = once(
        _echo_actor("edge-refused-twice"),
        Profile("p"),
        finish,
        finish,
        finish,
        emits=(Done,),
        accept=lambda run, output: next(judged),
    )
    assert "turns running" not in notices(run)[1] and "OUT{} refused: not yet" in notices(run)[1]
    assert told in notices(run)[2]
    assert isinstance(run.outcome, Success) and run.retry_error is None and run.same_errors == 0


def test_an_alias_the_runtime_would_generate_may_recur_in_a_later_turn():
    actor = _echo_actor("edge-auto-alias")
    run = once(
        actor,
        Profile("p"),
        '<lact auto_1>echo(text="a")</lact>',
        '<lact auto_1>echo(text="b")</lact>',
        "x",
    )
    assert [(alias, r.value) for alias, r in results(run).items()] == [
        ("auto_1", "a"),
        ("auto_1_6", "b"),
    ]
    assert "not executed" not in notices(run)[2]
    chosen = ('<lact a1>echo(text="a")</lact>', '<lact a1>echo(text="b")</lact>', "x")
    user = once(_echo_actor("edge-own-alias"), Profile("p"), *chosen)
    assert list(results(user)) == ["a1"]  # an alias the model chose is held to uniqueness


def test_a_generated_alias_a_value_holds_runs_under_a_free_suffix():
    actor = _echo_actor("edge-auto-value")
    run = once(
        actor,
        Profile("p"),
        "<lvar auto_1>kept</lvar>",
        '<lvar auto_1_5>also kept</lvar><lact auto_1>echo(text="b")</lact>',
        "x",
    )
    assert [(alias, r.value) for alias, r in results(run).items()] == [("auto_1_6", "b")]
    assert run.values["auto_1"][1] == "kept" and run.values["auto_1_5"][1] == "also kept"
    assert "already names" not in notices(run)[2]
    chosen = ("<lvar a1>kept</lvar>", '<lact a1>echo(text="b")</lact>', "x")
    user = once(_echo_actor("edge-own-value"), Profile("p"), *chosen)
    assert results(user) == {} and "alias 'a1' already names a value" in notices(user)[2]


def test_an_unknown_command_and_a_pointer_to_nothing_settle_without_their_handler():
    actor = _echo_actor("edge-refusals")
    run = once(
        actor,
        Profile("p", specs=frozenset({"echo"})),
        "<lact a1>nope(x=1)</lact><lact a2>note.list()</lact><lact a3>echo(text=*ghost)</lact>",
        "x",
    )
    r = results(run)
    assert r["a1"] == Result("nope", False, error="unknown command 'nope'", reason="unknown")
    # the actor has note.list; the profile's subset does not, so the model has no such command
    assert r["a2"] == Result(
        "note.list", False, error="unknown command 'note.list'", reason="unknown"
    )
    assert r["a3"] == Result("echo", False, error="pointer *ghost names nothing", reason="invalid")


def test_a_pointer_inside_a_tuple_argument_is_resolved(store):
    actor = Actor("edge-tuple", store=store)

    @actor.handler(Join)
    def join(req: Join, ctx) -> str:
        return "-".join(req.parts)

    run = once(actor, Profile("p"), '<lvar a>A</lvar><lact j>join(parts=(*a, "x"))</lact>')
    assert run.resolve("j") == "A-x"


TITLE, BODY = "<lvar letter.title t>A</lvar>", "<lvar letter.body b>the body</lvar>"
SIGNED = "<lvar letter.isSigned s>true</lvar>"


def _letter(*turns, emits=(Letter,)):
    actor = _echo_actor("edge-letter")

    @actor.handler(Boom)
    def boom(req: Boom, ctx):
        raise ValueError(req.why)

    return once(actor, Profile("p"), *turns, emits=emits)


@pytest.mark.parametrize(
    "turn, told",
    [
        (f"{TITLE}{BODY}OUT{{letter: [t]}}", "a value for letter.body, and the output has none"),
        (BODY + 'OUT{letter: {title: "A"}}', "a value for letter.body, and the output has none"),
        (f"{TITLE}<lvar letter.body b>the body\nOUT{{letter: [t]}}", "a value for letter.body"),
        (
            f"{TITLE}<lvar letter.body t>the body</lvar>OUT{{letter: [t]}}",
            "a value for letter.body",
        ),
        (f"{TITLE}{SIGNED}OUT{{letter: [t]}}", "a value for letter.isSigned"),
        (f"{TITLE}<lvar letter.signed s>true</lvar>OUT{{letter: [t]}}", "for letter.isSigned"),
        (f"{TITLE}<lvar b>the body</lvar>OUT{{letter: [t, b]}}", "'b' is for no field"),
        (TITLE + '<lact e>echo(text="the body")</lact>OUT{letter: [t, e]}', "'e' is for no field"),
        (
            f"{TITLE}<lvar letter.title u>B</lvar>OUT{{letter: [t, u]}}",
            "'t' and 'u' are both for title",
        ),
        (
            TITLE + '<lact letter.body e>boom(why="no")</lact>OUT{letter: [t, e]}',
            "'e' did not succeed",
        ),
        ('<lact e>boom(why="no")</lact>OUT{letter: {title: "A", body: *e}}', "'e' did not succeed"),
        (
            f'{TITLE}{BODY}{SIGNED}<lact e>boom(why="no")</lact>OUT{{letter: [t, b, s, e]}}',
            "'e' did not succeed: ValueError: no",
        ),
    ],
)
def test_a_value_that_an_output_would_lose_is_told(turn, told):
    finish = f"{BODY}OUT{{letter: {{title: 'A', body: *b}}}}"
    run = _letter(turn, finish)
    assert told in notices(run)[1]
    assert run.turn == 2 and run.output["letter"] == Letter(title="A", body="the body")


def test_a_value_for_an_output_that_is_not_there_is_told():
    class Note(BaseModel):
        text: str = ""

    note = "<lvar note.text n>N</lvar>"
    run = _letter(
        f"{TITLE}{note}OUT{{letter: [t]}}", "OUT{letter: [t], note: [n]}", emits=(Letter, Note)
    )
    assert "a value for note.text, and the output has none" in notices(run)[1]
    assert run.output == {"letter": Letter(title="A"), "note": Note(text="N")}


@pytest.mark.parametrize(
    "turn",
    [
        f"{TITLE}OUT{{letter: [t]}}",
        f"{TITLE}OUT{{letter: [t, t]}}",
        f"{TITLE}<lvar letter.title t>B</lvar>OUT{{letter: [t]}}",  # a second use of an alias for one field
        f"{TITLE}<lvar draft>a note to myself</lvar>OUT{{letter: [t]}}",
        TITLE
        + '<lact e>boom(why="no")</lact>OUT{letter: [t]}',  # it waits for no command it does not name
    ],
)
def test_what_an_output_does_not_need_keeps_it_from_nothing(turn):
    run = _letter(turn)
    assert run.output["letter"] == Letter(title="A")


def test_a_command_beside_all_the_fields_is_waited_for_and_no_part_of_the_output():
    run = _letter(f'{TITLE}{BODY}{SIGNED}<lact e>echo(text="x")</lact>OUT{{letter: [t, b, s, e]}}')
    assert run.output["letter"] == Letter(title="A", body="the body", isSigned=True)
    assert results(run)["e"].ok


def test_an_error_after_a_turn_closes_no_call_a_second_time():
    class Counts(InMemoryRunStore):
        closed: list = []

        async def call_close(self, run, call, **how):
            self.closed.append(how["status"])
            return await super().call_close(run, call, **how)

    def read(text):
        raise KeyError("a fault of the reader")

    actor = _echo_actor("edge-closed")
    actor.store = store = Counts()
    with pytest.raises(KeyError):
        once(actor, Profile("p"), "<lvar v>echo(1)</lvar>", emits=(Letter,), read=read)
    assert store.closed == ["ok"]


def test_an_out_that_does_not_assemble_is_a_retry_that_names_what_is_wrong(store):
    turns_and_errors = [
        (
            'OUT{done: "just text"}',
            "OUT{done: ...}: done has several fields; give a dict literal or aliases",
        ),
        ('OUT{done: {summary: "s"}}', "OUT{done: ...}: files: Field required"),
        ("OUT{done: [ghost]}", "OUT{done: ...}: 'ghost' was never declared"),
        (
            "<lvar a>x</lvar><lvar b>y</lvar><lvar c>z</lvar>OUT{done: [a, b, c]}",
            "OUT{done: ...}: give one alias holding the whole value, or one per field as "
            "<lvar done.field alias>",
        ),
        (
            "<lvar done.summary s>only the summary</lvar>OUT{done: [s]}",
            "OUT{done: ...}: files: Field required",
        ),
        (
            "<lvar w>plain words</lvar>OUT{done: [w]}",
            "done has fields ['summary', 'files']: give one <lvar done.<field> alias> per field and "
            "OUT{done: [the aliases]}, or one alias holding a JSON object",
        ),
    ]
    finish = '<lvar j>{"summary": "s", "files": ["a.py"]}</lvar>OUT{done: [j]}'  # one alias, a JSON object
    run = once(
        Actor("edge-out-errors", store=store),
        Profile("p"),
        *(t for t, _ in turns_and_errors),
        finish,
        emits=(Done,),
    )
    assert run.outcome == Success({"done": Done(summary="s", files=["a.py"])})
    told = notices(run)
    for i, (_, error) in enumerate(turns_and_errors, start=1):
        assert f"your last turn could not be read: {error}" in told[i], (i, told[i])

    two = once(
        Actor("edge-out-missing", store=store),
        Profile("p"),
        'OUT{done: {summary: "s", files: []}}',
        'OUT{done: {summary: "s", files: []}, echo: {text: "e"}}',
        emits=(Done, Echo),
    )
    assert "your last turn could not be read: OUT{...} must fill: ['echo']" in notices(two)[1]
    assert isinstance(two.outcome, Success) and two.output["echo"] == Echo(text="e")


def test_a_result_that_already_is_the_output_fills_it_as_it_is(store):
    actor = Actor("edge-whole-model", store=store)
    made: list[Tally] = []

    @actor.handler(MakeTally)
    def make_tally(req: MakeTally, ctx) -> Tally:
        made.append(Tally(value=req.n))
        return made[-1]

    run = once(
        actor, Profile("p"), "<lact a>make_tally()</lact>", "OUT{tally: [a]}", emits=(Tally,)
    )
    assert (
        run.output["tally"] is run.resolve("a") == made[0]
    )  # the RESULT holds a capture (ADR-0154/C1)


@pytest.mark.parametrize(
    "text, expected",
    [("[1, 2]", [1, 2]), ("(1, 2)", (1, 2)), ("just words", "just words")],
)
def test_a_field_typed_any_reads_its_text_as_a_literal_when_it_is_one(text, expected, store):
    turn = f"<lvar loose.value v>{text}</lvar>OUT{{loose: [v]}}"
    run = once(Actor("edge-any", store=store), Profile("p"), turn, emits=(Loose,))
    value = run.output["loose"].value
    assert value == expected and type(value) is type(expected)


def test_a_spec_rebuilt_with_a_text_field_keeps_the_text_it_read_as_a_list_before(store):
    class Shape(BaseModel):
        value: list[int]

    turn = "<lvar shape.value v>[1]</lvar>OUT{shape: [v]}"
    run = once(Actor("edge-rebuilt", store=store), Profile("p"), turn, emits=(Shape,))
    assert run.output["shape"].value == [1]  # a field that cannot take text reads it as a literal
    Shape.model_fields["value"].annotation = str
    Shape.model_rebuild(force=True)  # the same class, its field now text
    run = once(Actor("edge-rebuilt", store=store), Profile("p"), turn, emits=(Shape,))
    assert isinstance(run.outcome, Success) and run.output["shape"].value == "[1]"


def test_a_command_pointing_into_a_circle_it_is_not_part_of_waits_and_is_not_blamed_for_it():
    actor = _echo_actor("edge-circle-bystander")
    turn = "<lact z>echo(text=*x)</lact><lact x>echo(text=*y)</lact><lact y>echo(text=*x)</lact>"
    run = asyncio.run(
        asyncio.wait_for(actor.run(Profile("p"), RunRequest(max_turns=1), scripted(turn)), 5)
    )
    r = results(run)
    assert list(r) == ["x", "y", "z"]  # z waited for x, although it was dispatched first
    assert r["x"].error == (
        "*y waits on x: a circle of pointers never settles, and a command that writes or reads waits for "
        "earlier commands of its turn"
    )
    assert r["z"].reason == "invalid" and "circle" not in r["z"].error


def test_the_fold_stops_hiding_once_the_view_is_back_under_half_its_budget():
    actor = _big_actor("edge-fold-half")
    run = once(
        actor,
        Profile("p"),
        "<lact a1>big(n=4000)</lact><lact a2>big(n=40)</lact>",
        "<lact a3>big()</lact>",
        "done",
        view_budget=1200,
    )
    (folded,) = [e for e in run.record if e.kind is Kind.SYSTEM and "folded:" in e.content]
    a1 = run.record.get("a1")
    assert f"1 older entries ({a1.name} to {a1.name}, ~" in folded.content
    assert folded.meta["directive"].refs == (a1.name,)
    view = actor._fold(run)
    assert [v.entry.alias for v in view if v.hidden] == ["a1"]  # a2 was old too, and stays


@pytest.mark.parametrize("budget, shown", [(190, "/3m10s "), (3700, "/1h01m ")])
def test_the_header_shows_a_time_budget_in_minutes_or_hours(budget, shown, store):
    run = once(Actor("edge-clock", store=store), Profile("p"), "x", time_budget=budget)
    header = notices(run)[0].splitlines()[0]
    assert shown in header and run.outcome == Exhausted(1)


def test_a_result_json_cannot_carry_is_shown_as_its_row_keeps_it():
    store = fresh_store()
    actor = Actor("edge-repr", store=store)

    @actor.handler(Pairs)
    def pairs(req: Pairs, ctx) -> dict:
        return {(1, 2): "x"}

    run = once(actor, Profile("p"), "<lact a1>pairs()</lact>", "x")
    assert '  a1 (_r3, pairs): dict[1] {"(1, 2)": "x"}' in notices(run)[1]
    # its row is written, the key JSON cannot hold as its str, and the run went on to its end
    (row,) = [e for e in asyncio.run(store.history(run.id)) if e.kind is Kind.RESULT]
    assert row.content.value == {"(1, 2)": "x"} and run.outcome == Exhausted(2)


def test_a_command_task_ending_in_neither_a_result_nor_a_cancel_aborts_the_run(store):
    # ADR-0149/C4: the turn's settle raises it and never drops it
    actor = Actor("edge-halt", store=store)
    live = []

    @actor.handler(Halter)
    async def halter(req: Halter, ctx):
        live.append(ctx.run)
        raise Halt("out by a door the loop does not watch")

    with pytest.raises(Halt, match="out by a door the loop does not watch"):
        once(actor, Profile("p"), "<lact h1>halter()</lact>", "never read")
    (run,) = live
    assert run.outcome is None and run.turn == 1 and run.record.get("h1") is None
    assert actor.runs == {} and "run.completed" not in [e.kind for e in actor.bus.log]


@pytest.mark.parametrize(
    ("profile", "turn"),
    [
        (Profile("p"), "<lact h1>halter()</lact><lact c1>cut(target='c')</lact>"),
        (Profile("p"), "<lact c1>cut(target='c')</lact><lact h1>halter()</lact>"),
        (Profile("p", language="program"), "```\nh1 = halter()\nc1 = cut(target='c')\n```"),
    ],
    ids=["tags", "tags-defect-last", "program"],
)
def test_a_defect_ends_the_run_without_waiting_for_the_turns_other_commands(store, profile, turn):
    actor = Actor("edge-halt-beside", store=store)
    live = []

    async def main():
        entered = asyncio.Event()

        @actor.handler(Halter, effect="pure")
        async def halter(req: Halter, ctx):
            await entered.wait()
            raise Halt("while another command runs")

        @actor.handler(Cut, effect="pure")
        async def cut(req: Cut, ctx):
            live.append(ctx.run)
            entered.set()
            await asyncio.Event().wait()

        request = RunRequest(inputs=("go",), max_turns=1)
        with pytest.raises(Halt, match="while another command runs"):
            await asyncio.wait_for(actor.run(profile, request, scripted(turn)), 5)

    asyncio.run(main())
    (run,) = live
    assert run.record.get("c1").content.reason == "cancelled" and run.pending == {}
    assert run.outcome is None and run.ending == "cancelled" and actor.runs == {}


def test_an_answer_carrying_models_in_a_list_reaches_the_asker_as_plain_data(store):
    peer, asker, tasks = (
        Actor("edge-plain-peer", store=store),
        Actor("edge-plain-asker", store=store),
        [],
    )

    @peer.handler(Find)
    def find(req: Find, ctx) -> Answer:
        return Answer(text=req.text)

    @asker.handler(Ask)
    async def ask(req: Ask, ctx):
        handle = peer.queue(req, ctx)
        tasks.append(
            asyncio.create_task(
                peer.run(
                    Profile("p"),
                    RunRequest(max_turns=2),
                    scripted(
                        '<lact f1>find(text="x")</lact><lact f2>find(text="y")</lact><lvar n>a note</lvar>',
                        "OUT{found: [f1, f2, n]}",
                    ),
                )
            )
        )
        return handle

    async def main():
        run = await asyncio.wait_for(
            asker.run(
                Profile("p"),
                RunRequest(inputs=("go",), max_turns=2),
                scripted('<lact q1>ask(question="x")</lact>', "done"),
            ),
            5,
        )
        await asyncio.gather(*tasks)
        return run

    run = asyncio.run(main())
    assert tasks[0].result().output == {"found": [Answer(text="x"), Answer(text="y"), "a note"]}
    assert run.resolve("q1") == {"found": [{"text": "x"}, {"text": "y"}, "a note"]}


def test_an_answer_whose_asking_run_has_ended_comes_back_as_a_reply_and_only_a_success_does(store):
    peer, asker = Actor("edge-late-peer", store=store), Actor("edge-late-asker", store=store)
    handles: list[Handle] = []

    @asker.handler(Ask)
    async def ask(req: Ask, ctx) -> str:
        handles.append(peer.queue(req, ctx))
        return (
            "queued"  # not the handle: the command settles now and the run ends with the ask open
        )

    def ask_once(question: str):
        return once(asker, Profile("p"), f'<lact q>ask(question="{question}")</lact>')

    def answer(turn: str):
        return asyncio.run(
            peer.run(Profile("p"), RunRequest(emits=(Answer,), max_turns=1), scripted(turn))
        )

    first = ask_once("first")
    assert first.asked[handles[0].id][1].cancelled()  # the ask closed with the run
    assert answer("no answer").outcome == Exhausted(1)
    assert (
        asker.inbox == []
    )  # a failed peer sends nothing to an origin that is not waiting (ADR-0160/C3)

    ask_once("second")
    answered = answer('OUT{answer: "42"}')
    (reply,) = asker.inbox
    assert reply == Inbound(handles[1], answered.output, "edge-late-peer", reply=True)
    assert [e.payload["handle"] for e in peer.bus.log if e.kind == "inbox.answered"] == [
        handles[1].id
    ]

    thanks = scripted('OUT{answer: "thanks"}')
    third = asyncio.run(asker.run(Profile("p"), RunRequest(max_turns=1), thanks))
    assert f"answer from edge-late-peer (handle {handles[1].id})" in notices(third)[0]
    assert third.consumed == [reply] and isinstance(third.outcome, Success)
    assert asker.inbox == [] and peer.inbox == []  # a reply is never answered back
    assert not any(e.kind == "inbox.answered" for e in asker.bus.log)


def test_an_inbound_nobody_waits_on_is_consumed_and_answered_to_nobody(store):
    actor = Actor("edge-orphan", store=store)
    actor.inbox.append(Inbound(Handle("orphan01"), "are you there", "a console"))
    request = RunRequest(emits=(Answer,), max_turns=1)
    run = asyncio.run(actor.run(Profile("p"), request, scripted('OUT{answer: "yes"}')))
    assert run.outcome == Success({"answer": Answer(text="yes")})
    assert "request from a console (handle orphan01)" in notices(run)[0]
    assert actor.inbox == [] and not any(e.kind == "inbox.answered" for e in actor.bus.log)


def test_an_answer_goes_to_the_actor_that_asked_whoever_else_has_its_name(store):
    peer, asker, tasks = Actor("edge-same-peer", store=store), Actor("edge-same", store=store), []

    @asker.handler(Ask)
    async def ask(req: Ask, ctx):
        other = Actor("edge-same", store=store)
        handle = peer.queue(req, ctx)
        said = scripted('OUT{answer: "42"}')
        request = RunRequest(emits=(Answer,), max_turns=1)
        tasks.append((asyncio.create_task(peer.run(Profile("p"), request, said)), other))
        return handle

    async def main():
        said = scripted('<lact q1>ask(question="x")</lact>', "done")
        return await asyncio.wait_for(asker.run(Profile("p"), RunRequest(max_turns=2), said), 5)

    assert asyncio.run(main()).resolve("q1") == {"answer": {"text": "42"}}
    assert tasks[0][1].inbox == []


def test_an_answer_that_lands_while_the_asking_run_is_closed_is_a_reply():
    peer = Actor("edge-closing-peer", store=InMemoryRunStore())

    class Closing(InMemoryRunStore):
        async def close(self, run):
            said = scripted('OUT{answer: "42"}')
            request = RunRequest(emits=(Answer,), max_turns=1)
            await peer.run(Profile("p"), request, said)
            return await super().close(run)

    asker = Actor("edge-closing", store=Closing())

    @asker.handler(Ask)
    async def ask(req: Ask, ctx) -> str:
        peer.queue(req, ctx)
        return "queued"

    once(asker, Profile("p"), '<lact q>ask(question="x")</lact>')
    (reply,) = asker.inbox
    assert reply.reply and reply.content == {"answer": Answer(text="42")}


def test_a_late_answer_to_an_ask_whose_command_was_cancelled_is_a_reply_in_the_next_turn(store):
    peer, asker = (
        Actor("edge-cancelled-ask-peer", store=store),
        Actor("edge-cancelled-ask-asker", store=store),
    )
    queued: list[str] = []
    answered = []

    @asker.handler(Ask)
    async def ask(req: Ask, ctx):
        handle = peer.queue(req, ctx)
        queued.append(ctx.alias)
        return handle

    @asker.handler(Cut, effect="pure")  # beside the command it stops: a write would wait for it
    async def cut(req: Cut, ctx) -> str:
        while req.target not in queued:
            await asyncio.sleep(0)
        ctx.run.pending[req.target].cancel()  # the asking command stops while its answer is out
        late = scripted('OUT{answer: "late"}')
        answered.append(
            await peer.run(Profile("p"), RunRequest(emits=(Answer,), max_turns=1), late)
        )
        return type(answered[-1].outcome).__name__

    run = once(
        asker,
        Profile("p"),
        '<lact q1>ask(question="x")</lact><lact c1>cut(target="q1")</lact>',
        "done",
    )
    assert run.resolve("c1") == "Success"
    assert answered[0].output == {"answer": Answer(text="late")}
    ((alias, answer),) = run.asked.values()
    assert alias == "q1" and answer.cancelled()
    assert "answer from edge-cancelled-ask-peer" in notices(run)[1]


class Hold(BaseModel):
    pass


def test_a_command_cancelled_before_it_started_settles_as_cancelled_and_nothing_stays_pending(
    store,
):
    actor = Actor("edge-never-started", store=store)
    held: list[str] = []

    @actor.handler(Cut)
    async def cut(req: Cut, ctx) -> str:
        ctx.run.pending[
            req.target
        ].cancel()  # dispatched after this one: scheduled, its coroutine not yet run
        return "cut"

    @actor.handler(Hold)
    async def hold(req: Hold, ctx) -> str:
        held.append("ran")
        return "held"

    run = once(actor, Profile("p"), '<lact k>cut(target="h")</lact><lact h>hold()</lact>', "x")
    r = results(run)
    assert r["k"].value == "cut" and held == []
    assert r["h"] == Result("hold", False, error="cancelled before it started", reason="cancelled")
    assert run.record.get("h").meta["execution"] == "not executed" and run.pending == {}
    assert run.pointing == {} and run.waits == {}  # a settled command leaves no row behind it
    assert (
        "h: cancelled before it started" in notices(run)[1]
        and "still running" not in notices(run)[1]
    )
    settled = [
        e.payload
        for e in actor.bus.log
        if e.kind == "command.settled" and e.payload["alias"] == "h"
    ]
    assert [(s["ok"], s["reason"], s["execution"]) for s in settled] == [
        (False, "cancelled", "not executed")
    ]


def test_an_out_literal_with_an_unhashable_key_is_a_retry_that_names_the_field(store):
    turns = ('OUT{tally: {value: "{[]: 1}"}}', "OUT{tally: {value: 3}}")
    run = once(Actor("edge-unhashable", store=store), Profile("p"), *turns, emits=(Tally,))
    assert "your last turn could not be read: OUT{tally: ...}: value: " in notices(run)[1]
    assert run.output["tally"] == Tally(value=3)


@pytest.mark.usefixtures("no_collection")
@pytest.mark.parametrize(
    "turn, emits",
    [
        (
            "<lvar done.summary s>ok</lvar><lvar done.files f>x"
            + "[0]" * 100_000
            + "</lvar>OUT{done: [s, f]}",
            Done,
        ),
        ("<lvar t>" + "[" * 100_000 + "]" * 100_000 + "</lvar>OUT{tally: [t]}", Tally),
    ],
    ids=["a-field", "the-whole-output"],
)
def test_a_value_nested_past_what_the_reader_walks_is_a_retry(turn, emits, store):
    # json.loads and ast.literal_eval raise RecursionError, or MemoryError, on text this deep: it is
    # a value the output refuses, told to the model, never an end of the run (ADR-0149/C1)
    finish = (
        'OUT{done: {summary: "ok", files: ["a"]}}' if emits is Done else "OUT{tally: {value: 3}}"
    )
    run = once(Actor("edge-too-deep", store=store), Profile("p"), turn, finish, emits=(emits,))
    assert "your last turn could not be read: OUT{" in notices(run)[1]
    assert isinstance(run.outcome, Success) and run.turn == 2


class Said(BaseModel):
    text: str


@pytest.mark.parametrize("forward", [False, True], ids=["one-command", "a-pointer-at-a-later-one"])
@pytest.mark.parametrize("eager", [False, True], ids=["default-factory", "eager-factory"])
def test_every_command_of_a_turn_is_admitted_before_any_of_them_runs(eager, forward, store):
    # under an eager task factory a command's coroutine ran inside create_task: registered as pending
    # only afterwards, it settled twice (a second RESULT under its alias), and a pointer at a later
    # command of the same turn found nothing to wait for and resolved invalid
    if eager and not hasattr(asyncio, "eager_task_factory"):
        pytest.skip("eager tasks arrive in Python 3.12")
    actor = Actor("edge-admitted", store=store)

    @actor.handler(Said, effect="pure")
    async def said(req: Said, ctx) -> str:
        return req.text

    turn = ("<lact a>said(text=*b)</lact>" if forward else "") + '<lact b>said(text="ok")</lact>'

    async def scenario():
        loop = asyncio.get_running_loop()
        errors: list[str] = []
        loop.set_exception_handler(lambda _loop, c: errors.append(repr(c.get("exception"))))
        if eager:
            loop.set_task_factory(asyncio.eager_task_factory)
        run = await actor.run(Profile("p"), RunRequest(max_turns=1), scripted(turn))
        await asyncio.sleep(0)  # any callback on a task that was already complete lands here
        await asyncio.sleep(0)
        rows = [
            (e.alias, e.content.ok, e.content.value) for e in run.record if e.kind is Kind.RESULT
        ]
        return sorted(rows), sorted(run.pending), errors

    rows, pending, errors = asyncio.run(scenario())
    assert rows == ([("a", True, "ok")] if forward else []) + [("b", True, "ok")]
    assert pending == [] and errors == []


@pytest.mark.parametrize("settled", [0, 1], ids=["first-turn", "after-a-settled-turn"])
def test_a_backend_that_raises_leaves_the_run_with_no_outcome(settled, store):
    # a settled turn without OUT{} leaves Continue in run.outcome, and the abort left it there: the
    # run read as settled while it ended by a raise (ADR-0149/C4: an abort is not one of the four)
    actor = Actor("edge-abort", store=store)
    seen: list = []
    calls = 0

    def backend(messages):
        nonlocal calls
        calls += 1
        if calls <= settled:
            return "<lvar v>kept</lvar>"
        seen.extend(actor.runs.values())
        raise RuntimeError("backend down")

    with pytest.raises(RuntimeError, match="backend down"):
        asyncio.run(actor.run(Profile("p"), RunRequest(max_turns=settled + 1), backend))
    assert len(seen) == 1 and actor.runs == {} and seen[0].outcome is None
    assert not any(e.kind == "run.completed" for e in actor.bus.log)
    if settled:
        assert seen[0].resolve("v") == "kept"


@pytest.mark.parametrize("twice", [False, True], ids=["replays", "does-not-replay"])
def test_a_history_that_does_not_replay_leaves_no_live_run(twice, store):
    # the run was registered before its history replayed: a history refused (an alias twice) raised
    # with a run that never ran still live in `actor.runs`
    actor = Actor("edge-history", store=store)
    entry = Record("old").append(Kind.INPUT, "kept", alias="prior")
    calls: list[int] = []

    def backend(messages):
        calls.append(1)
        return 'OUT{answer: "ok"}'

    again = dataclasses.replace(entry, seq=1)  # in order, so only the alias twice refuses it
    request = RunRequest(max_turns=1, history=(entry, again) if twice else (entry,))
    if twice:
        with pytest.raises(ValueError):
            asyncio.run(actor.run(Profile("p"), request, backend))
        assert calls == []
    else:
        asyncio.run(actor.run(Profile("p"), request, backend))
        assert calls == [1]
    assert actor.runs == {}


# --- a wait on a task the waiter does not own --------------------------------------------------------


class Defect(BaseException):
    """A failure no command wrapper turns into a Result."""


def refuse_shield(*_args, **_kwargs):
    raise AssertionError("the runtime waits on a task without a shield")


async def _at_deref(target):
    run = SimpleNamespace(thunks={}, pending={"source": target}, pointing={}, waits={})
    la = SimpleNamespace(alias="reader", pointers=lambda: [SimpleNamespace(name="source")], args={})
    return await Actor("waits", store=fresh_store())._deref(run, la)


async def _at_point(target):
    run = SimpleNamespace(pending={"source": target}, resolve=lambda _name: None)
    return await runtime._Reader(SimpleNamespace(values={}, run=run, reads={})).point("source")


async def _at_do(target):
    walk = SimpleNamespace(auto=lambda: "child", launch=lambda *_args: target)
    return await runtime._Reader(walk).do("x", {}, 1)


async def _at_value(target):
    walk = object.__new__(runtime._Walk)
    walk.computed = {"v": target}
    return await walk.value("v")


WAITS = {
    "a pointer's command": _at_deref,
    "a pointer read by an expression": _at_point,
    "a command an expression launched": _at_do,
    "a value": _at_value,
}


@pytest.mark.parametrize("site", WAITS)
def test_a_wait_cut_before_its_task_fails_leaves_the_task_running_and_tells_the_loop_nothing(
    site, monkeypatch
):
    """Each place the runtime waits on a task another part of the run owns. A waiter cut there ends
    cancelled and the task goes on; the task's failure is its owner's to read, and the loop's exception
    handler hears nothing of it. A shield has the loop report that failure as nobody's on CPython 3.14.7,
    so none is taken."""
    monkeypatch.setattr(asyncio, "shield", refuse_shield)

    async def main():
        told: list = []
        asyncio.get_running_loop().set_exception_handler(
            lambda _loop, context: told.append(context["message"])
        )
        started, release = asyncio.Event(), asyncio.Event()

        async def fails():
            started.set()
            await release.wait()
            raise Defect(site)

        target = asyncio.ensure_future(fails())
        waiter = asyncio.ensure_future(WAITS[site](target))
        await started.wait()
        await asyncio.sleep(0)  # the waiter is at its wait
        waiter.cancel()
        (cut,) = await asyncio.gather(waiter, return_exceptions=True)
        running = not target.done()
        release.set()
        (owner,) = await asyncio.gather(
            target, return_exceptions=True
        )  # the owner reads the failure
        del target, waiter
        gc.collect()
        await asyncio.sleep(0)
        return cut, running, owner, told

    cut, running, owner, told = asyncio.run(asyncio.wait_for(main(), 5))
    assert isinstance(cut, asyncio.CancelledError) and running
    assert isinstance(owner, Defect) and told == []


@pytest.mark.parametrize("site", WAITS)
def test_a_wait_on_a_task_that_already_failed_raises_its_failure_at_once(site, monkeypatch):
    monkeypatch.setattr(asyncio, "shield", refuse_shield)

    async def main():
        async def fails():
            raise Defect(site)

        target = asyncio.ensure_future(fails())
        await asyncio.gather(target, return_exceptions=True)
        waiter = asyncio.ensure_future(WAITS[site](target))
        turns = 0
        while not waiter.done():
            await asyncio.sleep(0)
            turns += 1
        (raised,) = await asyncio.gather(waiter, return_exceptions=True)
        return turns, raised

    turns, raised = asyncio.run(asyncio.wait_for(main(), 5))
    # the waiter's own first step: the wait itself takes no turn of the loop
    assert turns == 1
    assert isinstance(raised, Defect)


class Holds(BaseModel):
    pass


class Reads(BaseModel):
    value: str


def test_a_run_cancelled_while_a_pointer_waits_on_a_command_that_then_fails_tells_the_loop_nothing(
    store,
):
    """A whole run, `asyncio.shield` left as it is. One command waits on another's result through a
    pointer, the run is cancelled there, and the awaited command then fails in its cleanup. The run
    raises that failure, which the reap read, and the loop's exception handler hears nothing. With a
    shield at that wait CPython 3.14.7 reports the failure there as a shielded future's."""
    actor = Actor("pointer-waits", store=store)
    entered, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    @actor.handler(Holds, effect="pure")
    async def holds(req: Holds, ctx) -> str:
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()
            raise Defect("the cleanup")
        return ""

    @actor.handler(Reads, effect="pure")
    async def reads(req: Reads, ctx) -> str:
        return req.value

    async def backend(messages):
        return "<lact source>holds()</lact><lact reader>reads(value=*source)</lact> OUT{answer: [reader]}"

    async def main():
        told: list = []
        asyncio.get_running_loop().set_exception_handler(
            lambda _loop, context: told.append(context["message"])
        )
        running = asyncio.ensure_future(
            actor.run(Profile("p"), RunRequest(inputs=("go",), max_turns=1), backend)
        )
        await entered.wait()
        (run,) = actor.runs.values()
        source, reader = run.pending["source"], run.pending["reader"]
        while reader._fut_waiter is None:  # the reader is at its wait on the source
            await asyncio.sleep(0)
        running.cancel()
        await cleaning.wait()
        release.set()
        (result,) = await asyncio.gather(running, return_exceptions=True)
        ended = source.done() and reader.done()
        del source, reader, run
        gc.collect()
        await asyncio.sleep(0)
        return result, ended, told

    result, ended, told = asyncio.run(asyncio.wait_for(main(), 5))
    assert isinstance(result, Defect) and ended and told == []


class Fails(BaseModel):
    pass


class Cleans(BaseModel):
    pass


def test_an_aborts_reap_that_fails_after_a_second_cancel_reaches_the_caller_and_tells_the_loop_nothing(
    monkeypatch,
    store,
):
    """A run aborted by a defect reaps its pending commands; a second cancel lands while it waits for the
    reap, and the reap then fails on a defect in a command's cleanup. The caller gets that defect, and the
    loop's exception handler hears nothing: the wait on the reap is never a shield."""
    monkeypatch.setattr(asyncio, "shield", refuse_shield)
    actor = Actor("reap-waits", store=store)
    entered, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    @actor.handler(Fails, effect="pure")
    async def fails(req: Fails, ctx) -> str:
        await entered.wait()
        raise Defect("the command")

    @actor.handler(Cleans, effect="pure")
    async def cleans(req: Cleans, ctx) -> str:
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()
            raise Defect("the cleanup")
        return ""

    async def backend(messages):
        return "<lact bad>fails()</lact><lact slow>cleans()</lact> OUT{answer: [bad]}"

    async def main():
        told: list = []
        asyncio.get_running_loop().set_exception_handler(
            lambda _loop, context: told.append(context["message"])
        )
        running = asyncio.ensure_future(
            actor.run(Profile("p"), RunRequest(inputs=("go",)), backend)
        )
        await (
            cleaning.wait()
        )  # the abort's reap cancelled the slow command, whose cleanup now holds it
        running.cancel()
        await asyncio.sleep(0)  # the cancel lands on the wait for the reap, which waits again
        still = not running.done()
        release.set()
        (result,) = await asyncio.gather(running, return_exceptions=True)
        gc.collect()
        await asyncio.sleep(0)
        return still, result, told

    still, result, told = asyncio.run(asyncio.wait_for(main(), 5))
    assert still and isinstance(result, Defect) and told == []


class Refuses(InMemoryRunStore):
    """A store that fails at one of its calls."""

    def __init__(self, at):
        super().__init__()
        self.at = at

    async def open(self, run, **how):
        if self.at == "open":
            raise StoreError("the disk is full")
        await super().open(run, **how)

    async def close(self, run):
        if self.at == "close":
            raise StoreError("the disk is full")
        await super().close(run)


@pytest.mark.parametrize(
    "at, raises, ending, turns",
    [
        ("open", None, "failed", 0),
        ("close", None, "failed", 1),
        ("model", RuntimeError("no route"), "failed", 1),
        ("model", TimeoutError("no route"), "timed_out", 1),
        ("model", asyncio.CancelledError(), "cancelled", 1),
    ],
    ids=lambda value: type(value).__name__ if isinstance(value, BaseException) else str(value),
)
def test_a_run_that_is_told_to_start_is_told_how_it_failed(at, raises, ending, turns):
    actor = Actor("told", store=Refuses(at))

    def backend(messages):
        if raises is not None:
            raise raises
        return "an answer"

    error = StoreError if raises is None else type(raises)
    with pytest.raises(error):
        asyncio.run(actor.run(Profile("p"), RunRequest(inputs=("go",), max_turns=1), backend))
    started, failed = actor.bus.events("run.")
    assert (started.kind, failed.kind) == ("run.started", "run.failed")
    assert failed.payload == {
        "run": started.payload["run"],
        "ending": ending,
        "turns": turns,
        "error": error.__name__,
    }


@pytest.mark.parametrize(
    ("kind", "logged"),
    [("unavailable", ["call", "run"]), ("conflict", []), ("not_found", [])],
)
def test_an_end_the_store_does_not_take_is_logged_and_hides_no_error(caplog, kind, logged):
    class Full(InMemoryRunStore):
        async def call_close(self, *args, **how):
            raise StoreError("the disk is full", kind)

        async def close(self, run):
            raise StoreError("the disk is full", kind)

    def backend(messages):
        raise RuntimeError("no route")

    with pytest.raises(RuntimeError, match="no route"):
        asyncio.run(Actor("a", store=Full()).run(Profile("p"), RunRequest(inputs=("go",)), backend))
    assert [record.args[0].split()[0] for record in caplog.records] == logged
    assert caplog.text.count("StoreError: the disk is full") == len(logged)


def test_a_run_is_told_how_it_failed_when_a_command_raises_as_it_is_ended():
    actor = Actor("told", store=fresh_store())

    @actor.handler(Peek)
    async def peek(request, ctx):
        try:
            await asyncio.sleep(60)
        finally:
            raise Defect(request.name)

    async def main():
        backend = scripted('<lact a>peek(name="x")</lact>')
        run = asyncio.ensure_future(actor.run(Profile("p"), RunRequest(inputs=("go",)), backend))
        while not actor.bus.events("command.requested"):
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.01)
        run.cancel()
        await asyncio.wait([run], timeout=5)
        return run.exception()

    assert isinstance(asyncio.run(asyncio.wait_for(main(), 10)), Defect)
    started, failed = actor.bus.events("run.")
    assert (started.kind, failed.kind) == ("run.started", "run.failed")
    assert (failed.payload["ending"], failed.payload["error"]) == ("cancelled", "CancelledError")
    assert actor.runs == {}
