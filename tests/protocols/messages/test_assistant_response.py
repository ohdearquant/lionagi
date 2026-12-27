# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

import pytest
from pydantic import BaseModel

from lionagi.protocols.messages.assistant_response import (
    AssistantResponse,
    AssistantResponseContent,
    parse_assistant_response,
)
from lionagi.protocols.messages.base import MessageRole


class AnthropicTextContent(BaseModel):
    type: str = "text"
    text: str


class AnthropicResponse(BaseModel):
    content: list[AnthropicTextContent]
    model: str = "claude-3-opus"


class OpenAIMessage(BaseModel):
    content: str | None = None


class OpenAIDelta(BaseModel):
    content: str | None = None


class OpenAIChoice(BaseModel):
    message: OpenAIMessage | None = None
    delta: OpenAIDelta | None = None


class OpenAIChatResponse(BaseModel):
    choices: list[OpenAIChoice]
    model: str = "gpt-4"


class OpenAIOutputText(BaseModel):
    type: str = "output_text"
    text: str


class OpenAIOutputMessage(BaseModel):
    type: str = "message"
    content: list[OpenAIOutputText]


class OpenAIResponsesAPIResponse(BaseModel):
    output: list[OpenAIOutputMessage]


class ClaudeCodeResponse(BaseModel):
    result: str


def test_parse_assistant_response_anthropic_format():
    """Parsing Anthropic format with content field"""
    response = AnthropicResponse(
        content=[
            AnthropicTextContent(type="text", text="Hello "),
            AnthropicTextContent(type="text", text="world!"),
        ]
    )

    text, model_response = parse_assistant_response(response)

    assert text == "Hello world!"
    assert isinstance(model_response, dict)
    assert "content" in model_response


def test_parse_assistant_response_anthropic_dict():
    """Parsing Anthropic format as dictionary"""
    response = {
        "content": [
            {"type": "text", "text": "First part "},
            {"type": "text", "text": "second part"},
        ]
    }

    text, model_response = parse_assistant_response(response)

    assert text == "First part second part"
    assert model_response == response


def test_parse_assistant_response_anthropic_string_content():
    """Parsing Anthropic format with string content"""
    response = {"content": "Simple string content"}

    text, model_response = parse_assistant_response(response)

    assert text == "Simple string content"


def test_parse_assistant_response_openai_chat_format():
    """Parsing OpenAI chat completion format with choices"""
    response = OpenAIChatResponse(
        choices=[
            OpenAIChoice(message=OpenAIMessage(content="Response 1")),
            OpenAIChoice(message=OpenAIMessage(content="Response 2")),
        ]
    )

    text, model_response = parse_assistant_response(response)

    assert text == "Response 1Response 2"
    assert isinstance(model_response, dict)
    assert "choices" in model_response


def test_parse_assistant_response_openai_streaming():
    """Parsing OpenAI streaming format with delta"""
    response = OpenAIChatResponse(
        choices=[
            OpenAIChoice(delta=OpenAIDelta(content="Hello ")),
        ]
    )

    text, model_response = parse_assistant_response(response)

    assert text == "Hello "


def test_parse_assistant_response_openai_responses_api():
    """Parsing OpenAI responses API format with output field"""
    response = OpenAIResponsesAPIResponse(
        output=[
            OpenAIOutputMessage(
                type="message",
                content=[
                    OpenAIOutputText(type="output_text", text="Part 1 "),
                    OpenAIOutputText(type="output_text", text="Part 2"),
                ],
            )
        ]
    )

    text, model_response = parse_assistant_response(response)

    assert text == "Part 1 Part 2"
    assert isinstance(model_response, dict)
    assert "output" in model_response


def test_parse_assistant_response_claude_code_format():
    """Parsing Claude Code format with result field"""
    response = ClaudeCodeResponse(result="Claude Code response")

    text, model_response = parse_assistant_response(response)

    assert text == "Claude Code response"
    assert isinstance(model_response, dict)
    assert "result" in model_response


def test_parse_assistant_response_raw_string():
    """Parsing raw string input"""
    response = "Simple text response"

    text, model_response = parse_assistant_response(response)

    assert text == "Simple text response"
    assert model_response == "Simple text response"


def test_parse_assistant_response_list_of_responses():
    """Parsing list of multiple responses"""
    responses = [
        {"content": [{"type": "text", "text": "First"}]},
        {"content": [{"type": "text", "text": " Second"}]},
    ]

    text, model_response = parse_assistant_response(responses)

    assert text == "First Second"
    assert isinstance(model_response, list)
    assert len(model_response) == 2


