# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from datetime import datetime

import pytest

from lionagi.conversation.message import MessageRole, System, SystemContent

DEFAULT = "You are a helpful AI assistant. Let's think step by step."


def test_content_is_given_as_an_object_a_dict_or_nothing():
    given = SystemContent(system_message="be exact", system_datetime="2024-01-01T12:00")
    assert System(content=given).content is given
    assert System(content=given.to_dict()).content == given
    for empty in (None, {}):
        assert System(content=empty).content == SystemContent(DEFAULT, None)
    assert System().rendered == DEFAULT
    for wrong in ("text", 123):
        with pytest.raises(TypeError, match="content must be dict or SystemContent"):
            System(content=wrong)
    with pytest.raises(AttributeError):
        given.unknown = 1


@pytest.mark.parametrize(
    ("given", "kept"), [("2024-01-01", "2024-01-01"), (False, None), (None, None)]
)
def test_the_time_stands_before_the_text(given, kept):
    content = SystemContent.from_dict({"system_message": "be exact", "system_datetime": given})
    assert content.system_datetime == kept
    assert content.rendered == (f"System Time: {kept}\n\nbe exact" if kept else "be exact")


def test_true_is_the_time_of_now_to_the_minute():
    now = datetime.fromisoformat(SystemContent.from_dict({"system_datetime": True}).system_datetime)
    assert now.utcoffset().total_seconds() == 0 and now.second == 0
    assert abs((datetime.now(now.tzinfo) - now).total_seconds()) < 120


def test_a_system_message_goes_from_the_system_to_the_assistant():
    system = System(content={"system_message": "be exact"})
    assert (system.role, system.sender, system.recipient) == (
        MessageRole.SYSTEM,
        MessageRole.SYSTEM,
        MessageRole.ASSISTANT,
    )
    assert system.chat_msg == {"role": "system", "content": "be exact"}
    read = System.from_dict(system.to_dict() | {"recipient": "user"})
    assert read.content == system.content and read.recipient is MessageRole.USER


def test_update_changes_what_it_is_given():
    system = System(content={"system_message": "first"})
    system.update(system_message="second", recipient="user")
    assert system.rendered == "second" and system.recipient is MessageRole.USER
    system.update(system_datetime="2024-01-01")
    assert system.rendered == "System Time: 2024-01-01\n\nsecond"


@pytest.mark.parametrize("text", [5, None, ["be exact"], {"role": "system"}])
def test_a_system_message_that_is_no_text_is_refused(text):
    with pytest.raises(TypeError, match=f"is a text, not {type(text).__name__}"):
        System(content={"system_message": text})
