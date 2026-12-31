"""The operations of a Branch: what each asks and returns, the run it is, and what a program hears of it
(ADR-0159). What is asked and returned is what lionagi 1.x asks and returns."""

import asyncio
import json

import pytest
from pydantic import BaseModel

from lionagi._errors import ExecutionError
from lionagi.backends.catalog import CatalogError
from lionagi.conversation import Branch
from lionagi.conversation._messages import _instruction_of
from lionagi.conversation._operation import operation
from lionagi.conversation.model import iModel
from lionagi.protocols.messages import ActionRequest, ActionResponse
from lionagi.runtime.actor import Reply
from lionagi.runtime.runstore import StoreError

from ._programs import IMAGE, Gate, Kept, New, as_in_1x, dumped, echo, kept, out, settle


class Cat(BaseModel):
    name: str
    age: int


TOM = {"name": "Tom", "age": 3}
JSON, PROSE, WRONG = '{"name": "Tom", "age": 3}', "Tom is three.", '{"name": "Tom", "age": "three"}'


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

    form = "response_format" in asked and "skip_validation" not in asked
    got, sent, messages = await as_in_1x(ask, *answers, system="You count.", form=form)
    assert got == returned and len(sent) == len(answers)
    kinds = [kind for kind, _ in messages]
    assert kinds == ["System", "Instruction", *["AssistantResponse"] * len(answers)]
    *said, last = [text for _, text in messages[2:]]  # every turn is on the Branch
    assert said == answers[:-1]
    assert json.loads(last) == TOM if form else last == answers[-1]


async def test_an_answer_that_never_has_the_form_is_an_error_and_stays():
    made = New(*[PROSE] * 5)
    with pytest.raises(ValueError, match="^Failed to parse model response into .*no answer"):
        await made.branch.communicate("one", response_format=Cat, num_parse_retries=1)
    assert len(made.sent) == 3  # as in 1.x: the answer, and two to repair it
    assert kept(made.branch)[1:] == [("AssistantResponse", PROSE)] * 3


async def test_the_messages_may_be_cleared_first():
    async def ask(branch):
        await branch.communicate("one")
        return await branch.communicate("two", clear_messages=True)

    _, sent, messages = await as_in_1x(ask, "first", "second", system="You count.")
    assert "first" not in str(sent[1]) and len(messages) == 3


@pytest.mark.parametrize("name", ["request_model", "operative_model", "imodel"])
async def test_an_argument_1x_removed_is_refused_as_1x_does(name):
    async def ask(branch):
        return await branch.communicate("one", **{name: Cat})

    got, sent, messages = await as_in_1x(ask, "an answer")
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

    got, sent, messages = await as_in_1x(ask, *answers, form=bool(answers))
    assert got == returned and messages == [] and bool(sent) == bool(answers)


async def test_interpret_asks_and_returns_what_1x_does():
    async def ask(branch):
        return await branch.interpret("do it", domain="law", style="plain", sample_writing="So.")

    got, sent, messages = await as_in_1x(ask, "a clearer one", system="You count.")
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
        return await b.communicate(_instruction_of(instruction="what is it?", **holds))

    _, ((message,),), _ = await as_in_1x(ask, "a cat")
    text, image = message["content"]
    assert "Be brief." in text["text"] and image["image_url"] == {"url": IMAGE, "detail": "low"}


async def test_the_detail_of_an_image_is_the_providers_to_choose_unless_it_is_given():
    async def ask(b):
        await b.communicate("what is it?", images=[IMAGE])
        return b.messages[0].content.image_detail

    got, _, _ = await as_in_1x(ask, "a cat")
    assert got == "auto"


async def test_an_instruction_asked_twice_at_once_is_changed_when_its_turn_comes():
    asked = []

    async def model(view):
        asked.append(view[-1].content)
        await settle()
        return "an answer"

    b = Branch(chat_model=model)
    one = _instruction_of(instruction="one")
    await asyncio.gather(*(b.chat(one, guidance=text) for text in ("first", "second")))
    assert [("first" in text, "second" in text) for text in asked] == [(True, False), (False, True)]


async def test_an_operation_may_be_given_its_model():
    b, other = Branch(chat_model=echo), New(PROSE, "clearer")
    assert await b.communicate("one", chat_model=other) == PROSE
    assert await b.interpret("do it", interpret_model=other) == "clearer"
    repairs = New(JSON)
    got = await b.communicate("one", response_format=Cat, parse_model=repairs)
    assert dumped(got) == TOM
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
    with pytest.raises(TypeError, match="no longer accepts 'include_token_usage_to_model'"):
        await b.communicate("one", include_token_usage_to_model=True)
    assert len(b.messages) == 0