def test_parse_assistant_response_list_of_strings():
    """Parsing list of strings"""
    responses = ["Hello ", "world", "!"]

    text, model_response = parse_assistant_response(responses)

    assert text == "Hello world!"
    assert isinstance(model_response, list)
    assert len(model_response) == 3


def test_parse_assistant_response_empty_content():
    """Parsing response with empty/null content"""
    response = OpenAIChatResponse(choices=[OpenAIChoice(message=OpenAIMessage(content=None))])

    text, model_response = parse_assistant_response(response)

    assert text == ""


def test_parse_assistant_response_mixed_content_types():
    """Parsing response with mixed content types"""
    response = {
        "content": [
            {"type": "text", "text": "Text block"},
            {"type": "image", "data": "base64..."},  # Should be ignored
            "Plain string",
        ]
    }

    text, model_response = parse_assistant_response(response)

    assert text == "Text blockPlain string"


def test_assistant_response_content_initialization():
    """Basic initialization of AssistantResponseContent"""
    content = AssistantResponseContent(assistant_response="Test content")

    assert content.assistant_response == "Test content"
    assert hasattr(content, "__slots__")  # Verify slots=True


def test_assistant_response_content_default():
    """Default empty string initialization"""
    content = AssistantResponseContent()

    assert content.assistant_response == ""


def test_assistant_response_content_rendered_property():
    """Rendered property returns plain text"""
    content = AssistantResponseContent(assistant_response="Rendered text")

    assert content.rendered == "Rendered text"


def test_assistant_response_content_from_dict():
    """from_dict classmethod"""
    data = {"assistant_response": "From dict"}
    content = AssistantResponseContent.from_dict(data)

    assert isinstance(content, AssistantResponseContent)
    assert content.assistant_response == "From dict"


def test_assistant_response_content_from_dict_empty():
    """from_dict with missing field"""
    data = {}
    content = AssistantResponseContent.from_dict(data)

    assert content.assistant_response == ""


def test_assistant_response_initialization():
    """Basic initialization of AssistantResponse"""
    content = AssistantResponseContent(assistant_response="Test response")
    response = AssistantResponse(content=content)

    assert response.role == MessageRole.ASSISTANT
    assert response.content.assistant_response == "Test response"
    assert response.recipient == MessageRole.USER


def test_assistant_response_initialization_with_dict_content():
    """Initialization with dictionary content"""
    response = AssistantResponse(content={"assistant_response": "Dict content"})

    assert isinstance(response.content, AssistantResponseContent)
    assert response.content.assistant_response == "Dict content"


def test_assistant_response_initialization_with_none_content():
    """Initialization with None content creates empty content"""
    response = AssistantResponse(content=None)

    assert isinstance(response.content, AssistantResponseContent)
    assert response.content.assistant_response == ""


def test_assistant_response_content_validation_invalid_type():
    """Content validation raises TypeError for invalid types"""
    with pytest.raises(TypeError, match="content must be dict or AssistantResponseContent"):
        AssistantResponse(content="invalid string")


def test_assistant_response_sender_recipient():
    """Custom sender and recipient"""
    content = AssistantResponseContent(assistant_response="Test")
    response = AssistantResponse(
        content=content,
        sender="assistant",
        recipient="user",
    )

    assert response.sender == MessageRole.ASSISTANT
    assert response.recipient == MessageRole.USER


def test_from_response_anthropic():
    """from_response with Anthropic format"""
    response = AnthropicResponse(
        content=[AnthropicTextContent(type="text", text="Anthropic response")]
    )

    assistant_response = AssistantResponse.from_response(response)

    assert assistant_response.content.assistant_response == "Anthropic response"
    assert "model_response" in assistant_response.metadata
    assert isinstance(assistant_response.model_response, dict)


def test_from_response_openai_chat():
    """from_response with OpenAI chat format"""
    response = OpenAIChatResponse(
        choices=[OpenAIChoice(message=OpenAIMessage(content="OpenAI response"))]
    )

    assistant_response = AssistantResponse.from_response(
        response,
        sender="assistant",
        recipient="user",
    )

    assert assistant_response.content.assistant_response == "OpenAI response"
    assert assistant_response.sender == MessageRole.ASSISTANT
    assert assistant_response.recipient == MessageRole.USER


