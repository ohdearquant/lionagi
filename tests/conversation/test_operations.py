"""The operations of a Branch: what each asks and returns, the run it is, and what a program hears of it
(ADR-0159). What is asked and returned is what lionagi 1.x asks and returns."""

import asyncio
import contextlib
import json

import pytest
from pydantic import BaseModel

from lionagi._errors import ExecutionError
from lionagi.backends.catalog import CatalogError
from lionagi.conversation import Branch
from lionagi.conversation._operation import operation
from lionagi.conversation.model import iModel
from lionagi.hooks.bus import HookBus, HookPoint
from lionagi.runtime.actor import Reply
from lionagi.runtime.runstore import StoreError

from ._programs import IMAGE, Gate, Kept, New, Old, echo, settle


class Cat(BaseModel):
    name: str
    age: int


TOM = {"name": "Tom", "age": 3}
JSON, PROSE, WRONG = '{"name": "Tom", "age": 3}', "Tom is three.", '{"name": "Tom", "age": "three"}'


def plain(got):
    """A model's fields: the class is one made for the request, of the one that was given."""
    return got.model_dump() if isinstance(got, Cat) else got


def kept(branch):
    return [(type(m).__name__, m.content.rendered) for m in branch.messages]


async def on_both(ask, *answers, **given):
    """What `ask` returns or raises, what the model was sent and what the Branch keeps: the same on both."""
    seen = []
    for kind in (Old, New):
        made = kind(*answers, **given)
        try:
            got = plain(await ask(made.branch))
        except Exception as e:
            got = f"{type(e).__name__}: {e}"
        seen.append((got, made.sent, kept(made.branch)))
    assert seen[0] == seen[1]
    return seen[1]


# --- what is asked and returned ------------------------------------------------------------------


@pytest.mark.parametrize(
    "asked, answers, returned",
    [
        ({"guidance": "Be brief.", "context": [{"a": 1}]}, ["an answer"], "an answer"),
        ({"plain_content": "as it is"}, ["an answer"], "an answer"),
        ({"response_format": Cat}, [JSON], TOM),
        ({"response_format": Cat}, [PROSE, JSON], TOM),
        ({"response_format": Cat}, [WRONG, PROSE, JSON], TOM),
        ({"response_format": Cat, "skip_validation": True}, [PROSE], PROSE),
        ({"request_fields": {"name": None}}, [JSON], {"name": "Tom"}),
    ],
)
async def test_communicate_asks_and_returns_what_1x_does(asked, answers, returned):
    async def ask(branch):
        return await branch.communicate("one", **asked)

    got, sent, messages = await on_both(ask, *answers, system="You count.")
    assert got == returned and len(sent) == len(answers)
    assert [kind for kind, _ in messages] == ["System", "Instruction", "AssistantResponse"]
    assert messages[-1][1] == answers[-1]


async def test_an_answer_that_never_has_the_form_is_an_error_and_stays():
    async def ask(branch):
        return await branch.communicate("one", response_format=Cat, num_parse_retries=1)

    got, sent, messages = await on_both(ask, *[PROSE] * 5)
    assert got.startswith("ValueError: Failed to parse model response into") and len(sent) > 1
    assert messages[-1] == ("AssistantResponse", PROSE)


async def test_the_messages_may_be_cleared_first():
    async def ask(branch):
        await branch.communicate("one")
        return await branch.communicate("two", clear_messages=True)

    _, sent, messages = await on_both(ask, "first", "second", system="You count.")
    assert "first" not in str(sent[1]) and len(messages) == 3


@pytest.mark.parametrize("name", ["request_model", "operative_model", "imodel"])
async def test_an_argument_1x_removed_is_refused_as_1x_does(name):
    async def ask(branch):
        return await branch.communicate("one", **{name: Cat})

    got, sent, messages = await on_both(ask, "an answer")
    assert name in got and "Error" in got and sent == messages == []


