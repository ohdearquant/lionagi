"""The OpenAI Responses backend (lionagi ADR-0157 D9): the request it sends and how it reads an answer.
What it shares with every backend, the conformance suite holds."""

import asyncio
import json

import httpx
import pytest

from lionagi.backends import CATALOG, ChatCompletionsError, OpenAIResponses
from lionagi.backends import _call as loop
from lionagi.backends import openai_responses as mod
from lionagi.runtime import Message
from tests.wire import answer_with

KEY = "sk-proj-made.up.responses.key.0123456789"


class _Clock:
    """The loop's `asyncio`, its waits kept and not slept."""

    def __init__(self):
        self.waits = []

    async def sleep(self, seconds):
        self.waits.append(seconds)

    @staticmethod
    async def to_thread(fn, *args):
        return fn(*args)


@pytest.fixture
def served(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", KEY)
    monkeypatch.setattr(loop, "asyncio", _Clock())

    def serve(*answers):
        sent = []
        it = iter(answers)

        def send(req):
            sent.append(req)
            return httpx.Response(200, content=json.dumps(next(it)).encode())

        answer_with(monkeypatch, send)
        return sent

    return serve


def _said(*texts, **part):
    return {
        "type": "message",
        "content": [{"type": "output_text", "text": t, **part} for t in texts],
    }


def _answer(*items, status="completed", **more):
    return {"id": "resp_1", "status": status, "output": list(items), **more}


def _call(backend, *messages):
    return asyncio.run(backend(list(messages) or [Message("user", "hi")]))


def test_the_request_carries_the_whole_view_and_asks_for_no_stored_copy(served):
    sent = served(_answer(_said("fine")))
    backend = OpenAIResponses(
        model="gpt-6-luna", max_tokens=900, temperature=0.5, reasoning={"effort": "low"}
    )
    view = [
        Message("system", "the head"),
        Message("user", "go"),
        Message("assistant", "went"),
        Message("system", "a notification"),
    ]
    assert _call(backend, *view) == "fine"
    (req,) = sent
    assert str(req.url) == "https://api.openai.com/v1/responses"
    assert dict(req.headers.items())["authorization"] == f"Bearer {KEY}"
    assert json.loads(req.content) == {
        "model": "gpt-6-luna",
        "input": [
            {"role": "system", "content": "the head"},
            {"role": "user", "content": "go"},
            {"role": "assistant", "content": "went"},
            {"role": "user", "content": "a notification"},
        ],
        "max_output_tokens": 900,
        "store": False,
        "temperature": 0.5,
        "reasoning": {"effort": "low"},
    }
    # and neither is sent where neither was asked for
    assert {"temperature", "reasoning"}.isdisjoint(OpenAIResponses(model="m").body([]))


@pytest.mark.parametrize(
    "setting",
    [
        {"provider": {"order": ["DeepSeek"]}},
        {"stop": ["END"]},
        {"url": "https://api.example.com/v1/responses"},
        {"routing": True},
        {"limit_field": "max_completion_tokens"},
    ],
    ids=lambda s: next(iter(s)),
)
def test_a_setting_the_protocol_does_not_take_is_refused_when_the_backend_is_built(setting):
    (name,) = setting
    with pytest.raises(ValueError, match=f"OpenAIResponses does not take {name}$"):
        OpenAIResponses(model="m", **setting)


def test_the_key_goes_to_openai_alone_even_where_the_url_is_set_afterwards(served):
    sent = served(_answer(_said("fine")))
    backend = OpenAIResponses(model="m")
    backend.url = "https://api.example.com/v1/responses"
    _call(backend)
    assert [str(r.url) for r in sent] == [mod.URL]


def test_the_text_is_every_messages_in_order_and_other_items_are_passed_over(served):
    served(
        _answer(
            {"type": "reasoning", "summary": [{"type": "summary_text", "text": "a thought"}]},
            _said("Looking", " first."),
            {"type": "web_search_call", "status": "completed"},
            _said(""),
            _said("<lvar v>x</lvar>"),
        )
    )
    assert _call(OpenAIResponses(model="m")) == "Looking first.\n<lvar v>x</lvar>"


def test_the_envelope_holds_the_counts_and_what_names_the_response(served):
    served(
        _answer(
            _said("fine"),
            model="gpt-6-luna-2026-10-01",
            instructions="the request, said again",
            usage={
                "input_tokens": 100,
                "input_tokens_details": {"cached_tokens": 60},
                "output_tokens": 40,
                "output_tokens_details": {"reasoning_tokens": 25},
                "total_tokens": 140,
            },
        )
    )
    backend = OpenAIResponses(model="m")
    assert _call(backend).prompt_tokens == 100
    (call,) = backend.calls
    assert call["id"] == "resp_1" and call["model"] == "gpt-6-luna-2026-10-01"
    assert "instructions" not in call
    usage = call["usage"]
    assert usage["input_tokens"] == 40 and usage["cache_read_input_tokens"] == 60
    assert usage["output_tokens"] == 40 and usage["reasoning_output_tokens"] == 25
    assert call["usage_complete"] is True
    # OpenAI prices nothing on the response, so the cost is unknown and never a zero
    assert call["total_cost_usd"] is None and call["cost_complete"] is False


def test_an_answer_the_model_declined_is_an_error_with_its_words_and_is_asked_once(served):
    refused = {"type": "message", "content": [{"type": "refusal", "refusal": "I cannot."}]}
    sent = served(_answer(_said("The first ha"), refused))
    backend = OpenAIResponses(model="m", retries=4)
    with pytest.raises(ChatCompletionsError, match=r"^the model declined: I cannot\.$") as raised:
        _call(backend)
    assert raised.value.declined is True and len(sent) == 1
    assert backend.calls[-1]["message"] == {"content": "The first ha", "refusal": "I cannot."}


@pytest.mark.parametrize(("code", "status"), [("server_error", 500), ("rate_limit_exceeded", 429)])
def test_a_failed_response_that_can_pass_is_retried_and_named(served, code, status):
    failed = _answer(status="failed", error={"code": code, "message": "try again"})
    sent = served(failed, _answer(_said("fine")), failed)
    assert _call(OpenAIResponses(model="m", retries=1)) == "fine"
    assert len(sent) == 2
    with pytest.raises(ChatCompletionsError, match=f"^error {status}: {code}: try again$"):
        _call(OpenAIResponses(model="m", retries=0))


def test_a_failed_response_that_would_fail_again_is_not_retried(served):
    failed = _answer(status="failed", error={"code": "invalid_prompt", "message": "no"})
    sent = served(failed)
    backend = OpenAIResponses(model="m", retries=3)
    with pytest.raises(ChatCompletionsError, match="^error invalid_prompt: no$"):
        _call(backend)
    assert len(sent) == 1 and backend.calls[-1]["attempts"] == 1


@pytest.mark.parametrize(
    ("ended", "told"),
    [
        (
            {"status": "incomplete", "incomplete_details": {"reason": "content_filter"}},
            "content_filter",
        ),
        ({"status": "incomplete"}, "incomplete"),
        ({"status": "cancelled"}, "cancelled"),
    ],
)
def test_an_answer_stopped_for_another_reason_is_never_taken_for_the_whole(served, ended, told):
    half = _answer(_said("half"), **ended)
    sent = served(half, _answer(_said("whole")), half)
    assert _call(OpenAIResponses(model="m", retries=1)) == "whole" and len(sent) == 2
    with pytest.raises(ChatCompletionsError, match=f"finish_reason={told}$"):
        _call(OpenAIResponses(model="m", retries=0))


def test_an_empty_answer_that_did_not_finish_ends_the_call_by_its_status(served):
    served(_answer(status="cancelled"))
    with pytest.raises(ChatCompletionsError, match="after 1 attempts, finish_reason=cancelled"):
        _call(OpenAIResponses(model="m", retries=0))


def test_a_call_nobody_offered_is_read_as_the_turn_and_after_the_text_beside_it(served):
    asked = {
        "type": "function_call",
        "call_id": "call_1",
        "name": "put",
        "arguments": '{"name": "w1"}',
    }
    served(_answer(asked), _answer(_said("Putting it."), asked))
    backend = OpenAIResponses(model="m")
    alone, beside = _call(backend), _call(backend)
    assert alone.startswith("<lact auto_") and alone.endswith(">put(name='w1')</lact>")
    assert beside == f"Putting it.\n{alone}"
    assert backend.calls[-1]["tool_calls"][0]["id"] == "call_1"


@pytest.mark.parametrize(
    "body",
    [
        ["not", "a", "table"],
        _answer(usage=7),
        _answer(_said("x"), usage={"input_tokens": "12"}),
        _answer(_said("x"), usage={"input_tokens": 1, "input_tokens_details": 5}),
        {"status": "completed", "output": "text"},
        _answer("text"),
        _answer({"type": "message", "content": "text"}),
        _answer({"type": "message", "content": ["text"]}),
        _answer(_said(None)),
    ],
)
def test_an_answer_in_no_shape_read_here_is_a_failed_attempt(served, body):
    sent = served(body, _answer(_said("fine")), body)
    assert _call(OpenAIResponses(model="m", retries=1)) == "fine"
    assert len(sent) == 2
    backend = OpenAIResponses(model="m", retries=0)
    with pytest.raises(ChatCompletionsError, match="^request failed: unreadable response body"):
        _call(backend)
    assert backend.calls[-1]["usage_complete"] is False


def test_the_catalog_gives_a_model_its_window():
    got = CATALOG.resolve("openai_responses/gpt-4.1-2025-04-14")
    assert isinstance(got.backend, OpenAIResponses)
    assert got.facts.context_window == got.backend.max_input_tokens == 1000000
