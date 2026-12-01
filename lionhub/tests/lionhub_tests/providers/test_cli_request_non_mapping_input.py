"""A CLI request built from input that is not a mapping fails validation."""

import pytest
from pydantic import ValidationError

from lionhub.providers.anthropic.claude_code import ClaudeCodeRequest
from lionhub.providers.google.gemini_code import GeminiCodeRequest
from lionhub.providers.openai.codex import CodexCodeRequest
from lionhub.providers.pi.cli import PiCodeRequest

MODELS = [ClaudeCodeRequest, GeminiCodeRequest, PiCodeRequest, CodexCodeRequest]

# Each is something other than a list of mappings that carry a role and content.
MALFORMED_MESSAGES = [
    "hello",
    42,
    {"role": "user", "content": "hello"},
    ["hello"],
    [None],
    [{}],
    [{"role": "user"}],
    [{"content": "hello"}],
    [{"role": "user", "content": "hello"}, "hello"],
]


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


@pytest.mark.parametrize("model", MODELS, ids=lambda model: model.__name__)
@pytest.mark.parametrize("messages", MALFORMED_MESSAGES, ids=repr)
def test_malformed_messages_are_a_validation_error(model, messages):
    with pytest.raises(ValidationError) as excinfo:
        model.model_validate({"messages": messages})
    assert [error["type"] for error in excinfo.value.errors()] == ["value_error"]


@pytest.mark.parametrize(
    ("model", "continued"),
    [
        (ClaudeCodeRequest, {"resume": "session"}),
        (ClaudeCodeRequest, {"continue_conversation": True}),
        (GeminiCodeRequest, {"resume": "session"}),
        (GeminiCodeRequest, {"continue_recent": True}),
    ],
    ids=repr,
)
@pytest.mark.parametrize("messages", MALFORMED_MESSAGES, ids=repr)
def test_malformed_messages_in_a_continued_session_are_a_validation_error(
    model, continued, messages
):
    with pytest.raises(ValidationError) as excinfo:
        model.model_validate({"messages": messages, **continued})
    assert [error["type"] for error in excinfo.value.errors()] == ["value_error"]


@pytest.mark.parametrize("model", MODELS, ids=lambda model: model.__name__)
@pytest.mark.parametrize("container", [list, tuple], ids=lambda container: container.__name__)
def test_well_formed_messages_still_build_the_prompt(model, container):
    messages = container(
        [
            {"role": "system", "content": "be brief"},
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": {"answer": 1}},
        ]
    )
    assert model.model_validate({"messages": messages}).prompt == 'hello\n{"answer":1}'
