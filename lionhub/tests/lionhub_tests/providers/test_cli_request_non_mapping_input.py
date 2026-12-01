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


@pytest.mark.parametrize(
    ("model", "continued"),
    [(model, {}) for model in MODELS]
    + [
        (ClaudeCodeRequest, {"resume": "session"}),
        (ClaudeCodeRequest, {"continue_conversation": True}),
        (GeminiCodeRequest, {"resume": "session"}),
        (GeminiCodeRequest, {"continue_recent": True}),
    ],
    ids=repr,
)
@pytest.mark.parametrize(
    "empty", [lambda: iter(()), lambda: (m for m in ())], ids=["iterator", "generator"]
)
def test_an_empty_one_shot_iterable_is_refused_like_an_empty_list(model, continued, empty):
    with pytest.raises(ValidationError) as listed:
        model.model_validate({"messages": [], **continued})
    with pytest.raises(ValidationError) as excinfo:
        model.model_validate({"messages": empty(), **continued})
    errors = excinfo.value.errors()
    assert [error["type"] for error in errors] == ["value_error"]
    assert errors[0]["msg"] == listed.value.errors()[0]["msg"]


@pytest.mark.parametrize(
    ("model", "continued"),
    [
        (ClaudeCodeRequest, {"resume": "session"}),
        (GeminiCodeRequest, {"resume": "session"}),
    ],
    ids=repr,
)
def test_a_one_shot_iterable_in_a_continued_session_uses_its_last_message(model, continued):
    messages = iter(
        [
            {"role": "system", "content": "be brief"},
            {"role": "user", "content": "first"},
            {"role": "user", "content": "last"},
        ]
    )
    assert model.model_validate({"messages": messages, **continued}).prompt == "last"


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
