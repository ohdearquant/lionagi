"""The conformance suite every backend passes before it merges (ADR-0157 D4, ADR-0147 D9).

Each backend is one row of `BACKENDS`: how to build it, its key, and what an answer looks like in its
provider's shape. Every case below runs against every row, through the backend's own transport: the
recorded responses stand in for the connection, so the request is built, sent, read and
redacted by the code that talks to the provider. Nothing here reaches the network or an account.

What the suite holds, for every backend (ADR-0157 D2): the same recorded run writes the same record;
the prompt count handed back is the answering attempt's, and none when the provider gave none; every
started call lands an envelope, failed ones too; only a transient failure is retried, and a
`Retry-After` is honored up to two minutes; no run of eight of the key's characters past its public
start reaches an envelope, an error, the answer or the record; a cancelled call ends with its
envelope landed; and the key comes from the backend's credential provider, asked once per call, whose
account names the call's envelope (ADR-0157 D5).
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from types import ModuleType

import httpx
import pytest
from pydantic import BaseModel

from lionagi.backends import (
    CATALOG,
    Anthropic,
    AnthropicError,
    OpenRouter,
    OpenRouterError,
    _transport,
)
from lionagi.backends import _call as _call_mod
from lionagi.backends import anthropic as anthropic_mod
from lionagi.backends import openrouter as openrouter_mod
from lionagi.backends.catalog import DEFAULT_MAX_TOKENS, Catalog, Model
from lionagi.backends.codex import Codex, CodexSession
from lionagi.backends.credentials import Environment, Key
from lionagi.ln import _tokens
from lionagi.runtime import Actor, Entry, Image, Kind, Message, Prepared, Profile, RunRequest
from lionagi.runtime.actor import Reply
from lionagi.runtime.checkpoint import entry_row
from lionagi.runtime.runstore import InMemoryRunStore
from tests.wire import answer_with


@dataclass(frozen=True)
class Backend:
    """One backend under the suite."""

    name: str
    module: ModuleType
    make: Callable[..., object]
    error: type[Exception]
    env: str  # the variable the default credential is read from
    key: str  # a made-up key in the provider's form
    public: str  # the start every key of the form shares, printed in the provider's documentation
    answer: Callable[
        [str, int | None], dict
    ]  # the model's text, the prompt count the provider reports
    blank: Callable[
        [int], dict
    ]  # a finished answer with nothing in it, billed at this prompt count
    cut: Callable[[dict], None]  # makes an answer one the provider stopped at the output limit
    limit: tuple[str, ...]  # where the request's body carries the output limit
    # an answer with native tool calls: its text, each call's id, name and arguments, the prompt count
    native: Callable[[str | None, list[tuple[str, str, object]], int], dict]
    # the tools of a request's body, each as its name, its description and the schema of its parameters
    tools: Callable[[dict], list[tuple[str, str | None, dict]]]


def _router_answer(text: str, prompt: int | None) -> dict:
    body: dict = {"choices": [{"message": {"content": text}, "finish_reason": "stop"}]}
    if prompt is not None:
        body["usage"] = {"prompt_tokens": prompt, "completion_tokens": 3, "cost": 0.001}
    return body


def _router_blank(prompt: int) -> dict:
    return {
        "choices": [{"message": {"content": None}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": prompt, "completion_tokens": 80, "cost": 0.002},
    }


def _router_cut(body: dict) -> None:
    body["choices"][0]["finish_reason"] = "length"


def _responses_answer(text: str, prompt: int | None) -> dict:
    body: dict = {
        "id": "resp_1",
        "object": "response",
        "status": "completed",
        "error": None,
        "incomplete_details": None,
        "model": "gpt-6-luna",
        "output": [
            {"type": "reasoning", "id": "rs_1", "summary": []},
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": text, "annotations": []}],
            },
        ],
    }
    if prompt is not None:
        body["usage"] = {
            "input_tokens": prompt,
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens": 3,
            "output_tokens_details": {"reasoning_tokens": 1},
            "total_tokens": prompt + 3,
        }
    return body


def _responses_cut(body: dict) -> None:
    body["status"] = "incomplete"
    body["incomplete_details"] = {"reason": "max_output_tokens"}


def _gemini_answer(text: str, prompt: int | None) -> dict:
    body: dict = {
        "candidates": [
            {
                "content": {"role": "model", "parts": [{"text": text}] if text else []},
                "finishReason": "STOP",
                "index": 0,
            }
        ],
        "modelVersion": "gemini-3.8-flash",
        "responseId": "r1",
    }
    if prompt is not None:
        body["usageMetadata"] = {
            "promptTokenCount": prompt,
            "candidatesTokenCount": 3,
            "totalTokenCount": prompt + 3,
        }
    return body


def _gemini_cut(body: dict) -> None:
    body["candidates"][0]["finishReason"] = "MAX_TOKENS"


def _messages_cut(body: dict) -> None:
    body["stop_reason"] = "max_tokens"


def _messages_answer(text: str, prompt: int | None) -> dict:
    body: dict = {
        "id": "msg_1",
        "model": "claude-haiku-5-5",
        "content": [{"type": "text", "text": text}],
        "stop_reason": "end_turn",
    }
    if prompt is not None:
        body["usage"] = {
            "input_tokens": prompt,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
            "output_tokens": 3,
        }
    return body


def _messages_blank(prompt: int) -> dict:
    return _messages_answer("", prompt)


def _router_native(content, calls, prompt: int) -> dict:
    body = _router_answer(content, prompt)
    body["choices"][0]["message"]["tool_calls"] = [
        {"id": ident, "type": "function", "function": {"name": name, "arguments": _written(args)}}
        for ident, name, args in calls
    ]
    body["choices"][0]["finish_reason"] = "tool_calls"
    return body


def _router_tools(body: dict) -> list:
    assert all(tool["type"] == "function" for tool in body["tools"])
    told = [tool["function"] for tool in body["tools"]]
    return [(t["name"], t.get("description"), t["parameters"]) for t in told]


def _responses_native(content, calls, prompt: int) -> dict:
    body = _responses_answer(content or "", prompt)
    body["output"] += [
        {"type": "function_call", "call_id": ident, "name": name, "arguments": _written(args)}
        for ident, name, args in calls
    ]
    return body


def _responses_tools(body: dict) -> list:
    # not strict, said so: left out, the provider makes every parameter a required one
    assert all(t["type"] == "function" and t["strict"] is False for t in body["tools"])
    return [(t["name"], t.get("description"), t["parameters"]) for t in body["tools"]]


def _gemini_native(content, calls, prompt: int) -> dict:
    body = _gemini_answer(content or "", prompt)
    body["candidates"][0]["content"]["parts"] += [
        {"functionCall": {"id": ident, "name": name, "args": args}} for ident, name, args in calls
    ]
    return body


def _gemini_tools(body: dict) -> list:
    (tools,) = body["tools"]
    told = tools["functionDeclarations"]
    return [(t["name"], t["description"], t["parametersJsonSchema"]) for t in told]


def _messages_native(content, calls, prompt: int) -> dict:
    body = _messages_answer(content, prompt)
    said = body["content"] if content else []
    body["content"] = said + [
        {"type": "tool_use", "id": ident, "name": name, "input": args}
        for ident, name, args in calls
    ]
    body["stop_reason"] = "tool_use"
    return body


def _messages_tools(body: dict) -> list:
    return [(t["name"], t.get("description"), t["input_schema"]) for t in body["tools"]]


def _written(args: object) -> str:
    return args if isinstance(args, str) else json.dumps(args)


BACKENDS = (
    Backend(
        name="openrouter",
        module=openrouter_mod,
        make=lambda **kw: OpenRouter(model="m", **kw),
        error=OpenRouterError,
        env="OPENROUTER_API_KEY",
        key="sk-or-v1-made.up.router.key.0123456789",
        public="sk-or-v1-",
        answer=_router_answer,
        blank=_router_blank,
        cut=_router_cut,
        limit=("max_tokens",),
        native=_router_native,
        tools=_router_tools,
    ),
    Backend(
        # the same backend at another server, as the catalog builds it: no routing, its own key
        name="deepseek",
        module=openrouter_mod,
        make=lambda **kw: CATALOG.resolve("deepseek", "m", **kw).backend,
        error=OpenRouterError,
        env="DEEPSEEK_API_KEY",
        key="sk-made.up.deepseek.key.0123456789",
        public="sk-",
        answer=_router_answer,
        blank=_router_blank,
        cut=_router_cut,
        limit=("max_tokens",),
        native=_router_native,
        tools=_router_tools,
    ),
    Backend(
        # its limit rides `max_completion_tokens`, the one field the request changes
        name="openai",
        module=openrouter_mod,
        make=lambda **kw: CATALOG.resolve("openai", "m", **kw).backend,
        error=OpenRouterError,
        env="OPENAI_API_KEY",
        key="sk-proj-made.up.openai.key.0123456789",
        public="sk-proj-",
        answer=_router_answer,
        blank=_router_blank,
        cut=_router_cut,
        limit=("max_completion_tokens",),
        native=_router_native,
        tools=_router_tools,
    ),
    Backend(
        name="groq",
        module=openrouter_mod,
        make=lambda **kw: CATALOG.resolve("groq", "m", **kw).backend,
        error=OpenRouterError,
        env="GROQ_API_KEY",
        key="gsk_made.up.groq.key.0123456789",
        public="gsk_",
        answer=_router_answer,
        blank=_router_blank,
        cut=_router_cut,
        limit=("max_tokens",),
        native=_router_native,
        tools=_router_tools,
    ),
    Backend(
        name="nvidia_nim",
        module=openrouter_mod,
        make=lambda **kw: CATALOG.resolve("nvidia_nim", "m", **kw).backend,
        error=OpenRouterError,
        env="NVIDIA_NIM_API_KEY",
        key="nvapi-made.up.nim.key.0123456789",
        public="nvapi-",
        answer=_router_answer,
        blank=_router_blank,
        cut=_router_cut,
        limit=("max_tokens",),
        native=_router_native,
        tools=_router_tools,
    ),
    Backend(
        name="perplexity",
        module=openrouter_mod,
        make=lambda **kw: CATALOG.resolve("perplexity", "m", **kw).backend,
        error=OpenRouterError,
        env="PERPLEXITY_API_KEY",
        key="pplx-made.up.perplexity.key.0123456789",
        public="pplx-",
        answer=_router_answer,
        blank=_router_blank,
        cut=_router_cut,
        limit=("max_tokens",),
        native=_router_native,
        tools=_router_tools,
    ),
    Backend(
        # the catalog sends a server on this machine no key (the case after these rows); one behind a
        # proxy that takes a key is given its credentials by the caller, as this row gives them
        name="ollama",
        module=openrouter_mod,
        make=lambda **kw: (
            CATALOG.resolve(
                "ollama", "m", **{"credentials": Environment("OLLAMA_API_KEY"), **kw}
            ).backend
        ),
        error=OpenRouterError,
        env="OLLAMA_API_KEY",
        key="made.up.local.proxy.key.0123456789",
        public="",
        answer=_router_answer,
        blank=_router_blank,
        cut=_router_cut,
        limit=("max_tokens",),
        native=_router_native,
        tools=_router_tools,
    ),
    Backend(
        # its own protocol, sent and read by its own module and called by the chat-completions one
        name="openai_responses",
        module=openrouter_mod,
        make=lambda **kw: CATALOG.resolve("openai_responses", "m", **kw).backend,
        error=OpenRouterError,
        env="OPENAI_API_KEY",
        key="sk-proj-made.up.responses.key.0123456789",
        public="sk-proj-",
        answer=_responses_answer,
        blank=lambda prompt: _responses_answer("", prompt),
        cut=_responses_cut,
        limit=("max_output_tokens",),
        native=_responses_native,
        tools=_responses_tools,
    ),
    Backend(
        name="gemini",
        module=openrouter_mod,
        make=lambda **kw: CATALOG.resolve("gemini", "m", **kw).backend,
        error=OpenRouterError,
        env="GEMINI_API_KEY",
        key="AIza.made.up.gemini.key.0123456789",
        public="AIza",
        answer=_gemini_answer,
        blank=lambda prompt: _gemini_answer("", prompt),
        cut=_gemini_cut,
        limit=("generationConfig", "maxOutputTokens"),
        native=_gemini_native,
        tools=_gemini_tools,
    ),
    Backend(
        name="anthropic",
        module=anthropic_mod,
        # as the catalog offers it; the input ceiling is unchecked unless a case asks for one
        make=lambda **kw: (
            CATALOG.resolve(
                "anthropic", "claude-haiku-5-5", **{"max_input_tokens": None, **kw}
            ).backend
        ),
        error=AnthropicError,
        env="ANTHROPIC_API_KEY",
        key="sk-ant-api03-made.up.messages.key.0123456789",
        public="sk-ant-api03-",
        answer=_messages_answer,
        blank=_messages_blank,
        cut=_messages_cut,
        limit=("max_tokens",),
        native=_messages_native,
        tools=_messages_tools,
    ),
)


@pytest.fixture(params=BACKENDS, ids=lambda b: b.name)
def backend(request, monkeypatch) -> Backend:
    b: Backend = request.param
    monkeypatch.setenv(b.env, b.key)
    return b


def test_every_provider_the_catalog_offers_has_a_row():
    # a provider added to the catalog without a row here would be offered without passing the suite
    assert {p.key for p in CATALOG.providers} <= {b.name for b in BACKENDS}


def test_a_server_the_catalog_sends_no_key_reads_none_and_sends_none(monkeypatch):
    provider = Provider(Ok(_router_answer("fine", 10)))
    answer_with(monkeypatch, provider)
    monkeypatch.delenv("OLLAMA_API_KEY", raising=False)
    model = CATALOG.resolve("ollama", "m", retries=0).backend
    assert model.credentials is None
    assert _call(model) == "fine"  # nothing in the environment, and nothing refused for it
    (sent,) = provider.requests
    assert str(sent.url) == "http://localhost:11434/v1/chat/completions"
    assert "authorization" not in {name.lower() for name, _ in sent.headers.items()}
    assert "account" not in model.calls[-1]


# the recorded provider


@dataclass(frozen=True)
class Ok:
    body: dict
    headers: dict | None = None


@dataclass(frozen=True)
class Refused:
    code: int
    body: str = "refused"
    headers: dict | None = None


@dataclass(frozen=True)
class Down:
    reason: str = "connection refused"


class Provider:
    """The server at the other end: answers each request with the next recorded outcome and
    keeps what was sent."""

    def __init__(self, *outcomes) -> None:
        self._outcomes = list(outcomes)
        self.requests: list[httpx.Request] = []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.requests.append(req)
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, Ok):
            return httpx.Response(200, headers=outcome.headers, json=outcome.body)
        if isinstance(outcome, Refused):
            return httpx.Response(outcome.code, headers=outcome.headers, content=outcome.body)
        raise httpx.ConnectError(outcome.reason)


class _Clock:
    """The module's `asyncio` with the waits recorded instead of slept."""

    def __init__(self) -> None:
        self.waits: list[float] = []

    async def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)

    @staticmethod
    async def to_thread(fn, *args, **kwargs):
        return fn(*args, **kwargs)


