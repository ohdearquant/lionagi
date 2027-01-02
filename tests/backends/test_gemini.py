"""The Google Gemini backend (lionagi ADR-0157 D9): the request it sends and how it reads an answer.
What it shares with every backend, the conformance suite holds."""

import asyncio
import json

import httpx
import pytest

from lionagi.backends import CATALOG, ChatCompletionsError, Gemini
from lionagi.backends import _call as loop
from lionagi.runtime import Message
from tests.wire import answer_with

KEY = "AIza.made.up.gemini.key.0123456789"
HOME = "https://generativelanguage.googleapis.com/v1beta/models/"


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
    monkeypatch.setenv("GEMINI_API_KEY", KEY)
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


def _answer(*parts, finish="STOP", usage=None):
    body = {
        "candidates": [
            {"content": {"role": "model", "parts": list(parts)}, "finishReason": finish}
        ],
        "responseId": "r1",
        "modelVersion": "gemini-3.8-flash",
    }
    return body if usage is None else {**body, "usageMetadata": usage}


def _call(backend, *messages):
    return asyncio.run(backend(list(messages) or [Message("user", "hi")]))


def test_the_request_carries_the_view_and_the_key_rides_its_own_header(served):
    sent = served(_answer({"text": "fine"}))
    backend = Gemini(
        model="gemini-3.8-flash",
        max_tokens=900,
        temperature=0.5,
        stop=["END"],
        reasoning={"thinkingLevel": "low"},
    )
    view = [
        Message("system", "the head"),
        Message("user", "go"),
        Message("system", "a notification"),
        Message("assistant", "went"),
        Message("assistant", ""),
        Message("user", "again"),
    ]
    assert _call(backend, *view) == "fine"
    (req,) = sent
    assert str(req.url) == HOME + "gemini-3.8-flash:generateContent"
    headers = {name.lower(): value for name, value in req.headers.items()}
    assert headers["x-goog-api-key"] == KEY and "authorization" not in headers
    assert json.loads(req.content) == {
        "systemInstruction": {"parts": [{"text": "the head"}]},
        # one content for each run of messages by the same side
        "contents": [
            {"role": "user", "parts": [{"text": "go"}, {"text": "a notification"}]},
            {"role": "model", "parts": [{"text": "went"}, {"text": "[empty]"}]},
            {"role": "user", "parts": [{"text": "again"}]},
        ],
        "generationConfig": {
            "maxOutputTokens": 900,
            "temperature": 0.5,
            "stopSequences": ["END"],
            "thinkingConfig": {"thinkingLevel": "low"},
        },
    }


def test_a_request_always_holds_contents_and_never_an_empty_system():
    backend = Gemini(model="m")
    assert backend.body([Message("system", "alone")]) == {
        "contents": [{"role": "user", "parts": [{"text": "alone"}]}],
        "generationConfig": {"maxOutputTokens": 32768},
    }
    blank = backend.body([Message("system", " "), Message("user", "go")])
    assert "systemInstruction" not in blank
    assert blank["contents"] == [{"role": "user", "parts": [{"text": "go"}]}]


def test_a_model_name_cannot_change_the_address(served):
    sent = served(_answer({"text": "fine"}))
    backend = Gemini(model="../x?key=1#")
    backend.url = "https://api.example.com/"  # not where the key goes, wherever it is set
    _call(backend)
    assert str(sent[0].url) == HOME + "..%2Fx%3Fkey%3D1%23:generateContent"


@pytest.mark.parametrize(
    "setting",
    [
        {"provider": {"order": ["DeepSeek"]}},
        {"url": "https://api.example.com/v1beta/models"},
        {"routing": True},
        {"limit_field": "max_completion_tokens"},
    ],
    ids=lambda s: next(iter(s)),
)
def test_a_setting_the_protocol_does_not_take_is_refused_when_the_backend_is_built(setting):
    (name,) = setting
    with pytest.raises(ValueError, match=f"Gemini does not take {name}$"):
        Gemini(model="m", **setting)


