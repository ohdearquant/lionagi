"""How a Branch's chats run and what is kept of them (ADR-0158 D3 to D8)."""

import asyncio
import gc
import json
import subprocess
import sys
import weakref

import httpx
import pytest
from pydantic import ValidationError

from lionagi._errors import ExecutionError
from lionagi.conversation.branch import Branch
from lionagi.conversation.message import ActionRequest, ActionResponse
from lionagi.conversation.model import iModel
from lionagi.runtime.actor import Reply
from lionagi.runtime.runstore import InMemoryRunStore, SqliteStore, StoreError
from lionagi.testing import ErrorResponse, scripted_imodel
from tests.wire import answer_with

from ._programs import Gate, Kept, echo, settle

KEY = "a.made.up.key"


def texts(branch):
    return [
        m.content.instruction if hasattr(m.content, "instruction") else m.response
        for m in branch.messages
    ]


# --- one run a chat ---------------------------------------------------------------------------


async def test_a_chat_is_one_run_of_the_branchs_actor():
    store = Kept()
    b = Branch(chat_model=echo, store=store, system="You count.")
    _, answer = await b.chat("Hi", return_ins_res_message=True)
    (run,) = store.opened
    assert store.closed == [run]
    row = await store.result(run)
    asked = "Instruction: Hi"
    assert (row["outcome"], json.loads(row["output"]), row["error"]) == (
        "success",
        "re: Hi",
        None,
    )
    assert answer.metadata["run"] == run
    assert [e.content for e in await store.history(run)][:2] == ["You count.", asked]


async def test_a_runs_entries_name_the_messages_they_were_compiled_from():
    store = Kept()
    b = Branch(chat_model=echo, store=store, system="You count.")
    await b.chat_and_record("First")
    asked, _ = await b.chat("Second", return_ins_res_message=True)
    system, first, answer = b.messages
    named = [e.meta.get("messages") for e in await store.history(store.opened[1])]
    # the answer is the first run's own entry, and the message that holds it names that run
    assert named[:4] == [(str(system.id),), (str(first.id),), None, (str(asked.id),)]
    assert answer.metadata["run"] == store.opened[0]


async def test_a_result_is_an_entry_of_the_run_after_it():
    store = Kept()
    b = Branch(chat_model=echo, store=store)
    await b.chat_and_record("look")
    asked = b.msgs.add(ActionRequest(content={"function": "see", "arguments": {"at": "it"}}))
    came = b.msgs.add(ActionResponse.answering(asked, "a cat"))
    await b.chat_and_record("and now")
    await b.chat("last")
    named = [e.meta.get("messages") for e in await store.history(store.opened[2])]
    assert named[2:4] == [(str(came.id),), (str(b.messages[-2].id),)]


async def test_a_conversation_is_kept_once_however_many_chats_it_has():
    store = Kept()
    b = Branch(chat_model=echo, store=store)
    for n in range(30):
        await b.chat_and_record(f"question {n}")
    for n, run in enumerate(store.opened):
        assert len(store._messages[run]) <= 4
        said = [e.content for e in await store.history(run)]
        assert said[: 2 * n + 1 : 2] == [f"Instruction: question {i}" for i in range(n + 1)]
    assert (await store.result(store.opened[-1]))["replays"] == store.opened[-2]


async def test_the_earlier_run_that_holds_most_of_a_conversation_is_the_one_pointed_at():
    store = Kept()
    b = Branch(chat_model=echo, store=store)
    await b.chat_and_record("First")
    await b.chat_and_record("Second")
    await b.chat("Aside", progression=list(b.progression)[:2])  # the newest, which holds less
    await b.chat("Third")
    row = await store.result(store.opened[3])
    assert (row["replays"], row["replayed"]) == (store.opened[1], 4)


async def test_another_message_with_the_same_words_is_not_taken_from_an_earlier_run():
    store = Kept()
    b = Branch(chat_model=echo, store=store)
    await b.chat_and_record("First")
    first = b.messages[0]
    again = first.clone()
    b.msgs.remove(first)
    b.msgs._replace([again, *b.messages])
    await b.chat("Second")
    assert not (await store.result(store.opened[1]))["replays"]
    held = await store.history(store.opened[1])
    assert held[0].content == "Instruction: First"
    assert held[0].meta["messages"] == (str(again.id),)