def _serve(monkeypatch, b: Backend, *outcomes) -> tuple[Provider, _Clock]:
    provider = Provider(*outcomes)
    clock = _Clock()
    answer_with(monkeypatch, provider)
    monkeypatch.setattr(_call_mod, "asyncio", clock)
    return provider, clock


def _call(model, text: str = "hi"):
    return asyncio.run(model([Message("user", text)]))


# the same run on every backend


def _rows(run) -> list[dict]:
    return [entry_row(e) for e in run.record.entries]


def test_a_recorded_run_writes_the_same_record_as_the_bare_callable(monkeypatch, backend, store):
    turns = ["<lvar v1>first</lvar>", "<lvar v2>second</lvar>"]
    prompts = [40, 52]
    _serve(monkeypatch, backend, *(Ok(backend.answer(t, p)) for t, p in zip(turns, prompts)))
    model = backend.make(retries=0)
    run = asyncio.run(
        Actor("conformance", store=store).run(
            Profile("p"), RunRequest(inputs=("go",), max_turns=2), model
        )
    )

    scripted = iter(zip(turns, prompts))

    def bare(messages):
        text, prompt = next(scripted)
        return Reply(text, prompt_tokens=prompt)

    reference = asyncio.run(
        Actor("conformance", store=InMemoryRunStore()).run(
            Profile("p"), RunRequest(inputs=("go",), max_turns=2), bare
        )
    )
    assert _rows(run) == _rows(reference)
    assert run.values == reference.values
    assert {name: value for name, (_, value) in run.values.items()} == {
        "v1": "first",
        "v2": "second",
    }