def test_from_response_raw_string():
    """from_response with raw string"""
    assistant_response = AssistantResponse.from_response("Plain text response")

    assert assistant_response.content.assistant_response == "Plain text response"
    assert assistant_response.model_response == "Plain text response"


def test_from_response_list_of_responses():
    """from_response with list of responses"""
    responses = [
        {"content": [{"type": "text", "text": "First "}]},
        {"content": [{"type": "text", "text": "Second"}]},
    ]

    assistant_response = AssistantResponse.from_response(responses)

    assert assistant_response.content.assistant_response == "First Second"
    assert isinstance(assistant_response.model_response, list)


def test_from_response_default_recipient():
    """from_response sets default recipient to USER"""
    response = "Test"
    assistant_response = AssistantResponse.from_response(response)

    assert assistant_response.recipient == MessageRole.USER


def test_from_response_custom_recipient():
    """from_response with custom recipient"""
    response = "Test"
    assistant_response = AssistantResponse.from_response(response, recipient="system")

    assert assistant_response.recipient == MessageRole.SYSTEM


def test_from_response_preserves_all_formats():
    """from_response with various formats"""
    test_cases = [
        (
            ClaudeCodeResponse(result="Claude response"),
            "Claude response",
        ),
        (
            {"result": "Dict with result"},
            "Dict with result",
        ),
        (
            OpenAIResponsesAPIResponse(
                output=[
                    OpenAIOutputMessage(
                        type="message",
                        content=[OpenAIOutputText(type="output_text", text="Responses API")],
                    )
                ]
            ),
            "Responses API",
        ),
    ]

    for response, expected_text in test_cases:
        assistant_response = AssistantResponse.from_response(response)
        assert assistant_response.content.assistant_response == expected_text


def test_model_response_property_access():
    """model_response property accesses metadata"""
    model_data = {"choices": [{"message": {"content": "Test"}}]}
    response = AssistantResponse(
        content=AssistantResponseContent(assistant_response="Test"),
        metadata={"model_response": model_data},
    )

    assert response.model_response == model_data


def test_model_response_property_empty():
    """model_response property returns empty dict if not set"""
    response = AssistantResponse(content=AssistantResponseContent(assistant_response="Test"))

    assert response.model_response == {}


def test_model_response_property_from_response():
    """model_response is populated by from_response"""
    original_response = OpenAIChatResponse(
        choices=[OpenAIChoice(message=OpenAIMessage(content="Test"))],
        model="gpt-4",
    )

    assistant_response = AssistantResponse.from_response(original_response)

    model_response = assistant_response.model_response
    assert isinstance(model_response, dict)
    assert "choices" in model_response
    assert model_response["model"] == "gpt-4"


def test_assistant_response_complete_workflow():
    """Complete workflow from raw response to message"""
    # Simulate real API response
    api_response = AnthropicResponse(
        content=[
            AnthropicTextContent(type="text", text="The answer is "),
            AnthropicTextContent(type="text", text="42."),
        ]
    )

    # Create AssistantResponse
    response = AssistantResponse.from_response(api_response, sender="assistant", recipient="user")

    # Verify all properties
    assert response.role == MessageRole.ASSISTANT
    assert response.content.assistant_response == "The answer is 42."
    assert response.sender == MessageRole.ASSISTANT
    assert response.recipient == MessageRole.USER
    assert "content" in response.model_response


def test_assistant_response_streaming_simulation():
    """Handling streaming-like responses"""
    # Simulate stream chunks
    chunks = [
        OpenAIChatResponse(choices=[OpenAIChoice(delta=OpenAIDelta(content="Hello"))]),
        OpenAIChatResponse(choices=[OpenAIChoice(delta=OpenAIDelta(content=" "))]),
        OpenAIChatResponse(choices=[OpenAIChoice(delta=OpenAIDelta(content="world"))]),
    ]

    response = AssistantResponse.from_response(chunks)

    assert response.content.assistant_response == "Hello world"
    assert isinstance(response.model_response, list)
    assert len(response.model_response) == 3


def test_assistant_response_empty_response():
    """Handling completely empty response"""
    response = AssistantResponse.from_response("")

    assert response.content.assistant_response == ""
    assert response.model_response == ""


def test_assistant_response_content_rendering():
    """Content rendering through rendered property"""
    response = AssistantResponse.from_response("Test content for rendering")

    assert response.content.rendered == "Test content for rendering"