def test_the_answer_is_its_text_without_its_thoughts(served):
    served(
        _answer(
            {"text": "let me think", "thought": True},
            {"text": "<lvar v>", "thoughtSignature": "c2ln"},
            {"text": "x</lvar>"},
        )
    )
    backend = Gemini(model="m")
    assert _call(backend) == "<lvar v>x</lvar>"
    assert backend.calls[-1]["id"] == "r1" and backend.calls[-1]["model"] == "gemini-3.8-flash"


@pytest.mark.parametrize(
    ("usage", "written", "thought"),
    [
        # the answer's tokens and the thoughts' are apart, and both are output
        ({"candidatesTokenCount": 5, "thoughtsTokenCount": 20, "totalTokenCount": 125}, 25, 20),
        ({"candidatesTokenCount": 5, "totalTokenCount": 105}, 5, None),
        # a count of zero is left out: the total still holds the thoughts
        ({"thoughtsTokenCount": 20, "totalTokenCount": 120}, 20, 20),
        # the total sums the prompt and the tool-use prompt apart: 100 + 7 leaves nothing written
        ({"totalTokenCount": 107, "toolUsePromptTokenCount": 7}, 0, None),
        ({"totalTokenCount": 110, "toolUsePromptTokenCount": 7}, 3, None),
        # no total to read it from, or one that sums to less than the prompt: unknown
        ({"thoughtsTokenCount": 20}, None, 20),
        ({"totalTokenCount": 90}, None, None),
        # one that is there and is no count is not a zero: the total tells, or nothing does
        ({"candidatesTokenCount": 5, "thoughtsTokenCount": "20", "totalTokenCount": 125}, 25, None),
        ({"candidatesTokenCount": 5, "thoughtsTokenCount": "20"}, None, None),
        ({"totalTokenCount": 110, "toolUsePromptTokenCount": "7"}, None, None),
    ],
)
def test_the_output_count_holds_the_thoughts(served, usage, written, thought):
    usage = {"promptTokenCount": 100, "cachedContentTokenCount": 60, **usage}
    served(_answer({"text": "fine"}, usage=usage))
    backend = Gemini(model="m")
    assert _call(backend).prompt_tokens == 100
    (call,) = backend.calls
    assert call["usage"]["output_tokens"] == written
    assert call["usage"]["reasoning_output_tokens"] == thought
    assert call["usage"]["input_tokens"] == 40 and call["usage"]["cache_read_input_tokens"] == 60
    named = usage.get("thoughtsTokenCount")  # thoughts of a count that cannot be read are in no sum
    assert call["usage_complete"] is (written is not None and named == thought)


def test_a_blocked_prompt_is_an_error_by_its_reason_and_is_not_sent_again(served):
    sent = served(
        {"promptFeedback": {"blockReason": "SAFETY"}, "usageMetadata": {"promptTokenCount": 9}}
    )
    backend = Gemini(model="m", retries=3)
    with pytest.raises(ChatCompletionsError, match="^error SAFETY: the prompt was blocked$"):
        _call(backend)
    assert len(sent) == 1 and backend.calls[-1]["usage"]["prompt_tokens"] == 9


@pytest.mark.parametrize(
    ("native", "finish", "limited"),
    [
        ("STOP", "stop", False),
        ("MAX_TOKENS", "length", True),
        ("CONTINUATION", "length", True),
    ],
)
def test_why_the_answer_ended_is_kept_in_both_names(served, native, finish, limited):
    served(_answer({"text": "half"}, finish=native))
    backend = Gemini(model="m")
    reply = _call(backend)
    assert reply == "half" and reply.limited is limited
    assert backend.calls[-1]["finish_reason"] == finish
    assert backend.calls[-1]["native_finish_reason"] == native