@pytest.mark.parametrize("system", ["", "Be brief."])
def test_a_plain_run_sends_the_conversation_alone_and_reads_no_command_in_the_reply(
    monkeypatch, backend, store, system
):
    """ADR-0158 D10: the same record on every backend, no system message but the profile's own."""
    said = "<lvar v>first</lvar>\n<lact a>read(path='x')</lact>\nOUT{v}"
    provider, _ = _serve(monkeypatch, backend, Ok(backend.answer(said, 40)))
    history = (Entry(0, Kind.INPUT, "one"), Entry(1, Kind.TEXT, "<lvar w>1</lvar>"))

    def ran(model, store):
        request = RunRequest(prepare=lambda run: Prepared(history=history, inputs=("go",)))
        profile = Profile("p", language="plain", system=system)
        return asyncio.run(Actor("conformance", store=store).run(profile, request, model))

    model = backend.make(retries=0)
    run = ran(model, store)
    reference = ran(lambda messages: Reply(said, prompt_tokens=40), InMemoryRunStore())
    assert _rows(run) == _rows(reference)
    assert run.output == said and run.values == {} and run.turn == 1
    head = [Message("system", system)] if system else []
    view = [Message("user", "one"), Message("assistant", "<lvar w>1</lvar>"), Message("user", "go")]
    (sent,) = provider.requests
    assert json.loads(sent.content) == json.loads(json.dumps(model.body([*head, *view])))


# the prompt count


def test_the_prompt_count_is_the_answering_attempts_never_a_sum(monkeypatch, backend):
    provider, _ = _serve(
        monkeypatch, backend, Ok(backend.blank(900)), Ok(backend.answer("fine", 120))
    )
    model = backend.make(retries=2)
    reply = _call(model)
    assert reply == "fine" and reply.prompt_tokens == 120
    assert len(provider.requests) == 2 and model.calls[-1]["attempts"] == 2


# the output limit


def _cut(b: Backend, text: str, prompt: int = 30) -> dict:
    """An answer the provider cut at the output limit, in its own shape."""
    body = b.answer(text, prompt)
    b.cut(body)
    return body


