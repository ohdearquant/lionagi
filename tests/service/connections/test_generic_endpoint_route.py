# SPDX-License-Identifier: Apache-2.0

"""The generic OpenAI-compatible endpoint sends the key it was given to the chat-completions path.

A caller that asks for the generic endpoint names its host and key on the call; the endpoint is
built from a fixed config and the call's settings are applied to it afterwards. These tests pin
that a key applied that way is the key every request carries, and that the conventional endpoint
key ``chat`` (or none) reaches ``chat/completions``. They use an explicitly supplied empty catalog,
which selects nothing and leaves the generic endpoint to the caller, so the bundled providers are
never loaded.
"""

from __future__ import annotations

import pytest

from lionagi.service.connections.endpoint import Endpoint
from lionagi.service.connections.endpoint_config import EndpointConfig
from lionagi.service.connections.match_endpoint import match_endpoint
from lionagi.service.connections.provider_catalog import compose_provider_catalog
from lionagi.service.imodel import iModel

KEY = "generic-route-key"
BASE_URL = "https://compatible.example/v1"
REQUEST = {"model": "a-model", "messages": [{"role": "user", "content": "hi"}]}


def _empty_catalog():
    return compose_provider_catalog((), source="generic-route-tests")


def _through_imodel(endpoint=None):
    kwargs = {} if endpoint is None else {"endpoint": endpoint}
    return iModel(
        provider="openai",
        model="a-model",
        base_url=BASE_URL,
        openai_compatible=True,
        api_key=KEY,
        provider_catalog=_empty_catalog(),
        **kwargs,
    ).endpoint


def _through_match_endpoint(endpoint="chat"):
    return match_endpoint(
        provider="compatible-host",
        endpoint=endpoint,
        openai_compatible=True,
        base_url=BASE_URL,
        api_key=KEY,
        provider_catalog=_empty_catalog(),
    )


@pytest.mark.parametrize(
    "build", [_through_imodel, _through_match_endpoint], ids=["imodel", "match"]
)
def test_the_generic_endpoint_sends_the_key_it_was_given(build, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    endpoint = build()

    assert type(endpoint) is Endpoint
    assert endpoint.config.name == "openai_compatible_chat"
    _, headers = endpoint.create_payload(dict(REQUEST))
    assert headers["Authorization"] == f"Bearer {KEY}"


@pytest.mark.parametrize(
    "build", [_through_imodel, _through_match_endpoint], ids=["imodel", "match"]
)
@pytest.mark.parametrize("endpoint", ["", "chat"])
def test_the_conventional_endpoint_key_reaches_chat_completions(build, endpoint):
    built = build(endpoint=endpoint)

    assert built.config.endpoint == "chat/completions"
    assert built.config.full_url == f"{BASE_URL}/chat/completions"


def test_imodel_without_an_endpoint_name_reaches_chat_completions():
    assert _through_imodel().config.full_url == f"{BASE_URL}/chat/completions"


def test_an_endpoint_given_as_none_reaches_chat_completions():
    through_match = _through_match_endpoint(endpoint=None)
    through_imodel = iModel(
        provider="openai",
        model="a-model",
        base_url=BASE_URL,
        openai_compatible=True,
        api_key=KEY,
        provider_catalog=_empty_catalog(),
        endpoint=None,
    ).endpoint

    for built in (through_match, through_imodel):
        assert built.config.endpoint == "chat/completions"
        assert built.config.full_url == f"{BASE_URL}/chat/completions"


@pytest.mark.parametrize("path", ["v1/chat/completions", "responses", "Chat"])
def test_any_other_endpoint_name_is_the_callers_path(path):
    built = _through_match_endpoint(endpoint=path)

    assert built.config.endpoint == path
    assert built.config.full_url == f"{BASE_URL}/{path}"


def _keyless_config():
    return EndpointConfig(
        name="compatible",
        provider="compatible-host",
        endpoint="chat/completions",
        base_url=BASE_URL,
        openai_compatible=True,
    )


def test_a_key_applied_after_construction_is_the_key_requests_carry():
    endpoint = Endpoint(_keyless_config(), api_key=KEY)

    _, headers = endpoint.create_payload(dict(REQUEST))
    assert headers["Authorization"] == f"Bearer {KEY}"


def test_a_key_variable_applied_after_construction_is_read(monkeypatch):
    monkeypatch.setenv("GENERIC_ROUTE_TEST_KEY", "from-the-environment")
    config = _keyless_config()

    config.update(api_key_env="GENERIC_ROUTE_TEST_KEY")

    _, headers = Endpoint(config).create_payload(dict(REQUEST))
    assert headers["Authorization"] == "Bearer from-the-environment"


def test_replacing_the_key_replaces_the_key_requests_carry():
    config = _keyless_config()
    config.update(api_key="first-key")
    config.update(api_key="second-key")

    _, headers = Endpoint(config).create_payload(dict(REQUEST))
    assert headers["Authorization"] == "Bearer second-key"


def test_an_update_that_names_no_key_keeps_the_key():
    config = _keyless_config()
    config.update(api_key=KEY)
    config.update(timeout=30, temperature=0.2)

    _, headers = Endpoint(config).create_payload(dict(REQUEST))
    assert headers["Authorization"] == f"Bearer {KEY}"
