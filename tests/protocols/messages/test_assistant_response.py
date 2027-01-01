# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

import pytest
from pydantic import BaseModel

from lionagi.protocols.messages import AssistantResponse, AssistantResponseContent, MessageRole


class _Message(BaseModel):
    content: str | None = None


class _Choice(BaseModel):
    message: _Message | None = None


class _Completion(BaseModel):
    choices: list[_Choice]
    model: str = "m"


def test_content_is_given_as_an_object_a_dict_or_nothing():
    given = AssistantResponseContent(assistant_response="hello")
    reply = AssistantResponse(content=given)
    assert reply.content is given
    assert AssistantResponse(content=given.to_dict()).content == given
    assert AssistantResponse(content=None).response == ""
    assert AssistantResponseContent.from_dict({}).response == ""
    assert reply.response == reply.rendered == given.response == given.rendered == "hello"
    assert reply.role is given.role is MessageRole.ASSISTANT
    assert reply.recipient is MessageRole.USER
    assert reply.model_response == {}
    with pytest.raises(TypeError, match="content must be dict or AssistantResponseContent"):
        AssistantResponse(content="hello")
    with pytest.raises(AttributeError):
        given.unknown = 1


def _text(text: str) -> dict:
    return {"type": "text", "text": text}


@pytest.mark.parametrize(
    ("raw", "text"),
    [
        ("plain", "plain"),
        ({"content": "one text"}, "one text"),
        (
            {"content": [_text("a "), {"type": "thinking", "thinking": "no"}, _text("b"), " c"]},
            "a b c",
        ),
        ({"choices": [{"message": {"content": "chat"}}]}, "chat"),
        ({"choices": {"message": {"content": "one choice"}}}, "one choice"),
        ({"choices": [{"index": 0}, {"delta": {"content": "delta"}}]}, "delta"),
        (
            {
                "output": [
                    {"type": "reasoning"},
                    {"type": "message", "content": [{"type": "output_text", "text": "x"}, "y"]},
                ]
            },
            "xy",
        ),
        ({"output": {"type": "message", "content": "no list"}}, ""),
        ({"result": "from a command line"}, "from a command line"),
        ({"unknown": 1}, ""),
        (
            [{"choices": [{"delta": {"content": t}}]} for t in ("Hello", " ", "world")],
            "Hello world",
        ),
        ([{"content": [_text("first ")]}, "second", 5], "first second"),
    ],
)
def test_the_text_of_each_provider_is_found(raw, text):
    reply = AssistantResponse.from_response(raw)
    assert reply.response == text and reply.model_response == raw
    assert reply.sender is None and reply.recipient is MessageRole.USER


def test_a_model_is_kept_as_what_it_was_given():
    raw = _Completion(choices=[_Choice(message=_Message(content="hi"))])
    reply = AssistantResponse.from_response(raw, sender="assistant", recipient="system")
    assert reply.response == "hi"
    assert reply.model_response == {"choices": [{"message": {"content": "hi"}}]}
    assert (reply.sender, reply.recipient) == (MessageRole.ASSISTANT, MessageRole.SYSTEM)


@pytest.mark.parametrize(
    ("raw", "text_present", "tool_call"),
    [
        ("", True, False),
        (" \n", True, False),
        (_Completion(choices=[_Choice(message=_Message())]), False, False),
        (_Completion(choices=[_Choice(message=_Message(content=""))]), True, False),
        ({"content": [{"type": "tool_use"}]}, False, True),
        ({"content": [], "stop_reason": "tool_use"}, False, True),
        ({"choices": [{"message": {"tool_calls": [{}]}}]}, False, True),
        ({"choices": [{"finish_reason": "tool_calls", "message": {}}]}, False, True),
        ({"output": [{"type": "function_call"}]}, False, True),
    ],
)
def test_a_blank_reply_says_what_was_in_it(raw, text_present, tool_call):
    evidence = AssistantResponse.from_response(raw).metadata["reply_evidence"]
    assert evidence == {"text_present": text_present, "tool_call": tool_call}


def test_a_reply_with_text_says_nothing_of_it():
    raw = [{"content": " first"}, {"content": [{"type": "tool_use"}]}, " second "]
    reply = AssistantResponse.from_response(raw)
    assert reply.response == " first second " and reply.metadata == {"model_response": raw}
    assert AssistantResponse(content={}).metadata == {}
