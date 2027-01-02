import asyncio
import json

import httpx
import pytest
from pydantic import BaseModel

from lionagi import Branch
from lionagi._errors import ExecutionError
from lionagi.backends import OpenRouter, OpenRouterError, _call, _transport
from lionagi.backends import openrouter as mod
from lionagi.runtime import Actor, Exhausted, Message, Profile, RunRequest
from lionagi.runtime.checkpoint import entry_of, entry_row
from lionagi.runtime.lndl import parse
from tests.wire import CutBody, answer_with


@pytest.fixture(autouse=True)
def _key(monkeypatch):
    # read by the default credential provider once per call, before any request
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-made-up")


def _answers(*replies):
    it = iter(replies)

    async def post(payload, key, timeout, *_, stream=None):
        r = next(it)
        if isinstance(r, Exception):
            raise r
        return r

    return post


def _ok(text, finish="stop"):
    return {
        "choices": [{"message": {"content": text}, "finish_reason": finish}],
        "usage": {"cost": 0.001},
    }


def test_an_errored_choice_is_retried_and_the_attempt_count_recorded(monkeypatch):
    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    monkeypatch.setattr(mod, "_post", _answers(_ok("", finish="error"), _ok("fine")))
    backend = OpenRouter(model="m", retries=2)
    text = asyncio.run(backend([Message("user", "hi")]))
    assert text == "fine"
    assert backend.calls[-1]["attempts"] == 2
    assert backend.calls[-1]["duration_api_ms"] >= 0


@pytest.mark.parametrize(
    "raised", [httpx.ConnectError, httpx.ReadError, httpx.RemoteProtocolError, httpx.ReadTimeout]
)
def test_a_connection_that_fails_is_a_transient_request_failure(monkeypatch, raised):
    def fail(req):
        raise raised("gone")

    answer_with(monkeypatch, fail)
    with pytest.raises(OpenRouterError, match=f"request failed: {raised.__name__}: gone") as e:
        asyncio.run(mod._post(b"{}", "sk-or-made-up", 5.0))
    assert _call._transient(str(e.value))


def test_a_response_cut_mid_body_is_a_transient_request_failure(monkeypatch):
    answer_with(monkeypatch, lambda req: httpx.Response(200, stream=CutBody()))
    with pytest.raises(OpenRouterError, match="request failed: RemoteProtocolError") as e:
        asyncio.run(mod._post(b"{}", "sk-or-made-up", 5.0))
    assert _call._transient(str(e.value))


def test_a_transient_http_error_is_retried_but_a_client_error_is_not(monkeypatch):
    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    monkeypatch.setattr(mod, "_post", _answers(OpenRouterError("HTTP 503: busy"), _ok("ok")))
    assert asyncio.run(OpenRouter(model="m", retries=1)([Message("user", "hi")])) == "ok"
    monkeypatch.setattr(mod, "_post", _answers(OpenRouterError("HTTP 400: bad"), _ok("never")))
    with pytest.raises(OpenRouterError, match="HTTP 400"):
        asyncio.run(OpenRouter(model="m", retries=3)([Message("user", "hi")]))


def test_a_native_tool_call_answer_is_the_models_turn_as_text_and_is_not_retried(monkeypatch):
    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    tag = 'lact r1>read_file(path="a.py")</lact>'
    calls = [{"id": "c1", "type": "function", "function": {"name": tag, "arguments": "{}"}}]
    reply = {
        "choices": [
            {"message": {"content": "", "tool_calls": calls}, "finish_reason": "tool_calls"}
        ],
        "usage": {},
    }
    monkeypatch.setattr(mod, "_post", _answers(reply, _ok("never")))
    backend = OpenRouter(model="m", retries=3)
    text = asyncio.run(backend([Message("user", "hi")]))
    assert (
        text == "<" + tag
    )  # the model's `<` is where the provider cut; the loop reads it as a program
    call = backend.calls[-1]
    assert (
        call["attempts"] == 1
        and call["finish_reason"] == "tool_calls"
        and call["tool_calls"] == calls
    )