async def test_an_edited_message_is_not_taken_from_an_earlier_run():
    store = Kept()
    b = Branch(chat_model=echo, store=store)
    await b.chat_and_record("First")
    await b.chat_and_record("Second")
    first = b.messages[0]
    first.content = first.content.with_updates(instruction="Changed")
    await b.chat("Third")
    row = await store.result(store.opened[2])
    assert not row["replays"]
    assert (await store.history(store.opened[2]))[0].content == "Instruction: Changed"


async def test_a_run_the_store_no_longer_holds_is_not_pointed_at():
    store = Kept()
    b = Branch(chat_model=echo, store=store)
    await b.chat_and_record("First")
    gone = store.opened[0]
    del store._runs[gone], store._messages[gone]
    await b.chat_and_record("Second")
    assert not (await store.result(store.opened[1]))["replays"]
    said = [e.content for e in await store.history(store.opened[1])]
    assert said[:3] == ["Instruction: First", "re: First", "Instruction: Second"]


async def test_a_record_can_be_kept_in_a_file(tmp_path):
    with SqliteStore(tmp_path / "runs.db") as store:
        b = Branch(chat_model=echo, store=store)
        await b.chat_and_record("First")
        _, answer = await b.chat("Second", return_ins_res_message=True)
    with SqliteStore(tmp_path / "runs.db") as store:
        said = [e.content for e in await store.history(answer.metadata["run"])]
    assert said[:4] == ["Instruction: First", "re: First", "Instruction: Second", "re: Second"]


async def test_a_store_that_opens_no_run_stops_the_chat_before_anything_is_made():
    class Full(InMemoryRunStore):
        async def open(self, run, **how):
            raise StoreError("the disk is full")

    asked = []
    b = Branch(chat_model=asked.append, store=Full())
    with pytest.raises(StoreError, match="the disk is full"):
        await b.chat_and_record("Hi")
    assert (asked, b.actor.bus.events("model."), len(b.messages)) == ([], [], 0)


def test_a_store_is_one():
    with pytest.raises(TypeError, match="store keeps runs"):
        Branch(chat_model=echo, store={})


# --- one at a time ----------------------------------------------------------------------------


async def test_calls_on_one_branch_run_in_the_order_they_were_made():
    running = most = 0
    shown = []

    async def backend(view):
        nonlocal running, most
        running += 1
        most = max(most, running)
        shown.append(len(view))
        await asyncio.sleep(0.001)
        running -= 1
        return echo(view)

    b = Branch(chat_model=backend)
    await asyncio.gather(*(b.chat_and_record(f"q{n}") for n in range(4)))
    assert most == 1
    assert texts(b) == ["q0", "re: q0", "q1", "re: q1", "q2", "re: q2", "q3", "re: q3"]
    assert shown == [1, 3, 5, 7]


async def test_calls_on_two_branches_do_not_wait_for_each_other():
    gate = Gate()
    one, two = Branch(chat_model=gate), Branch(chat_model=gate)
    calls = asyncio.gather(one.chat("one"), two.chat("two"))
    await settle()
    assert sorted(gate.asked) == ["one", "two"]
    gate.free.set()
    assert await calls == ["re: one", "re: two"]


def repeats(view):
    return " ".join(m.content for m in view)


async def test_a_chat_made_inside_a_chat_is_a_step_of_it():
    class Asks:
        async def provide(self, branch, instruction):
            return None if "inner" in str(instruction.rendered) else await branch.chat("inner")

    store = Kept()
    b = Branch(chat_model=repeats, store=store, system="s")
    b.providers.register(Asks())
    assert "inner" in await asyncio.wait_for(b.chat("outer"), 5)
    outer, inner = store.opened
    (step,) = await store.steps(outer)
    assert (step["run_id"], step["idx"], step["name"], step["outcome"]) == (
        inner,
        0,
        "chat",
        "success",
    )
    assert store.closed == [inner, outer]
    assert [len(await store.calls(run)) for run in (outer, inner)] == [1, 1]