@pytest.mark.parametrize(
    "text, answers, how, returned",
    [
        (JSON, [], {}, TOM),
        (f"Here it is:\n```json\n{JSON}\n```", [], {}, TOM),
        (PROSE, [JSON], {}, TOM),
        (PROSE, [PROSE] * 5, {}, PROSE),
        (PROSE, [PROSE] * 5, {"handle_validation": "return_none"}, None),
    ],
)
async def test_parse_asks_and_returns_what_1x_does(text, answers, how, returned):
    async def ask(branch):
        return await branch.parse(text, response_format=Cat, max_retries=1, **how)

    got, sent, messages = await on_both(ask, *answers)
    assert got == returned and messages == [] and bool(sent) == bool(answers)


async def test_interpret_asks_and_returns_what_1x_does():
    async def ask(branch):
        return await branch.interpret("do it", domain="law", style="plain", sample_writing="So.")

    got, sent, messages = await on_both(ask, "a clearer one", system="You count.")
    assert got == "a clearer one" and len(messages) == 1
    assert "Domain hint: law. Desired style: plain. Sample writing: So." in str(sent[0])


async def test_the_options_of_an_operation_reach_the_request(monkeypatch):
    asked = []

    def backend(self, options=None, **_):
        asked.append(dict(options or {}))
        return lambda view: "an answer"

    monkeypatch.setattr(iModel, "backend", backend)
    b = Branch(chat_model="openai/m")
    await b.interpret("do it")
    await b.interpret("do it", temperature=0.7)
    await b.communicate("one", seed=3)
    assert asked == [{"temperature": 0.1}, {"temperature": 0.7}, {"seed": 3}]


async def test_an_instruction_keeps_what_it_holds():
    async def ask(b):
        holds = {"guidance": "Be brief.", "images": [IMAGE], "image_detail": "low"}
        return await b.communicate(b.msgs.create_instruction(instruction="what is it?", **holds))

    _, ((message,),), _ = await on_both(ask, "a cat")
    text, image = message["content"]
    assert "Be brief." in text["text"] and image["image_url"] == {"url": IMAGE, "detail": "low"}


async def test_the_detail_of_an_image_is_the_providers_to_choose_unless_it_is_given():
    async def ask(b):
        await b.communicate("what is it?", images=[IMAGE])
        return b.messages[0].content.image_detail

    got, _, _ = await on_both(ask, "a cat")
    assert got == "auto"


async def test_an_instruction_asked_twice_at_once_is_changed_when_its_turn_comes():
    asked, bus = [], HookBus()
    b = Branch(chat_model=lambda view: asked.append(view[-1].content) or "an answer")
    b.attach_hook_bus(bus)

    async def before(**said):
        await settle()

    bus.on(HookPoint.API_PRE_CALL, before)
    one = b.msgs.create_instruction(instruction="one")
    await asyncio.gather(*(b.chat(one, guidance=text) for text in ("first", "second")))
    assert [("first" in text, "second" in text) for text in asked] == [(True, False), (False, True)]


async def test_an_operation_may_be_given_its_model():
    b, other = Branch(chat_model=echo), New(PROSE, "clearer")
    assert await b.communicate("one", chat_model=other) == PROSE
    assert await b.interpret("do it", interpret_model=other) == "clearer"
    repairs = New(JSON)
    got = await b.communicate("one", response_format=Cat, parse_model=repairs)
    assert plain(got) == TOM
    assert len(repairs.sent) == 1


@pytest.mark.parametrize(
    "name, argument",
    [
        ("chat", "imodel"),
        ("communicate", "chat_model"),
        ("communicate", "parse_model"),
        ("interpret", "interpret_model"),
        ("operate", "chat_model"),
        ("operate", "parse_model"),
        ("ReAct", "interpret_model"),
        ("ReAct", "analysis_model"),
    ],
)
async def test_a_model_given_by_name_is_found_before_anything_is_asked(name, argument):
    made = New()
    asked = {"text" if name == "interpret" else "instruction": "one"}
    for given in ("nobody/x", {"provider": "nobody", "model": "x"}):
        with pytest.raises(CatalogError, match="nobody"):
            await getattr(made.branch, name)(**asked, **{argument: given})
    assert made.sent == [] and len(made.branch.messages) == 0


