# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from dataclasses import dataclass
from typing import Any, ClassVar

from .base import SenderRecipient
from .message import Message, MessageContent, MessageRole


@dataclass(slots=True)
class AssistantResponseContent(MessageContent):
    """Content for assistant responses; holds extracted text in assistant_response."""

    _ALSO_READ: ClassVar[frozenset[str]] = frozenset()

    assistant_response: str = ""

    @property
    def role(self) -> MessageRole:
        return MessageRole.ASSISTANT

    @property
    def response(self) -> str:
        """Alias for assistant_response."""
        return self.assistant_response

    @property
    def rendered(self) -> str:
        return self.assistant_response

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AssistantResponseContent":
        """Construct from dict using assistant_response key."""
        cls._check_names(data)
        assistant_response = data.get("assistant_response", "")
        return cls(assistant_response=assistant_response)


class AssistantResponse(Message):
    """Message representing an AI assistant's reply; raw model output in metadata["model_response"]."""

    _role: ClassVar[MessageRole] = MessageRole.ASSISTANT
    _content_type: ClassVar[type] = AssistantResponseContent
    content: AssistantResponseContent
    recipient: SenderRecipient | None = MessageRole.USER

    @property
    def response(self) -> str:
        return self.content.assistant_response

    @property
    def model_response(self) -> dict | list[dict]:
        """Raw provider response stored in metadata."""
        return self.metadata.get("model_response", {})