async def test_each_chat_made_inside_a_chat_is_a_step_of_its_own():
    class Asks:
        async def provide(self, branch, instruction):
            if "inner" in str(instruction.rendered):
                return None
            return f"{await branch.chat('inner one')} {await branch.chat('inner two')}"

    store = Kept()
    b = Branch(chat_model=echo, store=store, system="s")
    b.providers.register(Asks())
    await asyncio.wait_for(b.chat("outer"), 5)
    outer, one, two = store.opened
    assert [(s["run_id"], s["idx"]) for s in await store.steps(outer)] == [(one, 0), (two, 1)]


async def test_two_providers_may_both_ask_the_branch_they_are_asked_for():
    class Asks:
        def __init__(self, about):
            self.about = about

        async def provide(self, branch, instruction):
            return (
                None
                if "inner" in str(instruction.rendered)
                else await branch.chat(f"inner {self.about}")
            )

    store = Kept()
    b = Branch(chat_model=echo, store=store, system="s")
    b.providers.register(Asks("one"))
    b.providers.register(Asks("two"))
    await asyncio.wait_for(b.chat("outer"), 5)
    assert b.last_context_report.blocks == ["re: inner one", "re: inner two"]
    outer, one, two = store.opened
    assert [(s["run_id"], s["idx"]) for s in await store.steps(outer)] == [(one, 0), (two, 1)]


async def test_a_chat_on_another_branch_is_no_step_of_the_one_it_is_made_inside():
    store = Kept()
    other = Branch(chat_model=echo, store=store)

    class Asks:
        async def provide(self, branch, instruction):
            return await other.chat("inner")

    b = Branch(chat_model=repeats, store=store, system="s")
    b.providers.register(Asks())
    assert "re: inner" in await asyncio.wait_for(b.chat("outer"), 5)
    outer, inner = store.opened
    assert await store.steps(outer) == []
    assert (await store.result(inner))["actor"] == f"branch-{other.id}"


async def test_a_branch_stays_taken_until_every_call_made_inside_has_ended():
    gate = Gate()
    started = []

    class Starts:
        async def provide(self, branch, instruction):
            if "outer" in str(instruction.rendered):
                started.append(asyncio.create_task(branch.chat("inner")))

    async def backend(view):
        return await gate(view) if "inner" in view[-1].content else echo(view)

    store = Kept()
    b = Branch(chat_model=backend, store=store, system="s")
    b.providers.register(Starts())
    await b.chat("outer")
    after = asyncio.create_task(b.chat("after"))
    await settle()
    assert len(store.opened) == 2  # the next call waits for the one inside
    gate.free.set()
    await started[0]
    assert "after" in await asyncio.wait_for(after, 5)
    outer, inner, last = store.opened
    assert [s["run_id"] for s in await store.steps(outer)] == [inner]
    assert await store.outcomes() == ["success"] * 3
    assert await store.steps(last) == []


async def test_a_task_that_outlives_its_chat_makes_calls_of_its_own():
    go = asyncio.Event()
    started = []

    async def later(branch):
        await go.wait()
        return await branch.chat("later")

    class Starts:
        async def provide(self, branch, instruction):
            if "outer" in str(instruction.rendered):
                started.append(asyncio.create_task(later(branch)))

    store = Kept()
    b = Branch(chat_model=echo, store=store, system="s")
    b.providers.register(Starts())
    await b.chat("outer")
    go.set()
    assert "later" in await asyncio.wait_for(started[0], 5)
    assert await store.steps(store.opened[0]) == []


async def test_a_call_cancelled_while_it_waits_has_opened_no_run():
    gate, store = Gate(), Kept()
    b = Branch(chat_model=gate, store=store)
    first = asyncio.create_task(b.chat_and_record("one"))
    await settle()
    second = asyncio.create_task(b.chat_and_record("two"))
    third = asyncio.create_task(b.chat_and_record("three"))
    await settle()
    second.cancel()
    with pytest.raises(asyncio.CancelledError):
        await second
    gate.free.set()
    await first, await third
    assert texts(b) == ["one", "re: one", "three", "re: three"]
    assert await store.outcomes() == ["success", "success"]