async def test_the_token_count_is_not_put_into_an_operations_request():
    b = Branch(chat_model=echo)
    with pytest.raises(TypeError, match="include_token_usage_to_model is not in lionagi 2"):
        await b.communicate("one", include_token_usage_to_model=True)
    assert len(b.messages) == 0


async def test_an_answer_cut_at_the_output_limit_is_not_sent_to_be_written_again():
    made = New(Reply('{"name": "To', limited=True), Reply(JSON, limited=True))
    with pytest.raises(ValueError, match="stopped at its output token limit"):
        await made.branch.communicate("one", response_format=Cat)
    assert len(made.sent) == 1
    got = await made.branch.communicate("one", response_format=Cat)
    assert plain(got) == TOM  # whole as it is


async def test_who_keeps_the_messages_is_given_the_one_that_was_written_again(program):
    b = program(PROSE, JSON).branch
    updated = []

    async def update(message):
        updated.append((message.id, message.response, message.metadata["original_text"]))

    b._persist_message_update = update
    await b.communicate("one", response_format=Cat)
    assert updated == [(b.messages[-1].id, JSON, PROSE)]


# --- one run -------------------------------------------------------------------------------------


async def test_an_operation_is_one_run_and_each_model_turn_a_step_of_it():
    store = Kept()
    b = Branch(chat_model=New(PROSE, JSON), store=store)
    assert plain(await b.communicate({"who": "Tom"}, response_format=Cat)) == TOM
    run, *turns = store.opened
    row = await store.result(run)
    assert (row["profile"], row["outcome"], row["turns"]) == ("operation.communicate", "success", 0)
    assert json.loads(row["output"]) == TOM
    assert (await store.history(run))[0].content == '{"who": "Tom"}'
    assert [(s["run_id"], s["idx"], s["outcome"]) for s in await store.steps(run)] == [
        (turns[0], 0, "success"),
        (turns[1], 1, "success"),
    ]
    assert store.closed == [*turns, run] and len(turns) == 2
    # the answer is the first turn's, as it was asked for again without being a turn of the conversation
    assert b.messages[-1].metadata["run"] == turns[0]


async def test_an_operation_that_needs_no_model_is_a_run_with_no_step():
    store = Kept()
    b = Branch(chat_model=echo, store=store)
    await b.parse(JSON, response_format=Cat)
    (run,) = store.opened
    row = await store.result(run)
    assert (row["profile"], await store.steps(run)) == ("operation.parse", [])
    assert (await store.history(run))[0].content == JSON
    await b.communicate()  # and one that was asked nothing has no input
    assert [e.kind.name for e in await store.history(store.opened[1])] == ["SYSTEM"]


async def test_an_operation_inside_another_is_part_of_its_run_and_on_another_branch_is_its_own():
    store, other_store = Kept(), Kept()
    other = Branch(chat_model=echo, store=other_store)

    async def model(view):
        if len(store.opened) == 2:
            await b.parse(JSON, response_format=Cat)
            await b.communicate("inside")
            await other.communicate("beside")
        return "an answer"

    b = Branch(chat_model=model, store=store)
    await b.communicate("one")
    profiles = [(await store.result(run))["profile"] for run in store.opened]
    assert profiles == ["operation.communicate", "chat", "chat"]
    assert len(await store.steps(store.opened[0])) == 2 and len(other_store.opened) == 2


async def test_an_operation_holds_its_branch_until_its_messages_are_recorded():
    gate = Gate()
    b = Branch(chat_model=gate)
    calls = [asyncio.create_task(b.communicate(text)) for text in ("one", "two")]
    await settle()
    assert gate.asked == ["one"]
    gate.free.set()
    assert await asyncio.gather(*calls) == ["re: one", "re: two"]
    assert [kind for kind, _ in kept(b)] == ["Instruction", "AssistantResponse"] * 2


