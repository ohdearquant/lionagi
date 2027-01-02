# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from dataclasses import dataclass
from typing import Any

import pytest
from pydantic import BaseModel, ValidationError

from lionagi.protocols.generic.element import Element
from lionagi.protocols.messages import ActionRequest, ActionResponse, AssistantResponse, System
from lionagi.protocols.messages.base import (
    MessageRole,
    serialize_sender_recipient,
    validate_sender_recipient,
)
from lionagi.protocols.messages.instruction import Instruction
from lionagi.protocols.messages.message import Message, MessageContent, RoledMessage


@dataclass(slots=True)
class _MockContent(MessageContent):
    """Mock implementation of MessageContent for testing purposes."""

    text: str = ""
    metadata: dict[str, Any] | None = None

    @property
    def rendered(self) -> str:
        """Render the content as a string."""
        return self.text

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "_MockContent":
        """Create an instance from a dictionary."""
        return cls(
            text=data.get("text", ""),
            metadata=data.get("metadata"),
        )


class _MockMessage(RoledMessage):
    """Mock implementation of RoledMessage for testing."""

    content: _MockContent = None

    def __init__(self, **kwargs):
        # Extract content fields to create _MockContent
        content_data = kwargs.pop("content", None)
        if content_data is None:
            content_data = _MockContent(text="")
        elif isinstance(content_data, dict):
            content_data = _MockContent.from_dict(content_data)
        elif isinstance(content_data, str):
            content_data = _MockContent(text=content_data)

        super().__init__(content=content_data, **kwargs)


def test_a_message_has_a_role_of_its_class_and_two_ends():
    message = _MockMessage(content="hello", role="unset", sender="user", recipient="someone")
    assert message.role is MessageRole.UNSET
    assert (message.sender, message.recipient) == (MessageRole.USER, "someone")
    assert message.rendered == "hello"
    assert message.chat_msg == {"role": "unset", "content": "hello"}
    for written in (message.to_dict(), message.model_dump()):
        assert (written["role"], written["sender"], written["recipient"]) == (
            "unset",
            "user",
            "someone",
        )
        assert written["content"] == {"text": "hello"}
    nobody = _MockMessage(sender=None, recipient=None)
    assert nobody.sender is None and nobody.recipient is None
    assert nobody.to_dict()["sender"] is None


def test_a_role_that_is_not_the_one_of_the_class_is_refused():
    for cls in (Message, System, AssistantResponse):
        for make in (lambda d: cls(**d), cls.from_dict):
            with pytest.raises(
                ValidationError if make == cls.from_dict else ValueError, match="not 'user'"
            ):
                make({"role": "user", "content": {}})
    for role in ("user", MessageRole.USER, None):
        assert Instruction(content={"instruction": "add"}, role=role).role is MessageRole.USER


NAMED = [
    (System, "system_message"),
    (Instruction, "instruction"),
    (AssistantResponse, "assistant_response"),
    (ActionRequest, "function"),
    (ActionResponse, "function"),
]


@pytest.mark.parametrize(("cls", "name"), NAMED)
def test_a_name_the_content_does_not_have_is_refused(cls, name):
    with pytest.raises(ValidationError, match=f"has no field 'wrong'. It has: .*{name}"):
        cls(content={name: "text", "wrong": 1})
    message = cls(content={name: "text"})
    with pytest.raises(ValueError, match="has no field 'wrong'"):
        message.update(wrong=1)
    assert getattr(message.content, name) == "text"


@pytest.mark.parametrize(("cls", "name"), NAMED)
@pytest.mark.parametrize("mode", ["json", "db"])
def test_a_name_that_an_early_1x_saved_is_in_the_metadata(cls, name, mode):
    saved = cls(content={name: "text"}, metadata={"content_1x": "mine"}).to_dict(mode=mode)
    saved["content"]["request_fields"] = {"a": "int"}
    read = Element.from_dict(saved)
    assert type(read) is cls and getattr(read.content, name) == "text"
    assert read.metadata == {
        "content_1x": "mine",
        "content_1x_1x": {"request_fields": {"a": "int"}},
    }
    assert "request_fields" in saved["content"]  # the dict it was read from is as it was


