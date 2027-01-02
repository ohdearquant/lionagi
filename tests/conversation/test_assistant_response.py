# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

import pytest

from lionagi.conversation.message import AssistantResponse, AssistantResponseContent, MessageRole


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