async def test_an_operation_that_fails_or_is_cancelled_is_so_on_its_row():
    store = Kept()
    b = Branch(chat_model=New(RuntimeError("no route")), store=store)
    with pytest.raises(ExecutionError, match="no route"):
        await b.communicate("one")
    assert await store.outcomes() == ["failed", "failed"]
    assert "no route" in (await store.result(store.opened[0]))["error"] and len(b.messages) == 0

    b.chat_model = gate = Gate()
    call = asyncio.create_task(b.communicate("two"))
    await settle()
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    assert (await store.outcomes())[2:] == ["cancelled", "cancelled"]
    gate.free.set()
    assert await b.communicate("three") == "re: three"


async def test_a_repair_the_store_did_not_take_stops_the_operation():
    class Full(Kept):
        async def open(self, run, **how):
            if len(self.opened) == 2:
                raise StoreError("the disk is full", "invalid")
            await super().open(run, **how)

    b = Branch(chat_model=New(PROSE, JSON), store=Full())
    with pytest.raises(StoreError, match="the disk is full"):
        await b.communicate("one", response_format=Cat)


# --- what others hear ----------------------------------------------------------------------------


class Observer:
    def __init__(self, raises=False):
        self.told, self.raises = [], raises

    async def emit(self, event):
        self.told.append(event)
        if self.raises:
            raise ValueError("not now")
        return []

    async def authorize(self, action):
        return True

    @property
    def names(self):
        return [type(event).__name__ for event in self.told]


async def test_a_session_hears_an_operation_start_and_end_as_in_1x():
    heard = []
    for kind in (Old, New):
        b = kind(PROSE, JSON, RuntimeError("no route")).branch
        b._observer = observer = Observer()
        await b.communicate("one", response_format=Cat)
        with pytest.raises(Exception, match="no route"):
            await b.communicate("two")
        await b.parse(JSON, response_format=Cat)  # which 1.x tells nobody of
        # 1.x tells of each request too, as an `APICalling`, which 2.0 does not have
        heard.append([name for name in observer.names if name != "APICalling"])
    assert heard[0] == heard[1]
    added = ["MessageAdded"] * 2
    assert heard[1] == ["RunStart", *added, "RunEnd", "RunStart", "RunFailed"]
    assert plain(observer.told[3].data) == TOM and observer.told[3].duration_ms > 0
    assert "no route" in str(observer.told[5].data)


async def test_the_end_of_an_operation_says_what_its_answers_took():
    b = Branch(chat_model=New(Reply("an answer", prompt_tokens=7, cost=0.25)))
    b._observer = observer = Observer()
    await b.communicate("one")
    assert (observer.told[-1].input_tokens, observer.told[-1].total_cost_usd) == (7, 0.25)


@pytest.mark.parametrize("fails", [False, True])
async def test_an_operation_ends_once_all_that_was_in_it_is_heard(fails):
    class Slow(Observer):
        async def emit(self, event):
            if type(event).__name__ == "MessageAdded":
                await settle()
            return await super().emit(event)

    b = Branch(chat_model=echo)
    b._observer = observer = Slow()

    async def work():
        b.msgs.add_message(instruction="one")
        if fails:
            raise ValueError("not now")

    with contextlib.suppress(ValueError):
        await operation(b, "note", "one", work, observed=True)
    assert observer.names == ["RunStart", "MessageAdded", "RunFailed" if fails else "RunEnd"]


async def test_an_observer_that_raises_changes_nothing(caplog):
    b = Branch(chat_model=echo)
    b._observer = Observer(raises=True)
    assert await b.communicate("one") == "re: one"
    assert "an observer raised as it was told RunStart" in caplog.text


async def test_the_hook_bus_is_told_once_what_was_asked(program):
    b, told = program(PROSE, JSON, "clearer").branch, []
    bus = HookBus()

    async def submitted(**given):
        told.append(given)

    bus.on(HookPoint.USER_PROMPT_SUBMIT, submitted)
    b.attach_hook_bus(bus)
    await b.communicate("one", response_format=Cat)
    assert len(told) == 1
    await b.interpret("do it")
    assert len(told) == 2