def test_content_without_fields_is_not_updated():
    message = Message(content={"a": 1})
    with pytest.raises(TypeError, match="has no fields"):
        message.update(a=2)
    message.update(sender="user")
    assert message.sender is MessageRole.USER and message.content == {"a": 1}


def test_content_without_a_text_of_its_own():
    assert Message(content=5).rendered == "5"
    assert Message(content=None).rendered == ""
    for missing in (lambda: MessageContent().rendered, lambda: MessageContent.from_dict({})):
        with pytest.raises(NotImplementedError):
            missing()


def test_update_makes_new_content_and_keeps_the_rest():
    message = _MockMessage(content={"text": "first", "metadata": {"a": 1}}, sender="user")
    before = message.content
    message.update(text="second", recipient="system")
    assert before == _MockContent(text="first", metadata={"a": 1})
    assert message.content == _MockContent(text="second", metadata={"a": 1})
    assert (message.sender, message.recipient) == (MessageRole.USER, MessageRole.SYSTEM)
    message.update(sender="assistant")
    assert message.sender is MessageRole.ASSISTANT and message.content.text == "second"


def test_a_clone_is_a_new_message_that_names_the_first():
    message = Instruction(content={"instruction": "add"}, sender="user")
    clone = message.clone()
    assert type(clone) is Instruction and clone.id != message.id
    assert clone.content == message.content and clone.content is not message.content
    assert clone.sender == message.sender
    assert clone.metadata == {"clone_from": str(message.id)} and message.metadata == {}


def test_who_sends_is_a_role_an_id_or_a_name():
    someone = Element()
    for given, kept in (
        (None, MessageRole.UNSET),
        (MessageRole.USER, MessageRole.USER),
        *((role.value, role) for role in MessageRole),
        (someone, someone.id),
        (someone.id, someone.id),
        (str(someone.id), someone.id),
        ("a name", "a name"),
    ):
        assert validate_sender_recipient(given) == kept
    for wrong in (123, [1]):
        with pytest.raises(ValueError, match="Invalid sender or recipient"):
            validate_sender_recipient(wrong)
    for given, written in (
        (None, None),
        (someone, str(someone.id)),
        (someone.id, str(someone.id)),
        (MessageRole.USER, "user"),
        ("a name", "a name"),
        (5, "5"),
    ):
        assert serialize_sender_recipient(given) == written


@pytest.mark.parametrize(
    ("key", "value"), [("template", "obsolete template"), ("unexpected", None)]
)
def test_message_restore_still_refuses_unknown_fields(key, value):
    stored = _MockMessage(content="stored message").to_dict()
    stored[key] = value

    with pytest.raises(ValidationError) as refused:
        _MockMessage.from_dict(stored)

    (problem,) = refused.value.errors()
    assert problem["loc"] == (key,)
    assert problem["type"] == "extra_forbidden"


def test_message_restore_preserves_declared_template_field():
    class _MessageWithTemplate(_MockMessage):
        template: str | None

    original = _MessageWithTemplate(content="stored message", template=None)
    restored = _MessageWithTemplate.from_dict(original.to_dict())
    assert restored.template is None
    assert "template" in restored.model_fields_set


def test_message_restore_drops_unused_null_template():
    stored = _MockMessage(content="stored message").to_dict()
    stored["template"] = None

    restored = _MockMessage.from_dict(stored)

    assert "template" not in restored.to_dict()
    assert "template" not in restored.model_fields_set


class _Point(BaseModel):
    x: int = 1


@pytest.mark.parametrize(
    ("content", "written"),
    [
        (_Point(), {"x": 1}),
        ({"a": [1]}, {"a": [1]}),
        ("text", "text"),
        (None, None),
    ],
)
def test_any_content_of_a_plain_message_is_written(content, written):
    message = Message(content=content)
    assert message.model_dump()["content"] == written
    assert message.to_dict(mode="json")["content"] == written
    assert Message.from_dict(message.to_dict()).content == written


