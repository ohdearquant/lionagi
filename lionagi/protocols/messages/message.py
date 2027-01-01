# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

import marshal
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, ClassVar

from pydantic import BaseModel, Field, PrivateAttr, field_serializer, field_validator

from lionagi.ln._utils import quick_factory
from lionagi.ln.types import DataClass, ModelConfig

from ..generic.element import Element
from .base import (
    MessageRole,
    SenderRecipient,
    serialize_sender_recipient,
    validate_sender_recipient,
)


class _Kept(dict):
    """What was rendered of a message. A copy of the message, and one that is saved, begins without it."""

    def __reduce__(self):
        return _Kept, ()


def _rendered_once(message: "Message", part: str, shown: Any, render: Callable[[], Any]) -> Any:
    """`render()`, or what it gave the last time this part of the message was shown from the same values.

    `shown` is all that the rendering is made of. Its bytes are compared, so a change in it at any depth is seen.
    Equal values may have other bytes, which costs one more rendering. Only text, numbers, lists, tuples and dicts are
    compared: with anything else in it, such as an object of a class, it is rendered each time."""
    try:
        written = marshal.dumps(shown)
    except ValueError:
        return render()
    kept = message._render_cache.get(part)
    if kept is not None and kept[0] == written:
        return kept[1]
    made = render()
    try:
        if _is_plain(shown):
            message._render_cache[part] = written, made
    except RecursionError:  # it holds itself
        pass
    return made


def _is_plain(value: Any) -> bool:
    if isinstance(value, dict):
        return all(map(_is_plain, value)) and all(map(_is_plain, value.values()))
    if isinstance(value, list | tuple):
        return all(map(_is_plain, value))
    return value is None or type(value) in (str, int, float, bool)


def _own(value: Any) -> Any:
    """The value with its lists and dicts copied, so that a change of the caller's does not reach the message.
    One that holds itself is kept as it is."""
    try:
        return _copied(value)
    except RecursionError:
        return value


def _copied(value: Any) -> Any:
    if isinstance(value, list):
        return [_copied(item) for item in value]
    if isinstance(value, dict):
        return {key: _copied(item) for key, item in value.items()}
    return value


@dataclass(slots=True)
class MessageContent(DataClass):
    """A base class for message content structures."""

    _config: ClassVar[ModelConfig] = ModelConfig(none_as_sentinel=True)

    def __setattr__(self, name: str, value: Any) -> None:
        object.__setattr__(self, name, _own(value))

    def __post_init__(self) -> None:
        DataClass.__post_init__(self)
        for name in self.field_names():
            object.__setattr__(self, name, _own(getattr(self, name)))

    @property
    def rendered(self) -> str | list[dict[str, Any]]:
        """What a model is shown of the content: a text, or a list of parts when it has images."""
        raise NotImplementedError("Subclasses must implement rendered property.")

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "MessageContent":
        """Create an instance from a dictionary."""
        raise NotImplementedError("Subclasses must implement from_dict method.")


class Message(Element):
    """Base class for all messages; subclasses fix their role via _role ClassVar."""

    _role: ClassVar[MessageRole] = MessageRole.UNSET
    _content_type: ClassVar[type] = MessageContent
    _FIELDS_IN_1X: ClassVar[tuple[str, ...]] = ("embedding",)

    content: Any = None
    _render_cache: dict[str, tuple[bytes, Any]] = PrivateAttr(default_factory=quick_factory(_Kept))

    @field_validator("content", mode="before")
    @classmethod
    def _validate_content(cls, v: Any) -> Any:
        t = cls._content_type
        # base Message is a generic envelope (content: Any); only roled subclasses coerce
        if t is MessageContent:
            return v
        if v is None:
            return t()
        if isinstance(v, dict):
            return t.from_dict(v)
        if isinstance(v, t):
            return v
        raise TypeError(f"content must be dict or {t.__name__} instance")

    @field_serializer("content")
    def _serialize_content(self, value: Any) -> Any:
        if isinstance(value, Element):
            return value.to_dict()
        if isinstance(value, BaseModel):
            return value.model_dump()
        if isinstance(value, DataClass):
            return value.to_dict(exclude=value._config.serialize_exclude or None)
        return value

    def __init__(self, **kwargs):
        kwargs.pop("role", None)
        # Older recordings serialized the unused template slot as null.
        if kwargs.get("template", ...) is None and "template" not in type(self).model_fields:
            kwargs.pop("template")
        super().__init__(**kwargs)

    sender: SenderRecipient | None = MessageRole.UNSET
    recipient: SenderRecipient | None = MessageRole.UNSET
    channel: str | None = Field(
        None, description="Optional namespace for message grouping/filtering"
    )

    @property
    def role(self) -> MessageRole:
        return self.__class__._role

    @field_serializer("sender", "recipient")
    def _serialize_sender_recipient(self, value: SenderRecipient) -> str:
        return serialize_sender_recipient(value)

    @field_validator("sender", "recipient")
    def _validate_sender_recipient(cls, v):
        if v is None:
            return None
        return validate_sender_recipient(v)

    def model_dump(self, **kw):
        d = super().model_dump(**kw)
        d["role"] = self.role.value if isinstance(self.role, MessageRole) else str(self.role)
        return d

    @property
    def chat_msg(self) -> dict[str, Any] | None:
        """The message as a provider's chat payload has it, or None when it cannot be rendered."""
        role = self.role.value if isinstance(self.role, MessageRole) else str(self.role)
        try:
            return {"role": role, "content": self.rendered}
        except Exception:
            return None

    @property
    def rendered(self) -> str | list[dict[str, Any]]:
        """What a model is shown of the message: `content.rendered`, or the text of a content that has none."""
        if hasattr(self.content, "rendered"):
            return self.content.rendered
        return str(self.content) if self.content is not None else ""

    def update(self, sender=None, recipient=None, **kw):
        """Update sender, recipient, and/or content fields in place."""
        if sender:
            self.sender = validate_sender_recipient(sender)
        if recipient:
            self.recipient = validate_sender_recipient(recipient)
        if kw and hasattr(self.content, "to_dict"):
            _dict = self.content.to_dict()
            _dict.update(kw)
            self.content = type(self.content).from_dict(_dict)

    def clone(self) -> "Message":
        """Create a clone with a new ID but reference to original."""
        data = self.to_dict()
        original_id = data.pop("id")
        data.pop("created_at")
        data.pop("role", None)

        cloned = type(self).from_dict(data)
        cloned.metadata["clone_from"] = str(original_id)
        return cloned


RoledMessage = Message


# File: lionagi/protocols/messages/message.py