async def test_a_call_cancelled_while_it_runs_ends_its_run_and_frees_the_branch():
    gate, store = Gate(), Kept()
    b = Branch(chat_model=gate, store=store)
    call = asyncio.create_task(b.chat_and_record("one"))
    await settle()
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    assert await store.outcomes() == ["cancelled"]
    (told,) = b.actor.bus.events("model.answered")
    assert (told.payload["status"], told.payload["error"]) == ("error", "CancelledError")
    assert len(b.messages) == 0
    gate.free.set()
    assert await asyncio.wait_for(b.chat_and_record("two"), 5) == "re: two"
    assert texts(b) == ["two", "re: two"]


async def test_a_request_that_cannot_be_made_ends_its_run_and_calls_no_model():
    asked, store = [], Kept()
    b = Branch(chat_model=asked.append, store=store)
    with pytest.raises(Exception, match=str(b.id)):
        await b.chat("Hi", progression=[b.id])
    assert (asked, await store.calls(store.opened[0])) == ([], [])
    assert store.closed == store.opened
    assert await store.outcomes() == ["failed"]
    b.chat_model = echo
    assert await b.chat("Hi") == "re: Hi"


# --- what the model did -----------------------------------------------------------------------


async def test_what_a_backend_raises_is_the_cause_of_the_error():
    store = Kept()
    down = ConnectionError("the provider is down")

    def backend(view):
        raise down

    b = Branch(chat_model=backend, store=store)
    with pytest.raises(ExecutionError, match="API call failed: the provider is down") as raised:
        await b.chat_and_record("Hi")
    assert raised.value.__cause__ is down
    assert await store.outcomes() == ["failed"]
    (call,) = await store.calls(store.opened[0])
    assert (call["status"], "the provider is down" in call["error"]) == ("failed", True)


@pytest.mark.parametrize(
    "kind, details",
    [("rate_limit", {"status": 429}), ("bad_request", {"status": 400}), ("timeout", {})],
)
async def test_the_error_of_a_call_has_the_status_the_server_refused_it_with(kind, details):
    b = Branch(chat_model=scripted_imodel([ErrorResponse(kind=kind)]))
    with pytest.raises(ExecutionError, match="API call failed") as raised:
        await b.chat("Hi")
    assert raised.value.details == details


async def test_an_answer_cut_at_the_output_limit_is_still_the_answer():
    b = Branch(chat_model=lambda view: Reply("half an ans", limited=True))
    assert await b.chat_and_record("Hi") == "half an ans"


async def test_a_blank_answer_says_what_there_was_of_one():
    b = Branch(chat_model=lambda view: " \n")
    _, answer = await b.chat("Hi", return_ins_res_message=True)
    assert answer.metadata["reply_evidence"] == {"text_present": True, "tool_call": False}


async def test_the_record_of_a_call_holds_what_it_took_and_nothing_that_was_sent():
    b = Branch(chat_model=lambda view: Reply("ok", prompt_tokens=7, cost=0.5))
    _, answer = await b.chat("a long private question", return_ins_res_message=True)
    (call,) = await b.actor.store.calls(answer.metadata["run"])
    assert (call["status"], call["tokens_in"], call["cost"]) == ("ok", 7, 0.5)
    assert "private" not in str(call)
    said = answer.metadata["model_response"]
    assert (said["usage"], said["total_cost_usd"]) == ({"prompt_tokens": 7}, 0.5)


async def test_what_a_backend_said_of_one_call_is_not_said_of_the_next():
    class Counts:
        def __init__(self):
            self.calls = []

        def __call__(self, view):
            if not self.calls:
                self.calls.append({"usage": {"prompt_tokens": 7}})
            return "ok"

    b = Branch(chat_model=Counts())
    said = [(await b.chat(word, return_ins_res_message=True))[1] for word in ("First", "Second")]
    first, second = (answer.metadata["model_response"] for answer in said)
    assert first["usage"] == {"prompt_tokens": 7} and "usage" not in second