# --- on_turn -------------------------------------------------------------------------------------


async def test_each_finished_turn_is_told_once_and_the_users_before_the_model_is_asked():
    order, store = [], Kept()

    def model(view):
        order.append("asked")
        return Reply("an answer", prompt_tokens=7, cost=0.25)

    b = Branch(chat_model=model, store=store, on_turn=order.append)
    await b.communicate("one", guidance="Be brief.", context=["a fact"])
    user, asked, answer = order
    assert asked == "asked" and (user.role, answer.role) == ("user", "assistant")
    assert (user.text, answer.text) == ("one", "an answer")
    assert [user.message, answer.message] == list(b.messages)
    assert "a fact" in str(user.message.content.rendered)
    assert user.run == answer.run == store.opened[0] and 0 < user.ended <= answer.ended
    assert (answer.usage, answer.cost, answer.calls) == ({"prompt_tokens": 7}, 0.25, ())
    assert (user.usage, user.cost, user.model, user.calls) == (None, None, None, ())

    del order[:]
    await b.chat_and_record({"a": "é"})
    assert [getattr(turn, "text", turn) for turn in order] == ['{"a": "é"}', "asked", "an answer"]
    assert order[0].run == store.opened[-1]

    del order[:]
    await b.communicate(plain_content="as it is")
    assert order[0].text == "as it is"
    assert (await store.history(order[0].run))[0].content == "as it is"


@pytest.mark.parametrize("what", [0, False, [], {}])
async def test_an_instruction_that_counts_as_nothing_in_python_is_recorded_all_the_same(what):
    store = Kept()
    await Branch(chat_model=lambda view: "an answer", store=store).communicate(what)
    assert (await store.history(store.opened[0]))[0].content == json.dumps(what)


async def test_a_turn_names_the_model_that_answered(monkeypatch):
    monkeypatch.setattr(iModel, "backend", lambda self, *_, **__: lambda view: "an answer")
    told = []
    await Branch(chat_model="openai/m", on_turn=told.append).communicate("one")
    assert [turn.model for turn in told] == [None, "m"]

    class Served:
        model, calls = "m", []

        def __call__(self, view):
            self.calls.append({"model": "m-2026-12"})
            return "an answer"

    await Branch(chat_model=Served(), on_turn=told.append).communicate("one")
    assert told[-1].model == "m-2026-12"  # as the provider says


async def test_an_answer_written_again_is_told_once_as_it_is_kept():
    told = []
    b = Branch(chat_model=New(PROSE, JSON), on_turn=told.append)
    await b.communicate("one", response_format=Cat)
    assert [(turn.role, turn.text) for turn in told] == [("user", "one"), ("assistant", JSON)]


async def test_what_is_not_recorded_is_not_told():
    told = []
    b = Branch(chat_model=echo, on_turn=told.append)
    await b.chat("one")
    await b.interpret("two")
    await b.parse(JSON, response_format=Cat)
    assert told == []
    # nor is the callback a clone's, or saved
    await b.clone().communicate("three")
    assert told == [] and "on_turn" not in str(b.to_dict())


async def test_a_turn_has_the_calls_the_model_made_in_it():
    told = []
    b = Branch(chat_model=New("I will", "a cat"), on_turn=told.append)

    async def work():
        await b.chat_and_record("look")
        for given in ({"action_output": "a cat"}, {"action_output": "a dog"}):
            asked = await b.msgs.a_add_message(action_function="see", action_arguments={"at": "it"})
            result = await b.msgs.a_add_message(action_request=asked, **given)
        result.content.error = "it moved"
        assert len(told) == 1  # the model's turn is over when the next begins
        return await b.chat_and_record("and now")

    assert await operation(b, "look", "look", work) == "a cat"
    assert [turn.text for turn in told] == ["look", "I will", "and now", "a cat"]
    first, second = told[1].calls
    assert (first.name, first.arguments, first.result) == ("see", {"at": "it"}, "a cat")
    assert (second.result, first.error, second.error) == ("a dog", None, "it moved")
    assert told[3].calls == ()
    assert len({turn.run for turn in told}) == 1