@pytest.mark.parametrize("text", ["<lvar v>unfinish", ""])
def test_a_reply_stopped_at_the_output_limit_says_so_and_a_finished_one_does_not(
    monkeypatch, backend, text
):
    _serve(monkeypatch, backend, Ok(_cut(backend, text)), Ok(backend.answer("done", 30)))
    model = backend.make(retries=0)
    cut, finished = _call(model), _call(model)
    assert cut == text and cut.limited is True
    assert finished == "done" and finished.limited is False


def test_no_prompt_count_is_handed_back_when_the_provider_gave_none(monkeypatch, backend):
    _serve(monkeypatch, backend, Ok(backend.answer("fine", None)))
    model = backend.make(retries=0)
    assert _call(model).prompt_tokens is None
    (call,) = model.calls
    # a count the provider left out reads as unknown on the envelope, never as a zero
    assert call["usage"]["prompt_tokens"] is None and call["usage_complete"] is False


# envelopes

_FAILED = {"error", "attempts", "usage", "usage_complete", "total_cost_usd", "cost_complete"}


def test_every_started_call_lands_an_envelope_failed_ones_too(monkeypatch, backend):
    provider, _ = _serve(
        monkeypatch,
        backend,
        Ok(backend.answer("fine", 10)),
        Refused(400),
        Down(),
        Down(),
    )
    model = backend.make(retries=1)
    assert _call(model) == "fine"
    assert len(model.calls) == 1 and "error" not in model.calls[0]

    with pytest.raises(backend.error, match="HTTP 400"):
        _call(model)
    assert len(model.calls) == 2 and _FAILED <= model.calls[1].keys()
    assert model.calls[1]["attempts"] == 1

    with pytest.raises(backend.error, match="request failed"):
        _call(model)
    lost = model.calls[2]
    assert len(model.calls) == 3 and _FAILED <= lost.keys()
    # two requests went out and nothing readable came back: whether they were billed is unknown
    assert lost["attempts"] == 2 and lost["cost_complete"] is False
    assert lost["usage_complete"] is False  # and so are its counts: unknown, never a zero

    # refused before any request: an envelope still lands, its cost a known zero
    monkeypatch.setenv(backend.env, "short")
    with pytest.raises(backend.error):
        _call(model)
    unsent = model.calls[3]
    assert len(model.calls) == 4 and _FAILED <= unsent.keys()
    assert unsent["attempts"] == 0 and unsent["total_cost_usd"] == 0.0
    assert unsent["cost_complete"] is True and unsent["usage_complete"] is True
    assert len(provider.requests) == 4  # the refused call sent nothing


# retries


@pytest.mark.parametrize(
    "failure",
    [Refused(408), Refused(409), Refused(429), Refused(500), Refused(503), Down()],
    ids=["408", "409", "429", "500", "503", "transport"],
)
def test_a_transient_failure_is_retried(monkeypatch, backend, failure):
    provider, _ = _serve(monkeypatch, backend, failure, Ok(backend.answer("fine", 10)))
    model = backend.make(retries=1)
    assert _call(model) == "fine"
    assert len(provider.requests) == 2 and model.calls[-1]["attempts"] == 2


def test_an_empty_answer_is_sampled_again(monkeypatch, backend):
    provider, _ = _serve(
        monkeypatch, backend, Ok(backend.blank(10)), Ok(backend.answer("fine", 10))
    )
    assert _call(backend.make(retries=1)) == "fine"
    assert len(provider.requests) == 2


@pytest.mark.parametrize("code", [400, 401, 403, 404])
def test_a_client_refusal_is_never_retried(monkeypatch, backend, code):
    provider, clock = _serve(monkeypatch, backend, Refused(code), Ok(backend.answer("never", 10)))
    model = backend.make(retries=3)
    with pytest.raises(backend.error, match=f"HTTP {code}"):
        _call(model)
    assert len(provider.requests) == 1 and clock.waits == []
    assert model.calls[-1]["attempts"] == 1


@pytest.mark.parametrize(
    ("code", "headers", "again"),
    [
        (429, {"X-Should-Retry": "false"}, False),
        (503, {"X-Should-Retry": "false", "Retry-After": "1"}, False),
        (400, {"X-Should-Retry": "true"}, True),
        (402, {}, False),
        (402, {"Retry-After": "1"}, True),
        (429, {"X-Should-Retry": "maybe"}, True),
    ],
)
def test_what_the_provider_says_of_another_try_is_heeded(
    monkeypatch, backend, code, headers, again
):
    refused = Refused(code, headers=headers)
    provider, _ = _serve(monkeypatch, backend, refused, Ok(backend.answer("fine", 10)))
    model = backend.make(retries=1)
    if again:
        assert _call(model) == "fine"
    else:
        with pytest.raises(backend.error, match=f"HTTP {code}"):
            _call(model)
    assert len(provider.requests) == 1 + again


def test_the_limits_and_the_request_id_are_on_the_envelope(monkeypatch, backend):
    told = {"x-request-id": "req_1", "x-ratelimit-remaining-requests": "7"}
    answers = (
        Ok(backend.answer("fine", 10), headers={**told, "date": "today"}),
        Refused(400, headers={"x-request-id": "req_2"}),
        Down(),
    )
    _serve(monkeypatch, backend, *answers)
    model = backend.make(retries=0)
    _call(model)
    for _ in range(2):
        with pytest.raises(backend.error):
            _call(model)
    assert [c["limits"] for c in model.calls] == [told, {"x-request-id": "req_2"}, {}]


@pytest.mark.parametrize(
    ("given", "waited"),
    [("7", 7.0), ("900", 120.0)],
    ids=["honored", "capped-at-two-minutes"],
)
def test_a_retry_after_is_honored_up_to_two_minutes(monkeypatch, backend, given, waited):
    _, clock = _serve(
        monkeypatch,
        backend,
        Refused(429, headers={"Retry-After": given}),
        Ok(backend.answer("fine", 10)),
    )
    assert _call(backend.make(retries=1)) == "fine"
    assert clock.waits == [waited]


@pytest.mark.parametrize("code", [402, 429, 503])
def test_a_retry_after_beside_an_error_in_the_body_is_honored(monkeypatch, backend, code):
    _, clock = _serve(
        monkeypatch,
        backend,
        Ok({"error": {"code": code, "message": "later"}}, headers={"Retry-After": "7"}),
        Ok({"error": {"code": 503, "message": "busy"}}),
        Ok(backend.answer("fine", 10)),
    )
    assert _call(backend.make(retries=2)) == "fine"
    assert clock.waits == [7.0, 4.0]  # one answer's word is not taken for the next one's