def test_a_native_tool_call_beside_text_runs_with_what_the_text_asks(monkeypatch, store):
    # no tools were offered: both halves are the model's turn, and neither is dropped
    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    calls = [
        {"id": "c1", "type": "function", "function": {"name": "run", "arguments": '{"cmd": "ls"}'}}
    ]
    mixed = {
        "choices": [
            {
                "message": {
                    "content": "<lvar v1>kept</lvar>\n<lact t>run(cmd=*v1)</lact>",
                    "tool_calls": calls,
                },
                "finish_reason": "tool_calls",
            }
        ],
        "usage": {},
    }
    monkeypatch.setattr(mod, "_post", _answers(mixed, _ok("fine")))
    backend = OpenRouter(model="m", retries=3)
    actor, ran = Actor("mixed-channels", store=store), []

    class Run(BaseModel):
        cmd: str

    @actor.handler(Run)
    async def run_(req: Run, ctx) -> str:
        ran.append(req.cmd)
        return "ran"

    run = asyncio.run(actor.run(Profile("p"), RunRequest(inputs=("go",), max_turns=2), backend))
    first, _ = backend.calls
    assert first["attempts"] == 1 and first["tool_calls"] == calls
    assert sorted(ran) == ["kept", "ls"]
    # resumed from the record or from the chat log, the turn declares what it declared
    for history in (run.record.entries, tuple(entry_of(entry_row(e)) for e in run.record.entries)):
        resumed = asyncio.run(
            actor.run(Profile("p"), RunRequest(history=history, max_turns=1), lambda messages: "ok")
        )
        assert resumed.values["v1"] == run.values["v1"]


def test_a_chat_that_gets_a_call_beside_its_text_has_both(monkeypatch):
    call = {
        "id": "c1",
        "type": "function",
        "function": {"name": "run", "arguments": '{"cmd": "ls"}'},
    }
    message = {"content": "Let me look.", "tool_calls": [call]}
    mixed = {"choices": [{"message": message, "finish_reason": "tool_calls"}], "usage": {}}
    monkeypatch.setattr(mod, "_post", _answers(mixed))
    answer = asyncio.run(Branch(chat_model=OpenRouter(model="m")).chat("hi"))
    said, written = answer.split("\n")
    assert said == "Let me look." and written.startswith("<lact auto_")
    assert written.endswith(">run(cmd='ls')</lact>")


def test_the_backend_rewrites_native_markup_and_a_swallowed_closer_before_the_parser(monkeypatch):
    # the parser knows no provider: the markup is read here, in the text and in a rebuilt native call
    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    wrapped = (
        "<｜DSML｜ calls>\n"
        '<｜DSML｜ invoke name="lact a9>read_file(path="t/m.py")</｜DSML｜ parameter>\n</｜DSML｜ invoke>\n'
        "</｜DSML｜ calls>"
    )
    swallowed = [{"function": {"name": wrapped.split('name="', 1)[1], "arguments": "{}"}}]
    native = {
        "choices": [
            {"message": {"content": "", "tool_calls": swallowed}, "finish_reason": "tool_calls"}
        ]
    }
    monkeypatch.setattr(mod, "_post", _answers(_ok(wrapped), native))
    backend = OpenRouter(model="m")
    for _ in range(2):
        text = asyncio.run(backend([Message("user", "hi")]))
        program = parse(text)
        assert "｜DSML｜" not in text and not program.problems
        assert [(la.alias, la.name, la.args) for la in program.lacts] == [
            ("a9", "read_file", {"path": "t/m.py"})
        ]


def test_a_blank_answer_keeps_the_whole_message_for_the_record(monkeypatch):
    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    blank = {
        "choices": [
            {
                "message": {"content": "  \n", "reasoning": "hm"},
                "finish_reason": None,
                "native_finish_reason": "x",
            }
        ],
        "usage": {},
    }
    monkeypatch.setattr(mod, "_post", _answers(blank, _ok("fine")))
    backend = OpenRouter(model="m", retries=2)
    assert asyncio.run(backend([Message("user", "hi")])) == "  \n"  # whitespace is the model's turn
    call = backend.calls[-1]
    assert (
        call["message"] == {"content": "  \n", "reasoning": "hm"}
        and call["native_finish_reason"] == "x"
    )
    assert asyncio.run(backend([Message("user", "hi")])) == "fine"
    assert "message" not in backend.calls[-1]