def test_an_element_as_content_is_written_with_the_name_of_its_class():
    inner = Element(metadata={"note": "kept"})
    written = Message(content=inner).to_dict()["content"]
    assert written == inner.to_dict()
    assert written["metadata"]["lion_class"] == Element.class_name(full=True)


@pytest.mark.parametrize("mode", ["json", "db"])
@pytest.mark.parametrize("through", [Element, Message, Instruction])
@pytest.mark.parametrize("embedding", [None, [], [0.5, 1.0]])
def test_the_embedding_of_a_1x_message_is_in_its_metadata(mode, through, embedding):
    message = Instruction(content={"instruction": "add"}, metadata={"note": "kept"})
    saved = message.to_dict(mode=mode) | {"embedding": embedding}
    read = through.from_dict(saved)
    assert type(read) is Instruction and read.id == message.id
    assert read.metadata == {"note": "kept"} | ({"embedding": embedding} if embedding else {})
    assert "embedding" not in read.to_dict()
    assert saved["embedding"] == embedding  # the dict it was read from is as it was


def test_a_message_that_1x_saved_with_an_embedding_is_read():
    saved = {  # by lionagi 1.6.1
        "id": "b7916893-7319-4ab6-bc47-b4cb716c101a",
        "created_at": 1798699673.634803,
        "metadata": {"lion_class": "lionagi.protocols.messages.instruction.Instruction"},
        "content": {"instruction": "hello"},
        "embedding": [0.25],
        "sender": "user",
        "recipient": "assistant",
        "channel": None,
        "role": "user",
    }
    read = Element.from_dict(saved)
    assert type(read) is Instruction and str(read.id) == saved["id"]
    assert read.content.instruction == "hello" and read.metadata == {"embedding": [0.25]}
    assert (read.sender, read.recipient) == ("user", "assistant")


class _Embedded(Message):
    embedding: list[float] | None = None


@pytest.mark.parametrize("through", [Element, Message, _Embedded])
def test_a_message_class_with_an_embedding_of_its_own_keeps_it(through):
    read = through.from_dict(_Embedded(content="text", embedding=[0.5]).to_dict())
    assert type(read) is _Embedded and read.embedding == [0.5] and read.metadata == {}


@pytest.mark.parametrize("key", ["metadata", "node_metadata"])
def test_metadata_of_the_same_name_as_a_1x_field_stays_as_it_is(key):
    saved = {"content": "text", "embedding": [0.5], key: {"embedding": "mine"}}
    assert Message.from_dict(saved).metadata == {"embedding": "mine", "embedding_1x": [0.5]}
    saved[key]["embedding_1x"] = "mine too"
    assert Message.from_dict(saved).metadata == saved[key] | {"embedding_1x_1x": [0.5]}
    assert set(saved[key]) == {
        "embedding",
        "embedding_1x",
    }  # the dict it was read from is as it was


class _PayloadWithUnrelatedAllowed:
    """Generic `Message.content` payload that happens to expose an `allowed`
    method unrelated to the `MessageContent` field enumerator."""

    def __init__(self, text: str = "still renders"):
        self.text = text

    def allowed(self, required):
        return ()

    @property
    def rendered(self) -> str:
        return self.text


def test_generic_content_with_unrelated_allowed_method_renders():
    """A payload carrying its own `allowed` method is not mistaken for a
    field enumerator, and its rendering survives the round trip."""
    message = RoledMessage(content=_PayloadWithUnrelatedAllowed())

    assert message.chat_msg["content"] == "still renders"


def test_generic_content_rendering_is_not_served_stale():
    """A payload of any class is rendered as it is now."""
    payload = _PayloadWithUnrelatedAllowed(text="first")
    message = RoledMessage(content=payload)

    assert message.chat_msg["content"] == "first"
    payload.text = "second"
    assert message.chat_msg["content"] == "second"


def test_content_that_cannot_be_rendered_says_why():

    class _Unrenderable:
        @property
        def rendered(self) -> str:
            raise RuntimeError("cannot render")

    message = RoledMessage(content=_Unrenderable())

    with pytest.raises(RuntimeError, match="cannot render"):
        _ = message.chat_msg