# the key


def _windows(b: Backend) -> list[str]:
    """Every run of eight of the key's characters not wholly inside its public start."""
    return [b.key[i : i + 8] for i in range(len(b.key) - 7) if i + 8 > len(b.public)]


def _leaks(b: Backend, *texts: str) -> list[str]:
    seen = "\n".join(texts)
    return [w for w in _windows(b) if w in seen]


def test_the_key_rides_the_request_and_nothing_else(monkeypatch, backend, store):
    key = backend.key
    echoes = (
        Refused(500, body=f"upstream said {key}"),
        Down(reason=f"proxy refused {key}"),
        Ok(backend.answer(f"the key is {key}", 10), headers={"request-id": key}),
    )
    provider, _ = _serve(monkeypatch, backend, *echoes)
    model = backend.make(retries=2)
    reply = _call(model)
    sent = provider.requests[0]
    assert key in json.dumps(dict(sent.headers.items()))  # it went out in the header
    assert key not in sent.content.decode()  # and not in the body

    _serve(monkeypatch, backend, Refused(500, body=f"still {key}"))
    failing = backend.make(retries=0)
    with pytest.raises(backend.error) as refused:
        _call(failing)

    _serve(monkeypatch, backend, Ok(backend.answer(f"<lvar v1>{key}</lvar>", 10)))
    run = asyncio.run(
        Actor("conformance", store=store).run(
            Profile("p"), RunRequest(inputs=("go",), max_turns=1), backend.make(retries=0)
        )
    )
    record = json.dumps(_rows(run), default=str) + json.dumps(run.values, default=str)

    assert _windows(backend)  # the check has something to look for
    assert _leaks(backend, f"x{key}x")  # and finds it where it is
    assert (
        _leaks(
            backend,
            str(reply),
            json.dumps(model.calls, default=str),
            json.dumps(failing.calls, default=str),
            str(refused.value),
            repr(refused.value.__context__),
            record,
        )
        == []
    )


# cancellation


@pytest.mark.parametrize("deadline", [None, 5], ids=["no-deadline", "deadline-not-reached"])
def test_a_cancelled_call_ends_and_lands_its_envelope(monkeypatch, backend, deadline):
    entered = asyncio.Event()

    async def hold(req):
        entered.set()
        await asyncio.Event().wait()

    answer_with(monkeypatch, hold)
    model = backend.make(retries=0, deadline=deadline)

    async def go():
        task = asyncio.ensure_future(model([Message("user", "hi")]))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(go())
    call = model.calls[-1]
    assert call["error"] == "cancelled" and call["attempts"] == 1
    assert call["cost_complete"] is False  # the request was out: its bill is unknown, not absent


# the call's deadline (lionagi ADR-0029): one bound over the key's asking, every attempt and every wait

_PAST = "no answer within the call's deadline of 0.2 s"
# for a case that needs a request sent before the deadline: wide enough that a loaded machine still
# sends it in time, and still far inside the 10 s hold and the 60 s wait it cuts
_SENT_BY = 2.0
_PAST_SENT = f"no answer within the call's deadline of {_SENT_BY:g} s"


def test_a_request_still_out_at_the_deadline_ends_the_call_with_its_envelope(monkeypatch, backend):
    sent = []

    async def hold(req):
        sent.append(req)
        await asyncio.Event().wait()

    answer_with(monkeypatch, hold)
    model = backend.make(retries=0, deadline=_SENT_BY)

    with pytest.raises(backend.error, match=f"^{_PAST_SENT}$") as e:
        _call(model)
    assert len(sent) == 1
    assert e.value.__context__ is None
    (call,) = model.calls
    assert call["error"] == _PAST_SENT and call["attempts"] == 1
    assert call["cost_complete"] is False  # the request was out: its bill is unknown, not absent


def test_a_wait_between_attempts_is_cut_at_the_deadline_and_nothing_more_is_sent(
    monkeypatch, backend
):
    recorded = Provider(Refused(429, headers={"Retry-After": "60"}), Ok(backend.answer("x", 10)))
    answer_with(monkeypatch, recorded)
    model = backend.make(retries=1, deadline=_SENT_BY)
    with pytest.raises(backend.error, match=f"^{_PAST_SENT}$"):
        _call(model)
    assert len(recorded.requests) == 1
    (call,) = model.calls
    assert call["error"] == _PAST_SENT and call["attempts"] == 1


def test_a_key_still_being_asked_for_at_the_deadline_ends_the_call_with_nothing_sent(
    monkeypatch, backend
):
    recorded = Provider()
    answer_with(monkeypatch, recorded)

    async def slow():
        await asyncio.sleep(10)
        return backend.key

    model = backend.make(retries=0, credentials=slow, deadline=0.2)
    with pytest.raises(backend.error, match=f"^{_PAST}$"):
        _call(model)
    (call,) = model.calls
    assert recorded.requests == [] and call["error"] == _PAST and call["attempts"] == 0
    assert call["total_cost_usd"] == 0.0 and call["cost_complete"] is True


def test_a_key_answered_on_the_loop_past_the_deadline_sends_nothing(monkeypatch, backend):
    recorded = Provider()
    answer_with(monkeypatch, recorded)

    def slow():  # answers on the loop thread, where the deadline's timer cannot cut it
        time.sleep(0.5)
        return backend.key

    model = backend.make(retries=0, credentials=slow, deadline=0.2)
    with pytest.raises(backend.error, match=f"^{_PAST}$") as e:
        _call(model)
    assert e.value.__context__ is None
    (call,) = model.calls
    assert recorded.requests == [] and call["error"] == _PAST and call["attempts"] == 0
    assert call["total_cost_usd"] == 0.0 and call["cost_complete"] is True


def test_a_request_serialized_on_the_loop_past_the_deadline_is_not_sent(monkeypatch, backend):
    recorded = Provider()
    answer_with(monkeypatch, recorded)
    dumps = json.dumps
    first = [True]

    def slow(
        *args, **kwargs
    ):  # the body serialized on the loop thread, where the timer cannot cut it
        if first:
            first.clear()
            time.sleep(0.5)
        return dumps(*args, **kwargs)

    monkeypatch.setattr(json, "dumps", slow)
    model = backend.make(retries=0, deadline=0.2)
    with pytest.raises(backend.error, match=f"^{_PAST}$") as e:
        _call(model)
    assert e.value.__context__ is None
    (call,) = model.calls
    assert recorded.requests == [] and call["error"] == _PAST and call["attempts"] == 0
    assert call["total_cost_usd"] == 0.0 and call["cost_complete"] is True


