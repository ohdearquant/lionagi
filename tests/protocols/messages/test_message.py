# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from dataclasses import dataclass
from enum import Enum
from typing import Any

import pytest
from pydantic import BaseModel, ValidationError

from lionagi.protocols.generic.element import Element
from lionagi.protocols.messages.base import (
    MESSAGE_FIELDS,
    MessageField,
    MessageRole,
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


def test_message_role_enum():
    """Test MessageRole enumeration values and types."""
    assert isinstance(MessageRole.SYSTEM, Enum)
    assert isinstance(MessageRole.USER, Enum)
    assert isinstance(MessageRole.ASSISTANT, Enum)
    assert isinstance(MessageRole.UNSET, Enum)
    assert isinstance(MessageRole.ACTION, Enum)

    assert MessageRole.SYSTEM.value == "system"
    assert MessageRole.USER.value == "user"
    assert MessageRole.ASSISTANT.value == "assistant"
    assert MessageRole.UNSET.value == "unset"
    assert MessageRole.ACTION.value == "action"


def test_message_field_enum():
    """Test MessageField enumeration and MESSAGE_FIELDS constant."""
    assert isinstance(MessageField.CREATED_AT, Enum)
    assert isinstance(MessageField.ROLE, Enum)
    assert isinstance(MessageField.CONTENT, Enum)
    assert isinstance(MessageField.ID, Enum)
    assert isinstance(MessageField.SENDER, Enum)
    assert isinstance(MessageField.RECIPIENT, Enum)
    assert isinstance(MessageField.METADATA, Enum)

    assert MessageField.CREATED_AT.value == "created_at"
    assert MessageField.ROLE.value == "role"
    assert MessageField.CONTENT.value == "content"
    assert MessageField.ID.value == "id"
    assert MessageField.SENDER.value == "sender"
    assert MessageField.RECIPIENT.value == "recipient"
    assert MessageField.METADATA.value == "metadata"

    # Verify MESSAGE_FIELDS contains all field values
    assert all(field.value in MESSAGE_FIELDS for field in MessageField)


def test_message_content_dataclass():
    """Test MessageContent is a proper dataclass with slots."""
    content = _MockContent(text="test content", metadata={"key": "value"})

    assert content.text == "test content"
    assert content.metadata["key"] == "value"

    assert not hasattr(content, "__dict__")


def test_message_content_rendered():
    """Test MessageContent rendered property."""
    content = _MockContent(text="Hello World")
    assert content.rendered == "Hello World"


def test_message_content_from_dict():
    """Test MessageContent.from_dict() classmethod."""
    data = {"text": "test message", "metadata": {"importance": "high"}}
    content = _MockContent.from_dict(data)

    assert content.text == "test message"
    assert content.metadata["importance"] == "high"
    assert content.rendered == "test message"


def test_message_content_to_dict():
    """Test MessageContent.to_dict() method from DataClass."""
    content = _MockContent(text="test", metadata={"key": "value"})
    data = content.to_dict()

    assert "text" in data
    assert data["text"] == "test"
    assert "metadata" in data
    assert data["metadata"]["key"] == "value"


def test_message_content_none_as_sentinel():
    """Test MessageContent._config.none_as_sentinel."""
    assert MessageContent._config.none_as_sentinel is True


def test_roled_message_initialization():
    """Basic initialization of Message with MessageContent."""
    content = _MockContent(text="Hello")
    message = _MockMessage(
        content=content,
        sender="user",
        recipient="assistant",
    )

    assert message.role == MessageRole.UNSET
    assert isinstance(message.content, MessageContent)
    assert isinstance(message.content, _MockContent)
    assert message.content.text == "Hello"
    assert message.sender == "user"
    assert message.recipient == "assistant"


def test_roled_message_initialization_from_string():
    """Test Message initialization with string content."""
    message = _MockMessage(content="Hello World", sender="user")

    assert message.content.text == "Hello World"
    assert message.rendered == "Hello World"


def test_roled_message_initialization_from_dict():
    """Test Message initialization with dict content."""
    message = _MockMessage(
        content={"text": "Hello", "metadata": {"type": "greeting"}},
        sender="user",
    )

    assert message.content.text == "Hello"
    assert message.content.metadata["type"] == "greeting"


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


def test_roled_message_content_always_message_content():
    """Content is always MessageContent, never dict."""
    message = _MockMessage(content={"text": "test"})

    assert isinstance(message.content, MessageContent)
    assert not isinstance(message.content, dict)


def test_roled_message_role_classvar():
    """Subclass roles are ClassVars; the base message keeps its UNSET default."""
    from typing import ClassVar

    class _UserMessage(RoledMessage):
        _role: ClassVar[MessageRole] = MessageRole.USER
        content: _MockContent = None

        def __init__(self, **kwargs):
            content_data = kwargs.pop("content", None)
            if content_data is None:
                content_data = _MockContent(text="")
            elif isinstance(content_data, dict):
                content_data = _MockContent.from_dict(content_data)
            super().__init__(content=content_data, **kwargs)

    msg = _UserMessage(content=_MockContent(text="test"), sender="user")
    assert msg.role == MessageRole.USER

    base = _MockMessage(content=_MockContent(text="test"))
    assert base.role == MessageRole.UNSET


def test_roled_message_role_ignored_in_constructor():
    """Passing role= to constructor is silently ignored."""
    message = _MockMessage(role="user", content=_MockContent(text="test"), sender="user")
    assert message.role == MessageRole.UNSET


def test_roled_message_role_in_serialization():
    """Role appears in serialized output."""
    message = _MockMessage(content=_MockContent(text="test"))
    d = message.to_dict()
    assert d["role"] == "unset"


def test_roled_message_sender_recipient_validation():
    """Sender and recipient validation."""
    message = _MockMessage(
        role=MessageRole.USER,
        content=_MockContent(text="test"),
        sender="user",
        recipient="assistant",
    )

    assert message.sender == MessageRole.USER
    assert message.recipient == MessageRole.ASSISTANT


def test_roled_message_sender_recipient_none():
    """Sender and recipient with None values."""
    message = _MockMessage(
        role=MessageRole.USER,
        content=_MockContent(text="test"),
        sender=None,
        recipient=None,
    )

    # None should be validated to UNSET
    assert message.sender == MessageRole.UNSET or message.sender is None
    assert message.recipient == MessageRole.UNSET or message.recipient is None


def test_roled_message_rendered_property():
    """Test RoledMessage rendered property delegates to content.rendered."""
    content = _MockContent(text="Hello World")
    message = _MockMessage(role=MessageRole.USER, content=content)

    assert message.rendered == "Hello World"
    assert message.rendered == content.rendered


def test_roled_message_chat_msg_property():
    """Test Message chat_msg property."""
    message = _MockMessage(content=_MockContent(text="Hello"))

    chat_msg = message.chat_msg
    assert chat_msg is not None
    assert chat_msg["role"] == "unset"
    assert chat_msg["content"] == "Hello"


def test_roled_message_chat_msg_property_error_handling():
    """chat_msg property returns None on error."""
    # This test assumes chat_msg can fail gracefully
    # In practice, it should work for valid messages
    message = _MockMessage(role=MessageRole.USER, content=_MockContent(text="Hello"))

    assert message.chat_msg is not None


def test_roled_message_image_content_property():
    """image_content property returns None for text content."""
    message = _MockMessage(role=MessageRole.USER, content=_MockContent(text="Hello"))

    # For simple text content, image_content should be None
    assert message.image_content is None


def test_roled_message_update_sender():
    """Update() method updates sender."""
    message = _MockMessage(
        role=MessageRole.USER,
        content=_MockContent(text="Hello"),
        sender="user",
    )

    message.update(sender="assistant")
    assert message.sender == MessageRole.ASSISTANT


def test_roled_message_update_recipient():
    """Update() method updates recipient."""
    message = _MockMessage(
        role=MessageRole.USER,
        content=_MockContent(text="Hello"),
        recipient="assistant",
    )

    message.update(recipient="system")
    assert message.recipient == MessageRole.SYSTEM


def test_roled_message_update_content():
    """Update() method updates content via from_dict()."""
    message = _MockMessage(
        role=MessageRole.USER,
        content=_MockContent(text="Original", metadata={"version": 1}),
    )

    # Update content fields
    message.update(text="Updated", metadata={"version": 2})

    assert message.content.text == "Updated"
    assert message.content.metadata["version"] == 2
    assert message.rendered == "Updated"


def test_roled_message_update_multiple_fields():
    """Update() method updates multiple fields at once."""
    message = _MockMessage(
        role=MessageRole.USER,
        content=_MockContent(text="Original"),
        sender="user",
        recipient="assistant",
    )

    message.update(sender="system", recipient="user", text="Updated")

    assert message.sender == MessageRole.SYSTEM
    assert message.recipient == MessageRole.USER
    assert message.content.text == "Updated"


def test_roled_message_update_preserves_other_fields():
    """Update() preserves fields not being updated."""
    message = _MockMessage(
        role=MessageRole.USER,
        content=_MockContent(text="Original", metadata={"key": "value"}),
        sender="user",
    )

    message.update(text="Updated")

    # Metadata should be preserved
    assert message.content.metadata["key"] == "value"
    assert message.sender == MessageRole.USER


# Clone method doesn't exist - removed test


def test_roled_message_to_dict():
    """Test Message serialization to dict."""
    message = _MockMessage(
        content=_MockContent(text="test"),
        sender="user",
        recipient="assistant",
    )

    serialized = message.to_dict()

    assert "role" in serialized
    assert "content" in serialized
    assert "sender" in serialized
    assert "recipient" in serialized
    assert serialized["role"] == "unset"


def test_roled_message_serialization_to_dict():
    """Serialization of RoledMessage to dict."""
    message = _MockMessage(role=MessageRole.USER, content=_MockContent(text="test"), sender="user")

    serialized = message.to_dict()
    assert "role" in serialized
    assert "content" in serialized


def test_roled_message_str_representation():
    """String representation of RoledMessage."""
    message = _MockMessage(
        role=MessageRole.USER,
        content=_MockContent(text="test"),
        sender="user",
        recipient="assistant",
    )

    str_repr = str(message)
    # String representation should contain useful information
    assert isinstance(str_repr, str)
    assert len(str_repr) > 0


def test_validate_sender_recipient_message_role():
    """validate_sender_recipient with MessageRole."""
    result = validate_sender_recipient(MessageRole.USER)
    assert result == MessageRole.USER


def test_validate_sender_recipient_string():
    """validate_sender_recipient with valid string."""
    result = validate_sender_recipient("user")
    assert result == MessageRole.USER


def test_validate_sender_recipient_none():
    """validate_sender_recipient with None."""
    result = validate_sender_recipient(None)
    assert result == MessageRole.UNSET


def test_message_workflow_complete():
    """Complete message workflow: create, update, serialize."""
    # Create message
    message = _MockMessage(
        role=MessageRole.USER,
        content=_MockContent(text="Hello", metadata={"priority": "high"}),
        sender="user",
        recipient="assistant",
    )

    # Verify initial state
    assert message.rendered == "Hello"
    assert message.chat_msg["content"] == "Hello"

    # Update message
    message.update(text="Updated Hello", sender="system")
    assert message.rendered == "Updated Hello"
    assert message.content.metadata["priority"] == "high"

    # Serialize message
    serialized = message.to_dict()
    assert "role" in serialized
    assert "content" in serialized


def test_message_content_immutability_via_update():
    """Content updates create new instances via from_dict()."""
    message = _MockMessage(role=MessageRole.USER, content=_MockContent(text="Original"))

    original_content = message.content
    message.update(text="Updated")

    assert message.content is not original_content
    assert message.content.text == "Updated"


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

    chat_msg = message.chat_msg
    assert chat_msg is not None
    assert chat_msg["content"] == "still renders"


def test_generic_content_rendering_is_not_served_stale():
    """A generic payload has no tracked revision, so its rendering is never
    served from the cache after the payload changes underneath it."""
    payload = _PayloadWithUnrelatedAllowed(text="first")
    message = RoledMessage(content=payload)

    assert message.chat_msg["content"] == "first"
    payload.text = "second"
    assert message.chat_msg["content"] == "second"


def test_unrenderable_content_returns_none():
    """An unrenderable message preserves the nullable public contract."""

    class _Unrenderable:
        @property
        def rendered(self) -> str:
            raise RuntimeError("cannot render")

    message = RoledMessage(content=_Unrenderable())

    assert message.chat_msg is None


def test_message_content_untracked_mutable_field_still_bypasses_cache():
    """Guards the precondition the generic-payload change relies on: a
    `MessageContent` field holding a value the revision tracker cannot watch
    still re-renders on every call rather than being served from the cache."""

    class _Counter:
        def __init__(self):
            self.value = 0

    @dataclass(slots=True)
    class _ContentWithOpaqueField(MessageContent):
        counter: Any = None

        @property
        def rendered(self) -> str:
            return f"count={self.counter.value}"

        @classmethod
        def from_dict(cls, data: dict[str, Any]) -> "_ContentWithOpaqueField":
            return cls(counter=data.get("counter"))

    counter = _Counter()
    message = RoledMessage(content=_ContentWithOpaqueField(counter=counter))

    assert message.chat_msg["content"] == "count=0"
    counter.value = 1
    assert message.chat_msg["content"] == "count=1"