@pytest.mark.parametrize("name", ["communicate", "chat_and_record"])
async def test_a_callback_that_raises_stops_the_call(name):
    store, failing = Kept(), []
    made = New("first", "second")

    async def on_turn(turn):
        await asyncio.sleep(0)
        if turn.role in failing:
            raise OSError("nowhere to keep it")

    b = Branch(chat_model=made, store=store, on_turn=on_turn)
    failing.append("user")
    with pytest.raises(OSError, match="nowhere to keep it"):
        await getattr(b, name)("one")
    assert made.sent == [] and len(b.messages) == 0  # nothing was sent
    assert set(await store.outcomes()) == {"failed"}

    failing[:] = ["assistant"]
    with pytest.raises(OSError, match="nowhere to keep it"):
        await getattr(b, name)("two")
    assert len(made.sent) == 1 and len(b.messages) == 2

    del failing[:]
    assert await getattr(b, name)("three") == "second"


async def test_a_turn_told_late_has_its_own_calls_and_no_later_ones():
    told = []
    b = Branch(chat_model=echo, on_turn=told.append)

    async def called(name):
        asked = await b.msgs.a_add_message(action_function=name, action_arguments={"at": "it"})
        await b.msgs.a_add_message(action_request=asked, action_output=name)

    async def work():
        await asyncio.gather(b.chat_and_record("one"), b.chat_and_record("two"))
        await called("last")

    await operation(b, "look", "look", work)
    assert [[call.name for call in turn.calls] for turn in told] == [[], [], [], ["last"]]


@pytest.mark.parametrize("outer, heard", [("chat", []), ("communicate", ["re: two", "two"])])
@pytest.mark.parametrize("later", [False, True])
async def test_a_chat_made_inside_another_call_is_told(outer, heard, later):
    told, tasks, free = [], [], asyncio.Event()

    async def model(view):
        if "one" in view[-1].content:
            await free.wait()
        else:
            tasks.append(asyncio.create_task(b.chat_and_record("one")))
            await (settle() if later else free.set() or tasks[0])
        return echo(view)

    b = Branch(chat_model=model, on_turn=lambda turn: told.append(turn.text))
    await getattr(b, outer)("two")
    free.set()
    await tasks[0]
    assert sorted(told) == sorted(["one", "re: one", *heard])


async def test_turns_are_told_one_at_a_time_and_in_order():
    told = []

    async def on_turn(turn):
        told.append(("begins", turn.text))
        await asyncio.sleep(0.001)
        told.append(("ends", turn.text))

    b = Branch(chat_model=echo, on_turn=on_turn)

    async def work():
        await asyncio.gather(*(b.chat_and_record(text) for text in ("one", "two", "three")))

    await operation(b, "both", None, work)
    assert [what for what, _ in told] == ["begins", "ends"] * 6
    assert [a[1] == z[1] for a, z in zip(told[::2], told[1::2], strict=True)] == [True] * 6
    assert len({text for _, text in told}) == 6


async def test_a_callback_may_use_another_branch_and_not_record_on_its_own():
    other = Branch(chat_model=echo)
    b = Branch(chat_model=echo, on_turn=lambda turn: other.communicate(turn.text))
    await b.communicate("one")
    assert len(other.messages) == 4

    b = Branch(chat_model=echo, on_turn=lambda turn: b.communicate(turn.text))
    with pytest.raises(RuntimeError, match="would hear of its own without end"):
        await b.communicate("one")
    b = Branch(chat_model=echo, on_turn=lambda turn: b.chat(turn.text))  # which records nothing
    assert await b.communicate("one") == "re: one"


def test_a_callback_is_a_function():
    with pytest.raises(TypeError, match="on_turn is called with each finished turn"):
        Branch(on_turn="print")