@pytest.mark.parametrize(
    "bad",
    [0, -1, True, float("nan"), float("inf"), pytest.param(10**400, id="past-float-range"), "5"],
)
@pytest.mark.parametrize("make", [OpenRouter, Anthropic], ids=["chat-completions", "messages"])
def test_a_deadline_that_is_not_a_positive_number_is_refused_when_the_backend_is_built(make, bad):
    with pytest.raises(ValueError, match="deadline is a positive number of seconds or None"):
        make(model="m", deadline=bad)


@pytest.mark.parametrize("bad", [-1, True, 1.0, None, "2"])
@pytest.mark.parametrize("make", [OpenRouter, Anthropic, Codex, CodexSession])
def test_retries_that_are_no_count_are_refused_when_the_backend_is_built(make, bad):
    with pytest.raises(ValueError, match="retries is an int of 0 or more"):
        make(model="m", retries=bad)


# credentials


def test_the_provider_is_asked_once_per_call_and_its_account_names_each_envelope(
    monkeypatch, backend
):
    asked = []

    def provider():
        asked.append(1)
        return Key(backend.key, account="pool-a")

    recorded, _ = _serve(
        monkeypatch, backend, Refused(500), Ok(backend.answer("fine", 10)), Refused(400)
    )
    monkeypatch.delenv(
        backend.env
    )  # a given provider is the only source; the environment is not read
    model = backend.make(retries=1, credentials=provider)
    assert _call(model) == "fine"
    assert len(asked) == 1 and len(recorded.requests) == 2  # retried on the key it was handed
    with pytest.raises(backend.error, match="HTTP 400"):
        _call(model)
    assert len(asked) == 2
    assert [c["account"] for c in model.calls] == ["pool-a", "pool-a"]
    assert all(backend.key in json.dumps(dict(r.headers.items())) for r in recorded.requests)


def test_an_awaitable_provider_is_awaited_and_a_bare_string_names_no_account(monkeypatch, backend):
    async def later():
        return backend.key

    _serve(monkeypatch, backend, Ok(backend.answer("fine", 10)))
    model = backend.make(retries=0, credentials=later)
    assert _call(model) == "fine" and "account" not in model.calls[-1]


@pytest.mark.parametrize("refusal", ["unset", "not a key", "raises", "bent account"])
def test_a_provider_that_hands_over_no_usable_key_refuses_the_call_before_any_request(
    monkeypatch, backend, refusal
):
    recorded, _ = _serve(monkeypatch, backend)
    if refusal == "unset":
        monkeypatch.delenv(backend.env)
        model, said = backend.make(), f"^{backend.env}: not in the environment$"
    elif refusal == "not a key":
        model, said = backend.make(credentials=lambda: 7), "returns a Key or a string, not int"
    elif refusal == "raises":

        def vault():
            raise RuntimeError(f"the vault said {backend.key}")

        # a foreign error's text may hold anything, the key included: only its class is named
        model, said = (
            backend.make(credentials=vault),
            "^the request could not be built: RuntimeError$",
        )
    else:
        bent = Key(backend.key, account="a")
        object.__setattr__(bent, "account", "sk-ant-api03-lookalike")
        model, said = backend.make(credentials=lambda: bent), "never holding"
    with pytest.raises(backend.error, match=said) as e:
        _call(model)
    assert recorded.requests == [] and e.value.__context__ is None
    (failed,) = model.calls
    assert failed["attempts"] == 0 and failed["total_cost_usd"] == 0.0 and "account" not in failed
    assert failed["cost_complete"] is True
    assert _leaks(backend, str(e.value), json.dumps(model.calls, default=str)) == []


def test_a_call_cancelled_while_its_key_is_asked_for_lands_an_envelope_with_nothing_sent(
    monkeypatch, backend
):
    recorded = Provider()
    answer_with(monkeypatch, recorded)

    async def go():
        asked = asyncio.Event()

        async def slow():
            asked.set()
            await asyncio.sleep(10)
            return backend.key

        model = backend.make(retries=0, credentials=slow)
        task = asyncio.ensure_future(model([Message("user", "hi")]))
        await asked.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return model

    model = asyncio.run(go())
    (call,) = model.calls
    assert call["error"] == "cancelled" and call["attempts"] == 0 and recorded.requests == []
    assert call["total_cost_usd"] == 0.0 and call["cost_complete"] is True


# native tool calls (ADR-0157 D3)


class Put(BaseModel):
    """Store a value under a name."""

    name: str


class Drop(BaseModel):
    name: str


def _store_actor(ran: list[tuple[str, str]]) -> Actor:
    actor = Actor("conformance", store=InMemoryRunStore())

    @actor.handler(Put)
    async def put(req: Put, ctx) -> str:
        ran.append(("put", req.name))
        return f"put {req.name}"

    @actor.handler(Drop)
    async def drop(req: Drop, ctx) -> str:
        ran.append(("drop", req.name))
        return f"dropped {req.name}"

    return actor


def _both_ways(monkeypatch, b: Backend, profile: Profile, bodies: list[dict], texts: list[str]):
    """The same run answered by the backend in the provider's native calls, and by a bare callable in
    the LNDL text those calls stand for: each run, and the commands each ran."""
    provider, _ = _serve(monkeypatch, b, *(Ok(body) for body in bodies))
    prompts = [40, 52]  # as the tests write them into their bodies
    request = RunRequest(inputs=("go",), max_turns=len(bodies))
    native_ran: list[tuple[str, str]] = []
    model = b.make(retries=0, tools=(Put, Drop))
    run = asyncio.run(_store_actor(native_ran).run(profile, request, model))

    scripted = iter(zip(texts, prompts))

    def bare(messages):
        text, prompt = next(scripted)
        return Reply(text, prompt_tokens=prompt)

    lndl_ran: list[tuple[str, str]] = []
    reference = asyncio.run(_store_actor(lndl_ran).run(profile, request, bare))
    return provider, run, native_ran, reference, lndl_ran