async def test_an_answer_cut_at_the_output_limit_is_not_sent_to_be_written_again():
    made = New(Reply('{"name": "To', limited=True), Reply(JSON, limited=True))
    with pytest.raises(ValueError, match="stopped at its output token limit"):
        await made.branch.communicate("one", response_format=Cat)
    assert len(made.sent) == 1
    got = await made.branch.communicate("one", response_format=Cat)
    assert dumped(got) == TOM  # whole as it is


async def test_the_message_of_an_answer_is_its_json_and_keeps_what_the_model_wrote():
    wrote = out("cat", **TOM)
    b = New(wrote).branch
    await b.communicate("one", response_format=Cat)
    said = b.messages[-1]
    assert (json.loads(said.response), said.metadata["original_text"]) == (TOM, wrote)


# --- one run -------------------------------------------------------------------------------------


async def test_an_operation_is_one_run_and_the_turns_of_its_model_a_step_of_it():
    store = Kept()
    b = Branch(chat_model=New(PROSE, JSON), store=store)
    assert dumped(await b.communicate({"who": "Tom"}, response_format=Cat)) == TOM
    run, asked = store.opened
    row = await store.result(run)
    assert (row["profile"], row["outcome"], row["turns"]) == ("operation.communicate", "success", 0)
    assert json.loads(row["output"]) == TOM
    assert (await store.history(run))[0].content == '{"who": "Tom"}'
    assert [(s["run_id"], s["idx"], s["outcome"]) for s in await store.steps(run)] == [
        (asked, 0, "success")
    ]
    assert store.closed == [asked, run] and (await store.result(asked))["turns"] == 2
    assert [m.metadata["run"] for m in b.messages[1:]] == [asked, asked]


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
        async def call_open(self, run, turn, model, view):
            if turn == 2:
                raise StoreError("the disk is full", "invalid")
            return await super().call_open(run, turn, model, view)

    b = Branch(chat_model=New(PROSE, JSON), store=Full())
    with pytest.raises(StoreError, match="the disk is full"):
        await b.communicate("one", response_format=Cat)


# --- what others hear ----------------------------------------------------------------------------


async def test_an_operation_is_told_to_start_and_to_end():
    b = New(PROSE, JSON, RuntimeError("no route")).branch
    await b.communicate("one", response_format=Cat)
    with pytest.raises(Exception, match="no route"):
        await b.communicate("two")
    runs = [e.payload["run"] for e in b.actor.bus.events("run.started")]
    whole = [
        e.payload["run"]
        for e in b.actor.bus.events("run.started")
        if "operation." in e.payload["profile"]
    ]
    ended = [e for e in b.actor.bus.events("run.") if e.kind != "run.started"]
    assert sorted(e.payload["run"] for e in ended) == sorted(runs)  # each once
    (first, second) = (e for e in ended if e.payload["run"] in whole)
    assert (first.kind, first.payload["outcome"]) == ("run.completed", "Success")
    assert (second.kind, second.payload["ending"]) == ("run.failed", "failed")
    assert "no route" not in str(b.actor.bus.log)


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


async def test_each_turn_on_the_way_to_an_answer_is_told_as_it_is_kept():
    told = []
    b = Branch(chat_model=New(PROSE, out("cat", **TOM)), on_turn=told.append)
    await b.communicate("one", response_format=Cat)
    assert [turn.role for turn in told] == ["user", "assistant", "assistant"]
    assert [turn.text for turn in told[:2]] == ["one", PROSE] and json.loads(told[2].text) == TOM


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
            asked = b.msgs.add(
                ActionRequest(content={"function": "see", "arguments": {"at": "it"}})
            )
            result = b.msgs.add(ActionResponse.answering(asked, given["action_output"]))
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
        asked = b.msgs.add(ActionRequest(content={"function": name, "arguments": {"at": "it"}}))
        b.msgs.add(ActionResponse.answering(asked, name))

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


async def test_an_answer_in_the_wrong_form_is_asked_for_again_without_a_wait():
    class Score(BaseModel):
        score: int

    program = New(*["no form"] * 4, '{"score": 8}')
    async with asyncio.timeout(4):  # with the waits between them the four repairs took six seconds
        answer = await program.branch.communicate("Judge it.", response_format=Score)
    assert answer.score == 8 and len(program.sent) == 5
