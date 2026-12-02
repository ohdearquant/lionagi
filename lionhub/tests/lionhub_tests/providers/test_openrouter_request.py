# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""An OpenRouter chat request keeps the provider routing object it was given."""

import pytest
from pydantic import ValidationError

from lionagi.service.imodel import iModel
from lionhub.providers.openrouter.chat import OpenRouterRequest

_MESSAGES = [{"role": "user", "content": "hi"}]


def _model() -> iModel:
    return iModel(provider="openrouter", model="qwen/qwen3-coder", api_key="test-key")


def test_provider_routing_reaches_the_payload_unchanged():
    routing = {"order": ["x"], "allow_fallbacks": False}
    call = _model().create_api_calling(messages=_MESSAGES, provider=routing)
    assert call.payload["provider"] == routing
    assert call.endpoint.config.provider == "openrouter"


def test_a_request_without_routing_sends_no_provider_key():
    call = _model().create_api_calling(messages=_MESSAGES)
    assert "provider" not in call.payload


def test_provider_routing_must_be_an_object():
    with pytest.raises(ValidationError):
        OpenRouterRequest(model="qwen/qwen3-coder", messages=_MESSAGES, provider="openrouter")