def test_a_finished_answer_with_nothing_in_it_is_sampled_again_then_handed_over_blank(monkeypatch):
    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    nothing = {
        "choices": [{"message": {"content": None, "reasoning": None}, "finish_reason": "stop"}],
        "usage": {"completion_tokens": 81},
    }
    monkeypatch.setattr(mod, "_post", _answers(nothing, _ok("fine")))
    backend = OpenRouter(model="m", retries=2)
    assert asyncio.run(backend([Message("user", "hi")])) == "fine"
    assert backend.calls[-1]["attempts"] == 2
    monkeypatch.setattr(mod, "_post", _answers(nothing, nothing, nothing, _ok("never")))
    assert asyncio.run(backend([Message("user", "hi")])) == ""  # the loop is told, the run goes on
    call = backend.calls[-1]
    assert call["attempts"] == 3 and call["message"] == {"content": None, "reasoning": None}


def test_retries_exhausted_names_the_count(monkeypatch):
    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    monkeypatch.setattr(mod, "_post", _answers(_ok("", "error"), _ok("", "error")))
    with pytest.raises(OpenRouterError, match="after 2 attempts"):
        asyncio.run(OpenRouter(model="m", retries=1)([Message("user", "hi")]))


@pytest.mark.parametrize(
    "finish", ["content_filter", "error", "insufficient_system_resource", "aborted"]
)
def test_an_answer_the_provider_broke_off_is_sampled_again_and_never_taken_for_the_whole(
    monkeypatch, finish
):
    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    half = _ok("The first ha", finish)
    monkeypatch.setattr(mod, "_post", _answers(half, _ok("The whole."), half))
    assert asyncio.run(OpenRouter(model="m", retries=1)([Message("user", "hi")])) == "The whole."
    backend = OpenRouter(model="m", retries=0)
    with pytest.raises(
        OpenRouterError, match=f"^no whole answer after 1 attempts, finish_reason={finish}$"
    ):
        asyncio.run(backend([Message("user", "hi")]))
    assert backend.calls[-1]["message"] == {"content": "The first ha"}
    assert backend.calls[-1]["total_cost_usd"] == 0.001


def test_what_a_choice_says_of_its_error_is_told(monkeypatch):
    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    broke = _ok("The first ha", "stop")
    broke["choices"][0]["error"] = {"code": 502, "message": "upstream gave up"}
    monkeypatch.setattr(mod, "_post", _answers(broke))
    with pytest.raises(OpenRouterError, match="finish_reason=stop, error 502: upstream gave up$"):
        asyncio.run(OpenRouter(model="m", retries=0)([Message("user", "hi")]))


def test_an_ending_of_a_servers_own_is_no_fault(monkeypatch):
    monkeypatch.setattr(mod, "_post", _answers(_ok("fine", "eos")))
    assert asyncio.run(OpenRouter(model="m", retries=0)([Message("user", "hi")])) == "fine"


@pytest.mark.parametrize("text", [None, "The first ha"])
async def test_an_answer_the_model_declined_is_an_error_with_its_words_and_is_asked_once(
    monkeypatch, text
):
    declined = _ok(text)
    declined["choices"][0]["message"]["refusal"] = "I cannot help with that."
    monkeypatch.setattr(mod, "_post", _answers(declined))
    backend = OpenRouter(model="m", retries=4)
    with pytest.raises(ExecutionError, match="declined: I cannot help with that") as raised:
        await Branch(chat_model=backend).chat("hi")
    assert raised.value.details["declined"] is True
    assert raised.value.__cause__.declined is True
    (call,) = backend.calls
    assert call["attempts"] == 1 and call["total_cost_usd"] == 0.001
    assert call["message"]["refusal"] == "I cannot help with that."


class _NoSleep:
    """asyncio with an instant sleep, so the backoff does not slow the suite."""

    @staticmethod
    async def sleep(_seconds):
        return None

    @staticmethod
    async def to_thread(fn, *args):
        return fn(*args)


def test_thinking_off_rides_in_the_body_and_reasoning_tokens_are_read_back(monkeypatch):
    seen = []

    async def post(payload, key, timeout, *_, stream=None):
        seen.append(json.loads(payload))
        return {
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {"completion_tokens": 9, "completion_tokens_details": {"reasoning_tokens": 7}},
        }

    monkeypatch.setattr(mod, "_post", post)
    off = OpenRouter(model="m", reasoning={"enabled": False}, stop=["<system turn="])
    asyncio.run(off([Message("user", "hi")]))
    assert seen[-1]["reasoning"] == {"enabled": False} and seen[-1]["stop"] == ["<system turn="]
    assert off.calls[-1]["usage"]["reasoning_output_tokens"] == 7
    asyncio.run(OpenRouter(model="m")([Message("user", "hi")]))
    assert "reasoning" not in seen[-1]  # nothing sent means the provider's default, not a denial


