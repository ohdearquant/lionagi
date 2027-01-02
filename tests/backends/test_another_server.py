"""A backend whose requests go to another server that speaks its provider's protocol (ADR-0158 D6)."""

import asyncio
import copy
from dataclasses import replace

import httpx
import pytest

from lionagi.backends import Anthropic, ChatCompletions, Gemini, OpenAIResponses
from lionagi.backends.catalog import CATALOG
from lionagi.backends.credentials import Environment, Key
from lionagi.runtime import Message
from tests.backends.test_conformance import BACKENDS
from tests.wire import answer_with

MADE = {
    "openrouter": (ChatCompletions, "m"),
    "anthropic": (Anthropic, "claude-haiku-5-5"),
    "gemini": (Gemini, "gemini-3.8-flash"),
    "openai_responses": (OpenAIResponses, "gpt-6-luna"),
}
THERE = "https://gateway.example/v1/there"


@pytest.fixture
def backend(name, monkeypatch):
    (row,) = (b for b in BACKENDS if b.name == name)
    monkeypatch.setenv(row.env, row.key)
    return row


def make(name, **settings):
    kind, model = MADE[name]
    return kind(model=model, **settings)


def ask(model):
    return asyncio.run(model([Message("user", "hi")]))


@pytest.mark.parametrize("name", MADE)
@pytest.mark.parametrize("key", [None, "the.servers.own.key"])
def test_the_request_goes_there_with_the_key_given_for_it_or_with_none(
    monkeypatch, backend, name, key
):
    sent = []

    def answer(request):
        sent.append(request)
        return httpx.Response(200, json=backend.answer("fine", 40))

    answer_with(monkeypatch, answer)
    model = make(name, url=THERE, credentials=None if key is None else lambda: Key(key))
    said = ask(model)
    assert said == "fine" and said.prompt_tokens == 40
    (request,) = sent
    assert str(request.url).startswith(THERE)
    headers = " ".join(f"{k}: {v}" for k, v in request.headers.items())
    assert backend.key not in headers
    if key is None:
        assert not {"authorization", "x-api-key", "x-goog-api-key"} & set(request.headers)
    else:
        assert key in headers


@pytest.mark.parametrize("name", MADE)
def test_the_providers_own_key_goes_there_only_when_it_is_given(monkeypatch, backend, name):
    with pytest.raises(ValueError, match="credentials are given for any url but the provider's"):
        make(name, url=THERE)

    answer_with(monkeypatch, lambda request: pytest.fail(f"asked {request.url}"))
    for model in (make(name), copy.deepcopy(make(name))):
        model.url = THERE
        with pytest.raises(
            backend.error, match="url is another: give the backend credentials for it"
        ):
            ask(model)


@pytest.mark.parametrize("provider", [p for p in CATALOG.providers if p.key != "ollama"])
def test_a_backend_of_the_catalog_keeps_its_key_for_its_own_address(provider):
    made = CATALOG.resolve(f"{provider.key}/claude-haiku-5-5").backend
    with pytest.raises(ValueError, match="credentials are given for any url but the provider's"):
        replace(made, url=THERE)
    mine = Environment(made.credentials.variable)  # given on purpose, as a program may
    if provider.key != "openrouter":
        assert replace(made, url=THERE, credentials=mine).credentials is mine


@pytest.mark.parametrize("name", MADE)
def test_a_query_of_the_address_is_sent_and_refused_where_the_models_name_follows(
    monkeypatch, backend, name
):
    there, sent = f"{THERE}?api-version=1", []
    if name == "gemini":
        with pytest.raises(ValueError, match="url has no query and no fragment"):
            make(name, url=there, credentials=None)
        return

    def answer(request):
        sent.append(str(request.url))
        return httpx.Response(200, json=backend.answer("fine", 40))

    answer_with(monkeypatch, answer)
    assert ask(make(name, url=there, credentials=None)) == "fine" and sent == [there]


@pytest.mark.parametrize("name", ["anthropic"])
def test_the_prices_of_anthropic_are_not_another_servers(monkeypatch, backend, name):
    body = backend.answer("fine", 40)
    answer_with(monkeypatch, lambda _: httpx.Response(200, json=body))
    assert ask(make(name)).cost > 0
    there = make(name, url=THERE, credentials=None)
    assert ask(there).cost is None
    (call,) = there.calls
    assert call["usage_complete"] is True and call["cost_complete"] is False