async def test_the_end_of_a_call_nobody_counted_is_told_without_a_count():
    b = Branch(chat_model=echo)
    await b.chat("Hi")
    (told,) = b.actor.bus.events("model.answered")
    assert told.payload["tokens"] is None


async def test_the_end_of_a_call_is_told_with_its_tokens_and_time():
    b = Branch(chat_model=lambda view: Reply("ok", prompt_tokens=7))
    await b.chat("Hi")
    (told,) = b.actor.bus.events("model.answered")
    assert told.payload["tokens"] == {"input_tokens": 7, "output_tokens": 0}
    assert told.payload["latency_ms"] >= 0


# --- the model --------------------------------------------------------------------------------


def test_a_model_is_given_the_ways_1x_takes_it():
    model = iModel("openai", model="gpt-4.1-mini")
    assert Branch(chat_model=model).chat_model is model
    named = Branch(chat_model="openai/gpt-4.1-mini").chat_model
    assert (named.provider, named.model) == ("openai", "gpt-4.1-mini")
    described = Branch(chat_model=model.to_dict()).chat_model
    assert (described.id, described.model) == (model.id, model.model)
    assert Branch(chat_model=echo).chat_model is echo


def test_the_parse_model_is_the_chat_model_unless_one_is_given():
    b = Branch(chat_model=echo)
    assert b.parse_model is echo
    b.parse_model = "openai/gpt-4.1-mini"
    assert b.parse_model.model == "gpt-4.1-mini"
    assert b.chat_model is echo


def test_the_settings_model_is_made_once_and_only_when_it_is_used():
    b = Branch()
    other = b.clone()
    assert b._models._held["chat"]._model is None and b._models._held["parse"] is None
    assert b.chat_model is b.chat_model is other.chat_model
    assert b.parse_model is b.chat_model


@pytest.mark.parametrize("wrong", [7, ["openai"], object()])
def test_anything_else_is_no_model(wrong):
    with pytest.raises(TypeError, match="a model is an iModel"):
        Branch(chat_model=wrong)


@pytest.mark.parametrize("fails", [False, True])
async def test_a_model_learns_from_each_call_made_with_it(monkeypatch, fails):
    def backend(view):
        backend._input_scale = 1.5  # how much more this provider counts than was thought
        if fails:
            raise ValueError("too long")
        return "ok"

    model = iModel("openai", model="gpt-4.1-mini", api_key=KEY)
    monkeypatch.setattr(model, "backend", lambda options=None: backend)
    try:
        await Branch(chat_model=model).chat("Hi")
    except ExecutionError:
        assert fails
    assert model._input_scale == 1.5


class Mute:
    def __call__(self, view):
        return "ok"


@pytest.mark.parametrize("model", ["gpt-4.1-mini", "@cf/meta/llama-3-8b", "a model of mine", None])
async def test_a_models_name_is_told_as_it_is(model):
    def backend(view):
        return "ok"

    backend.model = model
    b = Branch(chat_model=backend)
    await b.chat("Hi")
    assert [e.payload["model"] for e in b.actor.bus.events("model.asked")] == [model]


@pytest.mark.parametrize("model", [echo, Mute()])
async def test_the_store_names_a_model_without_a_name_after_what_the_program_gave(model):
    b = Branch(chat_model=model)
    await b.chat("Hi")
    started = b.actor.bus.events("run.started")[-1]
    (call,) = await b.actor.store.calls(started.payload["run"])
    assert call["model"] == ("echo" if model is echo else "Mute")


async def test_a_model_given_with_a_chat_answers_that_chat_alone():
    b = Branch(chat_model=echo)
    assert await b.chat("Hi", chat_model=lambda view: "another") == "another"
    assert await b.chat("Hi", imodel=lambda view: "another") == "another"
    with pytest.raises(TypeError, match="both chat_model= and imodel="):
        await b.chat("Hi", chat_model=echo, imodel=echo)
    assert await b.chat("Hi") == "re: Hi"