def test_a_sampled_again_answers_bill_is_kept_in_the_envelope(monkeypatch):
    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    nothing = {
        "choices": [{"message": {"content": None}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 80, "cost": 0.25},
    }
    fine = {
        "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 10, "cost": 0.10},
    }
    monkeypatch.setattr(mod, "_post", _answers(nothing, fine))
    backend = OpenRouter(model="m", retries=1)
    reply = asyncio.run(backend([Message("user", "hi")]))
    call = backend.calls[-1]
    assert reply == "ok" and reply.cost == call["total_cost_usd"]
    assert call["attempts"] == 2 and call["total_cost_usd"] == pytest.approx(0.35)
    assert call["usage"]["output_tokens"] == 90 and call["usage"]["input_tokens"] == 200
    assert [u["cost"] for u in call["attempt_usage"]] == [0.25, 0.10]


def test_a_reply_says_what_its_call_cost_and_none_when_the_provider_did_not(monkeypatch):
    unsaid = {"choices": [{"message": {"content": "b"}, "finish_reason": "stop"}], "usage": {}}
    monkeypatch.setattr(mod, "_post", _answers(_ok("a"), unsaid))
    backend = OpenRouter(model="m")
    first, second = (asyncio.run(backend([Message("user", "hi")])) for _ in range(2))
    assert (first, first.cost) == ("a", 0.001)
    assert (second, second.cost) == ("b", None)


def test_a_run_ends_once_its_calls_have_cost_its_budget(monkeypatch):
    monkeypatch.setattr(mod, "_post", _answers(*[_ok("still thinking")] * 3))
    request = RunRequest(inputs=("go",), max_turns=5, cost_budget=0.0015)
    run = asyncio.run(Actor("a").run(Profile("p"), request, OpenRouter(model="m")))
    assert run.outcome == Exhausted(2, "cost") and run.cost == pytest.approx(0.002)


def test_a_call_that_fails_after_a_billed_attempt_keeps_the_bill(monkeypatch):
    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    nothing = {
        "choices": [{"message": {"content": None}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 80, "cost": 0.25},
    }
    monkeypatch.setattr(mod, "_post", _answers(nothing, OpenRouterError("HTTP 503: still down")))
    backend = OpenRouter(model="m", retries=1)
    with pytest.raises(OpenRouterError, match="503"):
        asyncio.run(backend([Message("user", "hi")]))
    call = backend.calls[-1]  # the provider billed the blank attempt; the failure keeps that bill
    assert call["error"] == "HTTP 503: still down" and call["attempts"] == 2
    assert call["total_cost_usd"] == pytest.approx(0.25) and call["usage"]["output_tokens"] == 80
    assert [u["cost"] for u in call["attempt_usage"]] == [0.25]


def test_http200_auth_error_is_not_empty_completion_or_retry(monkeypatch):
    # a 200 whose body is the provider's error was read as an empty choice and sampled
    # again; its own code says what it is, and a 401 is not transient whatever its prose says
    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    posts = []

    async def post(payload, key, timeout, *_, stream=None):
        posts.append(json.loads(payload))
        return {"error": {"code": 401, "message": "Request timed out while checking the API key"}}

    monkeypatch.setattr(mod, "_post", post)
    backend = OpenRouter(model="m", retries=4)
    with pytest.raises(OpenRouterError) as e:
        asyncio.run(backend([Message("user", "hi")]))
    assert len(posts) == 1
    assert "401: Request timed out while checking the API key" in str(e.value)
    call = backend.calls[-1]  # the answer came back; nothing on it said what it cost
    assert call["attempts"] == 1 and call["error"] == str(e.value)
    assert call["total_cost_usd"] is None and call["cost_complete"] is False


def test_a_refusal_before_any_billed_attempt_lands_an_envelope_with_a_complete_zero(monkeypatch):
    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    monkeypatch.setattr(mod, "_post", _answers(OpenRouterError("HTTP 401: no such key")))
    backend = OpenRouter(model="m", retries=4)
    with pytest.raises(OpenRouterError):
        asyncio.run(backend([Message("user", "hi")]))
    (call,) = backend.calls
    assert call["error"] == "HTTP 401: no such key" and call["attempts"] == 1
    assert call["total_cost_usd"] == 0.0 and call["cost_complete"] is True
    # nothing was sent, so the usage is whole and empty: no figure, and no figure missing
    assert call["attempt_usage"] == [] and call["usage"]["prompt_tokens"] is None
    assert call["usage_complete"] is True


def test_an_attempt_that_reported_no_counts_leaves_the_sum_marked_partial(monkeypatch):
    # a blank answer that reported its counts, then one that reported none: the sum is the first
    # attempt's alone and says so, where the old sum read the second as a billed zero
    counted = {**_ok("", finish="error"), "usage": {"prompt_tokens": 30, "completion_tokens": 7}}
    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    monkeypatch.setattr(mod, "_post", _answers(counted, _ok("fine")))
    backend = OpenRouter(model="m", retries=1)
    assert asyncio.run(backend([Message("user", "hi")])) == "fine"
    (call,) = backend.calls
    assert call["usage"]["prompt_tokens"] == 30 and call["usage"]["output_tokens"] == 7
    assert call["usage_complete"] is False
    monkeypatch.setattr(mod, "_post", _answers(_ok("also fine")))
    alone = OpenRouter(model="m", retries=0)
    asyncio.run(alone([Message("user", "hi")]))
    (call,) = alone.calls
    assert call["usage"]["prompt_tokens"] is None and call["usage"]["input_tokens"] is None
    assert call["usage_complete"] is False


def _billed_blank():
    return {
        "choices": [{"message": {"content": None}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 80, "cost": 0.25},
    }


@pytest.mark.parametrize("second", ["structured", "malformed"])
def test_error_after_billed_response_retains_usage_and_error(monkeypatch, second):
    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    if second == "structured":
        error = {
            "error": {"code": 400, "message": "context length exceeded"},
            "usage": {"cost": 0.01},
        }
        monkeypatch.setattr(mod, "_post", _answers(_billed_blank(), error, error, error))
        said, costs, complete = "400: context length exceeded", [0.25, 0.01], True
    else:
        bodies = iter([json.dumps(_billed_blank()).encode(), b"<html>upstream proxy</html>"])

        answer_with(monkeypatch, lambda req: httpx.Response(200, content=next(bodies)))
        said, costs, complete = (
            "unreadable response body: <html>upstream proxy</html>",
            [0.25, None],
            False,
        )
    backend = OpenRouter(model="m", retries=3 if second == "structured" else 1)
    with pytest.raises(OpenRouterError) as e:
        asyncio.run(backend([Message("user", "hi")]))
    assert said in str(e.value)
    call = backend.calls[-1]
    assert call["error"] == str(e.value) and call["attempts"] == 2
    assert [u.get("cost") for u in call["attempt_usage"]] == costs
    assert call["total_cost_usd"] == pytest.approx(sum(c for c in costs if c is not None))
    assert call["usage"]["output_tokens"] == 80 and call["cost_complete"] is complete


def test_a_transient_error_body_is_retried_and_its_usage_kept(monkeypatch):
    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    busy = {"error": {"code": 502, "message": "upstream busy"}, "usage": {"cost": 0.01}}
    monkeypatch.setattr(mod, "_post", _answers(busy, _ok("fine")))
    backend = OpenRouter(model="m", retries=2)
    assert asyncio.run(backend([Message("user", "hi")])) == "fine"
    call = backend.calls[-1]
    assert call["attempts"] == 2 and [u["cost"] for u in call["attempt_usage"]] == [0.01, 0.001]
    assert call["total_cost_usd"] == pytest.approx(0.011)


def test_the_providers_error_reaches_the_raised_error(monkeypatch):
    # the provider's message was dropped
    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    refused = {"error": {"message": "No endpoints found for x/y", "code": 404}}
    monkeypatch.setattr(mod, "_post", _answers(refused))
    with pytest.raises(OpenRouterError) as e:
        asyncio.run(OpenRouter(model="x/y")([]))
    assert "No endpoints found" in str(e.value)


def test_the_reply_carries_the_prompt_count_of_the_attempt_that_answered(monkeypatch):
    # the actor anchors its context figure on this count (lion1 ADR-0009/C2); the envelope's bill sums every
    # attempt, and a sum of two prompts is not the size of either
    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    nothing = {
        "choices": [{"message": {"content": None}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 700, "completion_tokens": 80},
    }
    fine = {
        "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 900, "completion_tokens": 10},
    }
    monkeypatch.setattr(mod, "_post", _answers(nothing, fine))
    backend = OpenRouter(model="m", retries=1)
    text = asyncio.run(backend([Message("user", "hi")]))
    assert text == "ok" and getattr(text, "prompt_tokens", None) == 900
    assert backend.calls[-1]["usage"]["prompt_tokens"] == 1600
    monkeypatch.setattr(mod, "_post", _answers(_ok("again")))
    assert getattr(asyncio.run(backend([Message("user", "hi")])), "prompt_tokens", 0) is None


def test_a_call_cancelled_in_its_backoff_keeps_the_bill_of_the_blank_answer(monkeypatch):
    # a billed blank answer, then a cancel in the sleep before sampling again: the failed envelope
    # was built only on the error paths, so that attempt's cost left no trace on `calls`
    backing_off = asyncio.Event()

    class Blocking(_NoSleep):
        @staticmethod
        async def sleep(_seconds):
            backing_off.set()
            await asyncio.Event().wait()

    blank = {
        "choices": [{"message": {"content": ""}, "finish_reason": "stop"}],
        "usage": {"cost": 0.002},
    }
    monkeypatch.setattr(_call, "asyncio", Blocking)
    monkeypatch.setattr(mod, "_post", _answers(blank, _ok("never")))
    backend = OpenRouter(model="m", retries=2)

    async def main():
        task = asyncio.create_task(backend([Message("user", "hi")]))
        await backing_off.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(main())
    (call,) = backend.calls
    assert (
        call["error"] == "cancelled" and call["total_cost_usd"] == 0.002 and call["cost_complete"]
    )


def test_a_transport_failure_on_every_attempt_lands_one_envelope_with_its_bill_unknown(monkeypatch):
    def eof(req):
        raise httpx.ReadError("EOF occurred in violation of protocol")

    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    answer_with(monkeypatch, eof)
    backend = OpenRouter(model="m", retries=1)
    with pytest.raises(OpenRouterError, match="request failed: ReadError"):
        asyncio.run(backend([Message("user", "hi")]))
    (call,) = backend.calls
    assert call["attempts"] == 2 and call["attempt_usage"] == [{}, {}]
    assert call["total_cost_usd"] is None and call["cost_complete"] is False


@pytest.mark.parametrize("where", ["in the request", "after a billed answer"])
def test_an_unexpected_failure_lands_an_envelope_that_names_only_its_class(monkeypatch, where):
    if where == "in the request":

        async def post(payload, key, timeout, *_, stream=None):
            raise RecursionError("a body nested past the parser, from the provider")

        raised, bill, complete = "RecursionError", None, False
    else:
        post = _answers({"choices": {"not": "a list"}, "usage": {"cost": 0.004}})
        raised, bill, complete = "KeyError", 0.004, True
    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    monkeypatch.setattr(mod, "_post", post)
    backend = OpenRouter(model="m", retries=3)
    with pytest.raises(OpenRouterError) as e:
        asyncio.run(backend([Message("user", "hi")]))
    assert str(e.value) == f"the response could not be read: {raised}"
    (call,) = backend.calls
    assert call["error"] == str(e.value) and call["attempts"] == 1
    assert call["total_cost_usd"] == bill and call["cost_complete"] is complete


def test_a_call_cancelled_in_its_backoff_after_a_refusal_counts_the_request_it_sent(monkeypatch):
    # a 429 bills nothing, so attempts read off the bills said 0 though one request had gone out
    backing_off = asyncio.Event()

    class Blocking(_NoSleep):
        @staticmethod
        async def sleep(_seconds):
            backing_off.set()
            await asyncio.Event().wait()

    monkeypatch.setattr(_call, "asyncio", Blocking)
    monkeypatch.setattr(
        mod, "_post", _answers(OpenRouterError("HTTP 429: slow down"), _ok("never"))
    )
    backend = OpenRouter(model="m", retries=2)

    async def main():
        task = asyncio.create_task(backend([Message("user", "hi")]))
        await backing_off.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(main())
    (call,) = backend.calls
    assert call["error"] == "cancelled" and call["attempts"] == 1
    assert call["total_cost_usd"] == 0.0 and call["cost_complete"] is True


def test_an_echo_of_the_key_in_a_refusal_reaches_neither_the_error_nor_the_envelope(monkeypatch):
    def refuse(req):
        body = b'{"error": "bad key sk-or-made-up"}'
        return httpx.Response(401, content=body)

    answer_with(monkeypatch, refuse)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-made-up")
    backend = OpenRouter(model="m", retries=0)
    with pytest.raises(OpenRouterError) as e:
        asyncio.run(backend([Message("user", "hi")]))
    assert str(e.value) == 'HTTP 401: {"error": "bad key [key]"}'
    (call,) = backend.calls
    assert call["error"] == str(e.value)


_KEY = "sk-or-v1-" + "0123456789abcdef" * 4


def _no_key_window(text: str) -> bool:
    return not any(_KEY[j : j + 8] in text for j in range(len(_KEY) - 7))


@pytest.mark.parametrize(
    "route", ["across the cut", "unreadable body", "url error", "transport", "answer"]
)
def test_an_echo_of_the_key_on_any_route_reaches_neither_the_error_nor_the_envelope(
    monkeypatch, route
):
    # only the refusal body was redacted, and only after its cut: a key across the 500th character, an
    # unreadable answer, the transport's text and a readable answer all carried it to the records
    def urlopen(req):
        if route == "across the cut":
            body = ("x" * 480 + _KEY).encode()
            return httpx.Response(401, content=body)
        if route == "unreadable body":
            return httpx.Response(200, content=f"<html>{_KEY}</html>".encode())
        if route == "url error":
            raise httpx.ConnectError(f"proxy said {_KEY}")
        if route == "transport":
            raise httpx.ReadError(f"reset after {_KEY}")
        answer = _ok("fine")
        answer["echo"] = {f"seen {_KEY}": [_KEY]}
        return httpx.Response(200, content=json.dumps(answer).encode())

    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    answer_with(monkeypatch, urlopen)
    monkeypatch.setenv("OPENROUTER_API_KEY", _KEY)
    backend = OpenRouter(model="m", retries=0)
    if route == "answer":
        assert asyncio.run(backend([Message("user", "hi")])) == "fine"
        assert backend.calls[-1]["key_redacted"] is True
    else:
        with pytest.raises(OpenRouterError) as e:
            asyncio.run(backend([Message("user", "hi")]))
        assert _no_key_window(str(e.value)) and "[key]" in str(e.value)
        assert (
            e.value.__context__ is None
        )  # the replaced exception held the provider's text unredacted
    assert _no_key_window(json.dumps(backend.calls))


@pytest.mark.parametrize("echo", [_KEY, _KEY[20:]])
def test_an_echo_across_the_500th_character_is_redacted_before_the_cut(monkeypatch, echo):
    # cut first, an echo starting at the 494th character kept seven of its characters, under the eight
    # a window matches by
    def refuse(req):
        body = ("x" * 493 + echo).encode()
        return httpx.Response(401, content=body)

    answer_with(monkeypatch, refuse)
    with pytest.raises(OpenRouterError) as e:
        asyncio.run(mod._post(b"{}", _KEY, 5.0))
    assert str(e.value) == "HTTP 401: " + "x" * 493 + "[key]"


def test_an_answer_naming_the_keys_public_start_is_not_rewritten_and_one_past_it_is(monkeypatch):
    said = "Keys look like sk-or-v1-...; the start alone is sk-or-v1"

    def urlopen(req):
        return httpx.Response(200, content=json.dumps(_ok(next(texts))).encode())

    texts = iter([said, f"it was {_KEY[3:20]}"])
    answer_with(monkeypatch, urlopen)
    monkeypatch.setenv("OPENROUTER_API_KEY", _KEY)
    backend = OpenRouter(model="m", retries=0)
    assert asyncio.run(backend([Message("user", "hi")])) == said
    assert "key_redacted" not in backend.calls[-1]
    assert asyncio.run(backend([Message("user", "hi")])) == "it was [key]"
    assert backend.calls[-1]["key_redacted"] is True


def test_a_5xx_whose_body_cannot_be_read_is_still_that_5xx_and_retried(monkeypatch):
    # the body's read raised inside the refusal's handler, so a 503 left as a TimeoutError, unretried
    posts = []

    def urlopen(req):
        posts.append(req)
        if len(posts) < 3:
            return httpx.Response(503, stream=CutBody(httpx.ReadTimeout("timed out")))
        return httpx.Response(200, content=json.dumps(_ok("fine")).encode())

    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    answer_with(monkeypatch, urlopen)
    backend = OpenRouter(model="m", retries=4)
    assert asyncio.run(backend([Message("user", "hi")])) == "fine"
    assert len(posts) == 3 and backend.calls[-1]["attempts"] == 3

    answer_with(monkeypatch, lambda req: httpx.Response(503, stream=CutBody()))
    with pytest.raises(
        OpenRouterError, match=r"^HTTP 503: \(the body could not be read: RemoteProtocolError\)$"
    ):
        asyncio.run(mod._post(b"{}", "sk-or-made-up", 5.0))


@pytest.mark.parametrize(
    "shape", ["content a list", "a count as text", "a tool call as text", "a vast cost"]
)
def test_an_answer_in_a_shape_the_call_cannot_read_is_a_failed_attempt_that_lands_its_envelope(
    monkeypatch, shape
):
    # the envelope was built after the handlers, so a shape that broke it raised with none landed
    answer = _ok("fine")
    if shape == "content a list":
        answer["choices"][0]["message"]["content"] = ["fine"]
    elif shape == "a count as text":
        answer["usage"]["prompt_tokens"] = "12"
    elif shape == "a tool call as text":
        answer["choices"][0]["message"] = {"content": None, "tool_calls": ["run"]}
    else:
        answer["usage"]["cost"] = 10**400
    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    answer_with(monkeypatch, lambda req: httpx.Response(200, content=json.dumps(answer).encode()))
    backend = OpenRouter(model="m", retries=1)
    with pytest.raises(OpenRouterError, match="request failed: unreadable response body"):
        asyncio.run(backend([Message("user", "hi")]))
    (call,) = backend.calls
    assert (
        call["attempts"] == 2 and call["total_cost_usd"] is None and call["cost_complete"] is False
    )

    # past the request, an answer that still breaks the reading lands one envelope with its bill
    monkeypatch.setattr(mod, "_post", _answers({**answer, "usage": {"cost": 0.002}}))
    backend = OpenRouter(model="m", retries=1)
    if shape == "content a list":
        with pytest.raises(
            OpenRouterError, match="^the response could not be read: AttributeError$"
        ):
            asyncio.run(backend([Message("user", "hi")]))
        (call,) = backend.calls
        assert (
            call["attempts"] == 1
            and call["total_cost_usd"] == 0.002
            and call["cost_complete"] is True
        )


def test_a_vast_cost_on_a_blank_answer_is_unread_and_the_retry_lands_one_envelope(monkeypatch):
    # an integer cost of 400 digits passed, and summed with the retry's float it raised in the call and
    # again in its failure path, so no envelope landed
    blank = _ok("")
    blank["usage"]["cost"] = 10**400
    monkeypatch.setattr(_call, "asyncio", _NoSleep)
    answers = iter([blank, _ok("fine")])
    answer_with(
        monkeypatch,
        lambda req: httpx.Response(200, content=json.dumps(next(answers)).encode()),
    )
    backend = OpenRouter(model="m", retries=1)
    assert asyncio.run(backend([Message("user", "hi")])) == "fine"
    (call,) = backend.calls
    assert (
        call["attempts"] == 2 and call["total_cost_usd"] == 0.001 and call["cost_complete"] is False
    )


@pytest.mark.parametrize(
    "refused",
    ["no key", "a key the header cannot take", "a body that cannot be sent", "a malformed view"],
)
def test_a_call_refused_before_any_request_lands_a_known_zero_with_no_attempt(monkeypatch, refused):
    # the key was resolved and the body encoded inside the request, so the envelope counted one
    def urlopen(req):
        raise AssertionError("no request goes out")

    answer_with(monkeypatch, urlopen)
    if refused == "no key":
        monkeypatch.delenv("OPENROUTER_API_KEY")
        backend, said = OpenRouter(model="m"), "OPENROUTER_API_KEY: not in the environment"
    elif refused == "a key the header cannot take":
        # a trailing newline failed inside the request, which counted it as sent
        monkeypatch.setenv("OPENROUTER_API_KEY", _KEY + "\n")
        backend, said = (
            OpenRouter(model="m"),
            f"OPENROUTER_API_KEY in the environment is not {_transport._KEY_FORM}",
        )
    elif refused == "a body that cannot be sent":
        backend, said = (
            OpenRouter(model="m", provider={"order": object()}),
            "the request could not be built: TypeError",
        )
    else:
        # the body was built before the preflight, so a view it could not read raised with no envelope
        backend, said = OpenRouter(model="m"), "the request could not be built: AttributeError"
    view = [object()] if refused == "a malformed view" else [Message("user", "hi")]
    with pytest.raises(OpenRouterError) as e:
        asyncio.run(backend(view))
    assert str(e.value) == said and e.value.__context__ is None
    (call,) = backend.calls
    assert call["attempts"] == 0 and call["total_cost_usd"] == 0.0 and call["cost_complete"] is True