def test_assistant_response_role_immutable():
    """Role is always ASSISTANT."""
    response = AssistantResponse(content=AssistantResponseContent(assistant_response="Test"))

    assert response.role == MessageRole.ASSISTANT
    # Role should be set at class level


@pytest.mark.parametrize(
    ("raw", "present", "tool"),
    [
        ("", True, False),
        ({"content": []}, False, False),
        ({"content": [{"type": "thinking", "thinking": "private"}]}, False, False),
        ({"content": [{"type": "text", "text": ""}]}, True, False),
        ({"content": [{"type": "tool_use", "input": {"text": ""}}]}, False, True),
        ({"content": [{"type": "server_tool_use"}, {"type": "text", "text": ""}]}, True, True),
        ({"choices": [{"message": {"content": None}}]}, False, False),
        ({"choices": [{"message": {"content": "", "tool_calls": []}}]}, True, False),
        ({"choices": [{"message": {"content": "", "function_call": {"name": "x"}}}]}, True, True),
        (
            {"choices": [{"delta": {"tool_calls": [{"id": "x"}]}}, {"delta": {"content": ""}}]},
            True,
            True,
        ),
        ({"output": [{"type": "message", "content": [{"type": "output_text"}]}]}, False, False),
        ({"output": [{"type": "function_call", "arguments": {"text": ""}}]}, False, True),
        ([{"content": ""}, {"output": [{"type": "function_call"}]}], True, True),
        ({"result": ""}, True, False),
        ({"unknown": ""}, False, False),
    ],
)
def test_blank_reply_records_supplied_text_and_calls(raw, present, tool):
    assert parse_assistant_response(raw) == ("", raw)
    reply = AssistantResponse.from_response(raw)
    for copy in (reply, reply.clone(), AssistantResponse.from_dict(reply.to_dict())):
        assert copy.response == ""
        assert copy.model_response == raw
        evidence = copy.metadata["reply_evidence"]
        assert evidence["text_present"] is present
        assert evidence["tool_call"] is tool


def test_blank_reply_respects_unset_fields_and_preserves_nonblank_history():
    for message, supplied in [(OpenAIMessage(), False), (OpenAIMessage(content=""), True)]:
        raw = OpenAIChatResponse(choices=[OpenAIChoice(message=message)])
        reply = AssistantResponse.from_response(raw)
        assert reply.metadata["reply_evidence"]["text_present"] is supplied
        assert reply.model_response == raw.model_dump(exclude_none=True, exclude_unset=True)

    raw = [{"content": " first"}, {"content": [{"type": "tool_use"}]}, " second "]
    reply = AssistantResponse.from_response(raw)
    assert reply.response == " first second "
    assert reply.metadata == {"model_response": raw}
    assert "reply_evidence" not in AssistantResponse(content={}).metadata


def test_parse_assistant_response_none_values():
    """Parsing response with None values doesn't crash"""
    response = {"content": None}

    text, model_response = parse_assistant_response(response)

    # Should not crash, returns empty string
    assert text == ""


def test_parse_assistant_response_malformed_structure():
    """Parsing with unexpected structure"""
    response = {"unexpected_field": "value"}

    text, model_response = parse_assistant_response(response)

    # Should handle gracefully
    assert text == ""
    assert model_response == response


def test_assistant_response_dataclass_slots():
    """AssistantResponseContent uses slots."""
    content = AssistantResponseContent(assistant_response="Test")

    # Verify slots behavior - should not be able to add arbitrary attributes
    with pytest.raises(AttributeError):
        content.new_attribute = "should fail"


def test_from_response_with_complex_nested_structure():
    """from_response handles complex nested structures"""
    complex_response = {
        "content": [
            {"type": "text", "text": "Part 1"},
            {"type": "text", "text": " Part 2"},
            {"type": "text", "text": " Part 3"},
        ],
        "metadata": {"model": "test", "usage": {"tokens": 100}},
    }

    assistant_response = AssistantResponse.from_response(complex_response)

    assert assistant_response.content.assistant_response == "Part 1 Part 2 Part 3"
    assert "content" in assistant_response.model_response
    assert "metadata" in assistant_response.model_response


def test_model_response_is_readonly_through_property():
    """model_response property provides read access to metadata."""
    response = AssistantResponse.from_response("Test")

    model_response = response.model_response
    # Modifying returned value shouldn't affect original
    if isinstance(model_response, dict):
        model_response["new_key"] = "new_value"
        # Original should still be accessible
        assert "model_response" in response.metadata