async def test_a_backend_takes_no_options_from_a_chat():
    b = Branch(chat_model=echo)
    with pytest.raises(TypeError, match="temperature: a backend given as the model"):
        await b.chat("Hi", temperature=0)
    assert await b.chat("Hi") == "re: Hi"


def test_an_argument_a_branch_does_not_have_is_refused():
    with pytest.raises(ValidationError, match="imodels"):
        Branch(chat_model=echo, imodels={})


class Server:
    """The provider's end of a request: it keeps each body, and counts the requests open at one time."""

    def __init__(self):
        self.bodies, self.most, self._open = [], 0, 0

    async def __call__(self, request):
        self.bodies.append(json.loads(request.content))
        self._open += 1
        self.most = max(self.most, self._open)
        await asyncio.sleep(0.01)
        self._open -= 1
        said = {
            "choices": [{"message": {"content": "hello"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 9, "completion_tokens": 2},
        }
        return httpx.Response(200, json=said)


@pytest.fixture
def server(monkeypatch):
    made = Server()
    answer_with(monkeypatch, made)
    return made


async def test_a_named_model_is_asked_over_http_with_its_options_and_the_chats(server):
    model = iModel("openrouter", model="made/up", api_key=KEY, temperature=0.5)
    b = Branch(chat_model=model, system="You count.")
    assert await b.chat_and_record("Hi") == "hello"
    assert await b.chat("More", temperature=0, seed=3) == "hello"
    first, second = server.bodies
    assert (first["model"], first["temperature"], "seed" in first) == ("made/up", 0.5, False)
    assert (second["temperature"], second["seed"]) == (0, 3)
    assert [m["role"] for m in second["messages"]] == ["system", "user", "assistant", "user"]
    answer = b.messages[-1].metadata
    assert answer["model_response"]["usage"]["completion_tokens"] == 2
    calls = await b.actor.store.calls(answer["run"])
    assert [call["model"] for call in calls] == ["made/up"]
    assert KEY not in str((calls, b.to_dict()))


async def test_a_models_limit_holds_across_the_branches_that_use_it(server):
    model = iModel("openrouter", model="made/up", api_key=KEY, concurrency_limit=2)
    await asyncio.gather(*(Branch(chat_model=model).chat("Hi") for _ in range(8)))
    assert (len(server.bodies), server.most) == (8, 2)
    free = iModel("openrouter", model="made/up", api_key=KEY)
    await asyncio.gather(*(Branch(chat_model=free).chat("Hi") for _ in range(8)))
    assert server.most > 2


# --- what a Branch holds ----------------------------------------------------------------------


async def test_the_context_report_is_the_tasks_own():
    class Names:
        async def provide(self, branch, instruction):
            return "one" if "one" in str(instruction.rendered) else "two"

    b = Branch(chat_model=echo, system="s")
    b.providers.register(Names())
    done = asyncio.Event()

    async def first():
        await b.chat("one")
        await done.wait()
        return b.last_context_report.blocks

    async def second():
        await b.chat("two")
        done.set()
        return b.last_context_report.blocks

    assert await asyncio.gather(first(), second()) == [["one"], ["two"]]
    assert b.last_context_report.blocks == ["two"]  # of any task, when this one made no chat


async def test_a_branch_dropped_is_collected_with_its_actor_and_its_record():
    b = Branch(chat_model=echo)
    await b.chat_and_record("Hi")
    held = [weakref.ref(x) for x in (b, b._actor, b._actor.store)]
    del b
    gc.collect()
    assert [ref() for ref in held] == [None, None, None]


def test_what_is_loaded_waits_until_it_is_used():
    script = """
import asyncio, sys
from lionagi.conversation.branch import Branch
def loaded(*names):
    return sorted({m for m in sys.modules for n in names if m == n or m.startswith(n + ".")})
old = ("lionagi.service", "lionagi.session")
b = Branch(chat_model=lambda view: "ok", system="s")
print(loaded("lionagi.runtime", "lionagi.backends", *old))
print(asyncio.run(b.chat("Hi")), loaded(*old))
"""
    ran = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)
    assert ran.stdout == "[]\nok []\n", ran.stderr
