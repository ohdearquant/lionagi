"""A CLI request built from a read-only mapping validates like one built from a dict."""

from types import MappingProxyType

import pytest

from lionhub.providers.anthropic.claude_code import ClaudeCodeCLIEndpoint, ClaudeCodeRequest
from lionhub.providers.google.gemini_code import GeminiCLIEndpoint, GeminiCodeRequest
from lionhub.providers.openai.codex import CodexCLIEndpoint, CodexCodeRequest
from lionhub.providers.pi.cli import PiCLIEndpoint, PiCodeRequest

MODELS = [ClaudeCodeRequest, GeminiCodeRequest, PiCodeRequest, CodexCodeRequest]


def _messages():
    return [
        {"role": "system", "content": "be brief"},
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": {"answer": 1}},
    ]


@pytest.mark.parametrize("model", MODELS, ids=lambda model: model.__name__)
def test_read_only_messages_build_the_same_prompt_as_a_dict(model):
    from_dict = model.model_validate({"messages": _messages()})
    from_proxy = model.model_validate(MappingProxyType({"messages": _messages()}))
    assert from_proxy.prompt == from_dict.prompt == 'hello\n{"answer":1}'
    assert getattr(from_proxy, "system_prompt", None) == getattr(from_dict, "system_prompt", None)


@pytest.mark.parametrize("model", MODELS, ids=lambda model: model.__name__)
def test_read_only_input_is_left_unchanged(model):
    source = {"messages": _messages()}
    model.model_validate(MappingProxyType(source))
    assert source == {"messages": _messages()}


def test_read_only_pi_input_infers_the_provider_like_a_dict():
    data = {"prompt": "hello", "model": "openrouter/qwen/qwen3-coder"}
    from_dict = PiCodeRequest.model_validate(dict(data))
    from_proxy = PiCodeRequest.model_validate(MappingProxyType(dict(data)))
    assert (from_proxy.provider, from_proxy.model) == (from_dict.provider, from_dict.model)
    assert (from_proxy.provider, from_proxy.model) == ("openrouter", "qwen/qwen3-coder")


@pytest.mark.parametrize("endpoint", [GeminiCLIEndpoint, PiCLIEndpoint], ids=lambda e: e.__name__)
def test_validate_payload_still_fills_a_dict(endpoint):
    data = {"messages": _messages()}
    returned = endpoint().config.validate_payload(data)
    assert returned is data
    assert data["prompt"] == 'hello\n{"answer":1}'
    assert data["system_prompt"] == "be brief"


def test_validate_payload_still_fills_a_dict_with_the_inferred_pi_provider():
    data = {"messages": _messages(), "model": "openrouter/qwen/qwen3-coder"}
    returned = PiCLIEndpoint().config.validate_payload(data)
    assert returned is data
    assert (data["provider"], data["model"]) == ("openrouter", "qwen/qwen3-coder")


@pytest.mark.parametrize("model", MODELS, ids=lambda model: model.__name__)
def test_read_only_input_carrying_env_is_still_refused(model):
    data = MappingProxyType({"messages": _messages(), "env": {"TOKEN": "value"}})
    with pytest.raises(TypeError, match="is read-only"):
        model.model_validate(data)


def test_read_only_pi_input_carrying_env_is_refused_when_the_provider_is_inferred():
    data = MappingProxyType(
        {"prompt": "hello", "model": "openrouter/qwen/qwen3-coder", "env": {"TOKEN": "value"}}
    )
    with pytest.raises(TypeError, match="is read-only"):
        PiCodeRequest.model_validate(data)


# Through the model, Pi's prompt validator copies a read-only input before provider
# inference sees it, so these call the inference validator directly: it must stand on
# its own if it ever receives the caller's mapping first.
def test_pi_provider_inference_puts_a_read_only_input_on_a_copy():
    source = {"prompt": "hello", "model": "openrouter/qwen/qwen3-coder"}
    inferred = PiCodeRequest._infer_provider_from_model(MappingProxyType(source))
    assert (inferred["provider"], inferred["model"]) == ("openrouter", "qwen/qwen3-coder")
    assert source == {"prompt": "hello", "model": "openrouter/qwen/qwen3-coder"}


def test_pi_provider_inference_refuses_a_read_only_input_carrying_env():
    data = MappingProxyType(
        {"prompt": "hello", "model": "openrouter/qwen/qwen3-coder", "env": {"TOKEN": "value"}}
    )
    with pytest.raises(TypeError, match="is read-only"):
        PiCodeRequest._infer_provider_from_model(data)


def test_the_endpoints_are_the_ones_these_models_serve():
    pairs = [
        (ClaudeCodeCLIEndpoint, ClaudeCodeRequest),
        (GeminiCLIEndpoint, GeminiCodeRequest),
        (PiCLIEndpoint, PiCodeRequest),
        (CodexCLIEndpoint, CodexCodeRequest),
    ]
    for endpoint, model in pairs:
        assert endpoint().config.request_options is model
