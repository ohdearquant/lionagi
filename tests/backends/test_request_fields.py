"""The fields of a request a caller adds or leaves out, on every backend that sends one (ADR-0158 D2 and D6)."""

import asyncio

import pytest
from pydantic import BaseModel

from lionagi.backends import (
    CATALOG,
    Anthropic,
    CatalogError,
    ChatCompletions,
    Gemini,
    OpenAIResponses,
    OpenRouter,
    claude_code,
)
from lionagi.runtime import Message

HEAD, ASK, SAID, MORE = (
    Message("system", "You count.", name="SY0"),
    Message("user", "one", name="IN0"),
    Message("assistant", "two", name="TX0"),
    Message("user", "three", name="IN1"),
)


def local(**given):
    url = "http://127.0.0.1:8000/v1/chat/completions"
    return ChatCompletions(url=url, routing=False, credentials=None, **given)


BACKENDS = [local, OpenRouter, OpenAIResponses, Gemini, Anthropic]
NAMES = ["local", "openrouter", "openai_responses", "gemini", "anthropic"]
each = pytest.mark.parametrize("backend", BACKENDS, ids=NAMES)


@each
def test_an_extra_field_is_sent_as_written_beside_the_backends_own(backend):
    plain = backend(model="m").body([ASK])
    extra = {"user": "u-1", "metadata": {"run": [1, None]}}
    assert backend(model="m", extra=extra).body([ASK]) == plain | extra
    assert backend(model="m", extra={}).body([ASK]) == plain
    assert extra == {"user": "u-1", "metadata": {"run": [1, None]}}


@each
def test_an_extra_field_the_backend_writes_is_refused_when_it_is_made(backend):
    given = {"temperature": 0.5} if backend is Gemini else {}
    own = backend(model="m", **given).body([HEAD, ASK, SAID, MORE])
    for name in {*own} - {"generationConfig"}:
        with pytest.raises(
            ValueError, match=f"extra names {name}, which the backend writes itself"
        ):
            backend(model="m", extra={name: 1})


class Look(BaseModel):
    """Looks at one place."""

    at: str


@each
def test_a_providers_own_tools_are_the_callers_to_send_unless_the_backend_offers_some(backend):
    hosted = {"tools": [{"type": "web_search"}]}
    assert backend(model="m", extra=hosted).body([ASK])["tools"] == hosted["tools"]
    with pytest.raises(ValueError, match="extra names tools, which the backend writes itself"):
        backend(model="m", tools=(Look,), extra=hosted)


@each
def test_an_extra_that_is_no_request_field_is_refused(backend):
    for wrong in ([("user", 1)], "user", {1: 2}):
        with pytest.raises(TypeError, match="extra is a dict of request fields by name"):
            backend(model="m", extra=wrong)
    with pytest.raises(ValueError, match="extra asks for a stream, and an answer is read whole"):
        backend(model="m", extra={"stream": True})
    assert backend(model="m", extra={"stream": False}).body([ASK])["stream"] is False


def test_an_openrouter_backend_writes_three_fields_no_other_server_has():
    for name in ("usage", "provider", "reasoning"):
        with pytest.raises(ValueError, match=f"extra names {name}"):
            OpenRouter(model="m", extra={name: {}})
        assert local(model="m", extra={name: {}}).body([ASK])[name] == {}


def test_geminis_generation_config_is_added_to_and_not_replaced():
    extra = {"generationConfig": {"topP": 0.9}, "safetySettings": []}
    body = Gemini(model="m", max_tokens=9, extra=extra).body([ASK])
    assert body["generationConfig"] == {"maxOutputTokens": 9, "topP": 0.9}
    assert body["safetySettings"] == []
    assert extra["generationConfig"] == {"topP": 0.9}  # the caller's own is as it was
    with pytest.raises(ValueError, match="extra's generationConfig names temperature"):
        Gemini(model="m", extra={"generationConfig": {"temperature": 1}})
    with pytest.raises(TypeError, match="extra's generationConfig is a dict"):
        Gemini(model="m", extra={"generationConfig": None})


def test_anthropics_thinking_is_the_callers_to_write_unless_an_effort_writes_it():
    thinking = {"thinking": {"type": "disabled"}}
    assert Anthropic(model="m", extra=thinking).body([ASK])["thinking"] == {"type": "disabled"}
    for name in ("thinking", "output_config"):
        with pytest.raises(ValueError, match=f"extra names {name}"):
            Anthropic(model="m", effort="low", extra={name: {}})


@pytest.mark.parametrize("backend", BACKENDS[:4], ids=NAMES[:4])
def test_no_output_limit_is_sent_when_none_is_set(backend):
    fields = {"max_tokens", "max_completion_tokens", "max_output_tokens"}

    def limits(body):
        return fields & {*body} | {"maxOutputTokens"} & {*body.get("generationConfig", {})}

    assert len(limits(backend(model="m", max_tokens=5).body([ASK]))) == 1
    assert limits(backend(model="m", max_tokens=None).body([ASK])) == set()


def test_the_catalog_sends_no_limit_when_asked_to_except_to_a_provider_that_requires_one():
    assert CATALOG.resolve("openai/gpt-6-luna", max_tokens=None).backend.max_tokens is None
    unlisted = CATALOG.resolve("openrouter/made/up", max_tokens=None)
    assert "max_tokens" not in unlisted.backend.body([ASK])
    required = CATALOG.resolve("anthropic/claude-haiku-5-5", max_tokens=None)
    assert (
        required.backend.max_tokens
        == CATALOG.resolve("anthropic/claude-haiku-5-5").backend.max_tokens
    )
    assert type(required.backend.max_tokens) is int
    with pytest.raises(CatalogError, match="max_tokens is a positive int or None"):
        CATALOG.resolve("openai/gpt-6-luna", max_tokens=0)


def test_anthropic_marks_nothing_to_be_cached_without_a_cache_life():
    marked = Anthropic(model="m").body([HEAD, ASK, SAID, MORE])
    assert str(marked).count("cache_control") == 2
    plain = Anthropic(model="m", ttl=None)
    plain._tail = "IN0"  # an earlier call's, which would be marked again
    body = plain.body([HEAD, ASK, SAID, MORE])
    assert "cache_control" not in str(body)
    assert body["system"] == [{"type": "text", "text": "You count."}]
    with pytest.raises(ValueError, match="ttl is one of 5m, 1h, or None, not '2h'"):
        Anthropic(model="m", ttl="2h")


def test_the_one_shot_claude_code_backend_passes_its_effort(monkeypatch):
    ran = []

    async def run(cli, args, prompt, *, system, **_):
        ran.append((args, system))
        return "ok", {"total_cost_usd": 0}

    async def check(self, cli, env, model, calls):
        return cli

    monkeypatch.setattr(claude_code, "_exec", run)
    monkeypatch.setattr(claude_code._Release, "check", check)
    for effort in (None, "low"):
        asyncio.run(claude_code.ClaudeCode(cli="/bin/claude", effort=effort)([HEAD, ASK]))
    assert ran == [
        (["--max-turns", "1"], "You count."),
        (["--max-turns", "1", "--effort", "low"], "You count."),
    ]