def test_a_native_call_and_its_lndl_text_write_identical_records(monkeypatch, backend):
    bodies = [
        backend.native(None, [("call_1", "put", {"name": "w1"})], 40),
        backend.answer("<lvar v>done</lvar>", 52),
    ]
    texts = ["<lact call_1>put(name='w1')</lact>", "<lvar v>done</lvar>"]
    provider, run, ran, reference, lndl_ran = _both_ways(
        monkeypatch, backend, Profile("p"), bodies, texts
    )
    assert _rows(run) == _rows(reference)
    assert run.values == reference.values
    assert ran == lndl_ran == [("put", "w1")]
    # the tools went out as the specs' own schemas, and nothing else was offered
    put, drop = backend.tools(json.loads(provider.requests[0].content))
    assert put == ("put", "Store a value under a name.", Put.model_json_schema())
    # Gemini requires a description, so its command stands for the one the spec does not have
    assert drop == ("drop", "drop" if backend.name == "gemini" else None, Drop.model_json_schema())


def test_a_native_call_beside_text_writes_the_record_of_the_text_then_the_call(
    monkeypatch, backend
):
    calls = [("call_1", "put", {"name": "w1"}), ("call_2", "drop", {"name": "w0"})]
    bodies = [backend.native("Putting it, then dropping the old one.", calls, 40)]
    texts = [
        "Putting it, then dropping the old one.\n"
        "<lact call_1>put(name='w1')</lact>\n<lact call_2>drop(name='w0')</lact>"
    ]
    _, run, ran, reference, lndl_ran = _both_ways(monkeypatch, backend, Profile("p"), bodies, texts)
    assert _rows(run) == _rows(reference)
    # beside text, the calls ran: a backend built for native calling does not refuse the turn
    assert sorted(ran) == sorted(lndl_ran) == [("drop", "w0"), ("put", "w1")]


def test_a_native_call_naming_a_spec_the_profile_does_not_offer_is_refused_as_unknown(
    monkeypatch, backend
):
    # the backend was built with both specs; the profile offers only `put`
    profile = Profile("p", specs=frozenset({"put"}))
    bodies = [backend.native(None, [("call_1", "drop", {"name": "w0"})], 40)]
    texts = ["<lact call_1>drop(name='w0')</lact>"]
    _, run, ran, reference, lndl_ran = _both_ways(monkeypatch, backend, profile, bodies, texts)
    assert _rows(run) == _rows(reference)
    assert ran == lndl_ran == []
    assert any("unknown command 'drop'" in str(row) for row in _rows(run))


class Wipe(BaseModel):
    """Remove every value, or the one named."""

    name: str = "all"


def test_a_native_call_whose_arguments_do_not_read_runs_no_command(monkeypatch, backend):
    # every field of `wipe` has a default, so text it was handed and dropped would run it on them
    body = backend.native(None, [("call_1", "wipe", "{name: w1")], 40)
    _serve(monkeypatch, backend, Ok(body))
    ran: list[str] = []
    actor = Actor("conformance", store=InMemoryRunStore())

    @actor.handler(Wipe)
    async def wipe(req: Wipe, ctx) -> str:
        ran.append(req.name)
        return "wiped"

    model = backend.make(retries=0, tools=(Wipe,))
    run = asyncio.run(actor.run(Profile("p"), RunRequest(inputs=("go",), max_turns=1), model))
    assert ran == []
    assert any("unknown command 'unread_arguments'" in str(row) for row in _rows(run))


def test_a_backend_not_built_for_native_calling_offers_no_tools(monkeypatch, backend):
    provider, _ = _serve(monkeypatch, backend, Ok(backend.answer("<lvar v>x</lvar>", 40)))
    _call(backend.make(retries=0))
    assert "tools" not in json.loads(provider.requests[0].content)


# the input ceiling (ADR-0157, lionagi ADR-0130): refused before any request, with none counted


def _counted(b: Backend, text: str) -> int:
    counted, _ = _transport._input_estimate(b.make(retries=0).body([Message("user", text)]), 1, 1.0)
    return counted


def test_a_request_over_the_input_ceiling_is_refused_before_any_request_with_none_counted(
    monkeypatch, backend
):
    recorded = Provider()
    answer_with(monkeypatch, recorded)
    asked: list[str] = []

    def provider():
        asked.append("asked")
        return backend.key

    model = backend.make(retries=0, credentials=provider, max_input_tokens=50)
    with pytest.raises(backend.error, match="refused before sending") as refused:
        _call(model, "word " * 400)
    assert refused.value.over_ceiling is True
    (call,) = model.calls
    assert recorded.requests == [] and asked == []
    assert call["attempts"] == 0 and "over the model's input ceiling of 50" in call["error"]
    assert call["total_cost_usd"] == 0.0 and call["cost_complete"] is True


def test_the_input_ceiling_admits_a_request_at_it_and_refuses_one_token_over(monkeypatch, backend):
    text = "word " * 400
    counted = _counted(backend, text)
    provider, _ = _serve(monkeypatch, backend, Ok(backend.answer("<lvar v>x</lvar>", 40)))
    assert _call(backend.make(retries=0, max_input_tokens=counted), text)
    with pytest.raises(backend.error, match=f"estimated at {counted:,} tokens"):
        _call(backend.make(retries=0, max_input_tokens=counted - 1), text)
    assert len(provider.requests) == 1


