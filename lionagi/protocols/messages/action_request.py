# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from dataclasses import dataclass, field
from typing import Any, ClassVar

from lionagi.ln import copy

from .base import _coerce_id_field, _unwrap_action_data
from .message import Message, MessageContent, MessageRole


@dataclass(slots=True)
class ActionRequestContent(MessageContent):
    """Content for LLM-emitted function call requests."""

    _ALSO_READ: ClassVar[frozenset[str]] = frozenset({"action_request"})

    function: str = ""
    arguments: dict[str, Any] = field(default_factory=dict)
    action_response_id: str | None = None

    @property
    def rendered(self) -> str:
        """Render action request as YAML."""
        from lionagi.libs.schema.minimal_yaml import minimal_yaml

        doc = {"Function": self.function}
        if self.arguments:
            doc["Arguments"] = self.arguments
        return minimal_yaml(doc).strip()

    @property
    def role(self) -> MessageRole:
        return MessageRole.ACTION

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ActionRequestContent":
        """Construct ActionRequestContent from a dict; handles legacy nested action_request key."""
        cls._check_names(data)
        function, arguments = _unwrap_action_data(data, "action_request")

        try:
            arguments = copy(arguments)
        except RecursionError:
            # Arguments nested past the interpreter's recursion limit cannot be
            # deep-copied; keep them by reference rather than refuse the call.
            arguments = copy(arguments, deep=False)

        return cls(
            function=function,
            arguments=arguments,
            action_response_id=_coerce_id_field(data, "action_response_id"),
        )


class ActionRequest(Message):
    """Message requesting an action or function execution."""

    _role: ClassVar[MessageRole] = MessageRole.ACTION
    _content_type: ClassVar[type] = ActionRequestContent
    content: ActionRequestContent

    @property
    def function(self) -> str:
        return self.content.function

    @property
    def arguments(self) -> dict[str, Any]:
        return self.content.arguments

    def is_responded(self) -> bool:
        """True if a corresponding ActionResponse has been linked."""
        return self.content.action_response_id is not None