@pytest.mark.parametrize(
    ("native", "told"),
    [
        ("RECITATION", "content_filter"),
        ("OTHER", "other"),
        ("UNEXPECTED_TOOL_CALL", "unexpected_tool_call"),
        ("SOMETHING_NEW", "something_new"),
        ("FINISH_REASON_UNSPECIFIED", "finish_reason_unspecified"),
        (None, "None"),
    ],
)
def test_an_answer_google_broke_off_is_sampled_again_and_never_taken_for_the_whole(
    served, native, told
):
    half = _answer({"text": "The first ha"}, finish=native)
    half["candidates"][0]["finishMessage"] = "it was stopped"
    sent = served(half, _answer({"text": "The whole."}), half)
    assert _call(Gemini(model="m", retries=1)) == "The whole." and len(sent) == 2
    backend = Gemini(model="m", retries=0)
    with pytest.raises(ChatCompletionsError, match=f"finish_reason={told}, it was stopped$"):
        _call(backend)
    assert backend.calls[-1]["message"]["content"] == "The first ha"


def test_a_call_google_did_not_expect_is_the_turn_all_the_same(served):
    asked = {"functionCall": {"name": "put", "args": {"name": "w1"}}}
    served(_answer(asked, finish="UNEXPECTED_TOOL_CALL"))
    assert ">put(name='w1')</lact>" in _call(Gemini(model="m", retries=0))


def test_a_turn_google_could_not_parse_is_sampled_again_then_named(served):
    # a model that writes a call where none was offered comes back with no content at all
    lost = _answer(finish="MALFORMED_FUNCTION_CALL")
    del lost["candidates"][0]["content"]
    sent = served(lost, _answer({"text": "fine"}), lost)
    assert _call(Gemini(model="m", retries=1)) == "fine"
    assert len(sent) == 2
    with pytest.raises(ChatCompletionsError, match="finish_reason=malformed_function_call"):
        _call(Gemini(model="m", retries=0))


def test_no_candidate_and_no_reason_is_an_empty_answer(served):
    served({"responseId": "r1"})
    with pytest.raises(ChatCompletionsError, match="empty answer after 1 attempts"):
        _call(Gemini(model="m", retries=0))


def test_an_error_in_the_body_is_retried_by_its_code_alone(served):
    busy = {"error": {"code": 503, "message": "overloaded"}}
    bad = {"error": {"code": 400, "message": "no"}}
    sent = served(busy, _answer({"text": "fine"}), bad)
    assert _call(Gemini(model="m", retries=1)) == "fine"
    with pytest.raises(ChatCompletionsError, match="^error 400: no$"):
        _call(Gemini(model="m", retries=1))
    assert len(sent) == 3


def test_a_call_nobody_offered_is_read_as_the_turn_and_after_the_text_beside_it(served):
    asked = {"functionCall": {"name": "put", "args": {"name": "w1"}}}
    served(_answer(asked), _answer({"text": "Putting it."}, asked))
    backend = Gemini(model="m")
    alone, beside = _call(backend), _call(backend)
    assert alone.startswith("<lact auto_") and alone.endswith(">put(name='w1')</lact>")
    assert beside == f"Putting it.\n{alone}"


@pytest.mark.parametrize(
    "body",
    [
        ["not", "a", "table"],
        {"candidates": "text"},
        {"candidates": ["text"]},
        {"candidates": [{"content": "text"}]},
        {"candidates": [{"content": {"parts": "text"}}]},
        {"candidates": [{"content": {"parts": ["text"]}}]},
        _answer({"text": 7}),
        _answer({"functionCall": "put"}),
    ],
)
def test_an_answer_in_no_shape_read_here_is_a_failed_attempt(served, body):
    sent = served(body, _answer({"text": "fine"}), body)
    assert _call(Gemini(model="m", retries=1)) == "fine"
    assert len(sent) == 2
    backend = Gemini(model="m", retries=0)
    with pytest.raises(ChatCompletionsError, match="^request failed: unreadable response body"):
        _call(backend)
    assert backend.calls[-1]["usage_complete"] is False


def test_the_catalog_gives_a_model_its_window_under_either_name():
    for name in ("gemini", "gemini-api"):
        got = CATALOG.resolve(f"{name}/gemini-2.5-pro")
        assert isinstance(got.backend, Gemini) and got.provider == "gemini"
        assert got.facts.context_window == got.backend.max_input_tokens == 1048576