def test_the_providers_count_of_ordinary_turns_raises_the_estimate_and_never_lowers_it(
    monkeypatch, backend
):
    text = "word " * 5000
    counted = _counted(backend, text)
    assert counted >= 4000  # a count the calibration reads
    provider, _ = _serve(
        monkeypatch,
        backend,
        Ok(backend.answer("<lvar v>x</lvar>", 2 * counted)),
        Ok(backend.answer("<lvar v>y</lvar>", counted // 2)),
        Ok(backend.answer("<lvar v>z</lvar>", counted)),  # what a missed refusal would reach
    )
    # a ceiling far over the body, its bytes included: the turns are ordinary ones
    model = backend.make(retries=0, max_input_tokens=10 * counted)
    assert _call(model, text)  # the provider counts twice as many as were counted here
    assert _call(model, text)  # then half as many, which lowers nothing
    model.max_input_tokens = 2 * counted - 1
    with pytest.raises(backend.error, match=r"times 2\.000, the provider's own count"):
        _call(model, text)
    assert len(provider.requests) == 2


@pytest.mark.parametrize(
    ("words", "reported"),
    [
        (1000, 10),  # counted, under the calibration floor of 4,000 tokens
        (5000, None),  # over it, and the provider reported no count
    ],
    ids=["under-the-floor", "not-reported"],
)
def test_a_count_the_calibration_does_not_read_leaves_the_estimate_as_it_was(
    monkeypatch, backend, words, reported
):
    text = "word " * words
    counted = _counted(backend, text)
    answered = None if reported is None else reported * counted
    _serve(
        monkeypatch,
        backend,
        Ok(backend.answer("<lvar v>x</lvar>", answered)),
        Ok(backend.answer("<lvar v>y</lvar>", counted)),
    )
    model = backend.make(retries=0, max_input_tokens=10 * counted)
    assert _call(model, text)
    model.max_input_tokens = counted  # admitted only at the scale it started at
    assert _call(model, text)


def test_the_providers_count_of_a_request_with_an_image_leaves_the_estimate_as_it_was(
    monkeypatch, backend
):
    text = "word " * 5000
    counted = _counted(backend, text)
    provider, _ = _serve(
        monkeypatch,
        backend,
        Ok(backend.answer("<lvar v>x</lvar>", 2 * counted)),  # what the picture cost is in it
        Ok(backend.answer("<lvar v>y</lvar>", counted)),
    )
    model = backend.make(retries=0, max_input_tokens=10 * counted)
    picture = Image("data:image/png;base64,iVBORw0KGgo=")
    assert asyncio.run(model([Message("user", text, parts=(text, picture))]))
    assert "iVBORw0KGgo=" in provider.requests[0].content.decode()
    model.max_input_tokens = counted  # admitted only at the scale it started at
    assert _call(model, text)


@pytest.mark.parametrize(
    "reported",
    [lambda c: 9 * c, lambda c: 10**12, lambda c: 10**400],
    ids=["past-the-scale-bound", "past-every-attempt", "past-any-float"],
)
def test_a_count_no_request_could_have_leaves_the_estimate_as_it_was(
    monkeypatch, backend, reported
):
    text = "word " * 5000
    counted = _counted(backend, text)
    _serve(
        monkeypatch,
        backend,
        Ok(backend.answer("<lvar v>x</lvar>", reported(counted))),
        Ok(backend.answer("<lvar v>y</lvar>", counted)),
    )
    model = backend.make(retries=0, max_input_tokens=10 * counted)
    assert _call(model, text)
    model.max_input_tokens = counted  # admitted only at the scale it started at
    assert _call(model, text)


def test_a_small_body_within_the_ceiling_is_admitted_without_a_count(monkeypatch, backend):
    def uncountable(text):
        raise AssertionError("counted")

    monkeypatch.setattr(_transport, "count_tokens", uncountable)
    provider, _ = _serve(monkeypatch, backend, Ok(backend.answer("<lvar v>x</lvar>", 40)))
    assert _call(backend.make(retries=0, max_input_tokens=100_000), "word " * 100)
    assert len(provider.requests) == 1


def test_a_request_is_sent_where_the_encoding_can_not_be_loaded(monkeypatch, backend):
    monkeypatch.setattr(_tokens, "_encoding", lambda: None)
    provider, _ = _serve(monkeypatch, backend, Ok(backend.answer("<lvar v>x</lvar>", 40)))
    model = backend.make(retries=0, max_input_tokens=100_000)
    assert _call(model, "word " * 5000)
    with pytest.raises(backend.error, match="refused before sending"):
        _call(model, "word " * 100_000)  # the ceiling still holds
    assert len(provider.requests) == 1


@pytest.mark.parametrize(
    ("field", "extra"),
    [
        ("system", "rule " * 2000),
        ("systemInstruction", {"parts": [{"text": "rule " * 2000}]}),
        ("tools", [{"name": "t", "description": "rule " * 2000}]),
    ],
    ids=["system", "systemInstruction", "tools"],
)
def test_the_system_and_the_tools_are_counted_with_the_messages(field, extra):
    messages = [{"role": "user", "content": "word " * 2000}]
    alone, _ = _transport._input_estimate({"messages": messages}, 1, 1.0)
    both, _ = _transport._input_estimate({"messages": messages, field: extra}, 1, 1.0)
    assert both >= alone + 2000


@pytest.mark.parametrize("bad", [0, -1, True, 1.5])
@pytest.mark.parametrize("make", [OpenRouter, Anthropic], ids=["chat-completions", "messages"])
def test_a_ceiling_that_is_not_a_positive_int_is_refused_when_the_backend_is_built(make, bad):
    with pytest.raises(ValueError, match="max_input_tokens is a positive int or None"):
        make(model="m", max_input_tokens=bad)


# the output limit (lionagi ADR-0137): the model's own ceiling is the limit sent, and a turn cut at it
# reads `length` on its envelope


def test_a_turn_cut_at_the_output_limit_reads_length_and_is_not_sampled_again(monkeypatch, backend):
    # the cut text is the model's turn as far as it got: the loop reads it, a retry would bill it twice
    provider, _ = _serve(
        monkeypatch, backend, Ok(_cut(backend, "<lvar v>half")), Ok(backend.answer("never", 40))
    )
    model = backend.make(retries=3)
    assert _call(model) == "<lvar v>half"
    (call,) = model.calls
    assert call["finish_reason"] == "length" and call["attempts"] == 1
    assert len(provider.requests) == 1


@pytest.mark.parametrize("offered", CATALOG.providers, ids=lambda p: p.key)
def test_a_model_whose_ceiling_is_under_the_default_is_sent_its_own(monkeypatch, offered):
    row = next(b for b in BACKENDS if b.name == offered.key)
    monkeypatch.setenv(row.env, row.key)
    small = Catalog(
        providers=(dataclasses.replace(offered, models={"small": Model(max_output=4096)}),)
    )
    provider, _ = _serve(monkeypatch, row, Ok(row.answer("fine", 10)))
    model = small.resolve(offered.key, "small-1", retries=0).backend
    assert _call(model) == "fine"
    (sent,) = provider.requests
    # in the field the provider's protocol names for it
    carried = json.loads(sent.content)
    for name in row.limit:
        carried = carried[name]
    assert carried == 4096
    # and a model the table does not list is sent the default
    assert small.resolve(offered.key, "other").backend.max_tokens == DEFAULT_MAX_TOKENS
