"""A CLI request built from input that is not a mapping fails validation."""

import pytest
from pydantic import ValidationError

from lionhub.providers.anthropic.claude_code import ClaudeCodeRequest
from lionhub.providers.google.gemini_code import GeminiCodeRequest
from lionhub.providers.openai.codex import CodexCodeRequest
from lionhub.providers.pi.cli import PiCodeRequest

MODELS = [ClaudeCodeRequest, GeminiCodeRequest, PiCodeRequest, CodexCodeRequest]


@pytest.mark.parametrize("model", MODELS, ids=lambda model: model.__name__)
@pytest.mark.parametrize("data", ["hello", None, 42, ["hello"]], ids=repr)
def test_non_mapping_input_is_a_validation_error(model, data):
    with pytest.raises(ValidationError) as excinfo:
        model.model_validate(data)
    assert [error["type"] for error in excinfo.value.errors()] == ["model_type"]


@pytest.mark.parametrize("model", MODELS, ids=lambda model: model.__name__)
def test_a_built_request_still_validates(model):
    built = model.model_validate({"prompt": "hello"})
    assert model.model_validate(built).prompt == "hello"
