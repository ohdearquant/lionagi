# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, ClassVar

from .base import SenderRecipient, _coerce_id_field, _unwrap_action_data
from .message import Message, MessageContent, MessageRole

if TYPE_CHECKING:
    from .action_request import ActionRequest


@dataclass(slots=True)
class ActionResponseContent(MessageContent):
    """Content for function call results, linked back to the originating ActionRequest."""

    _ALSO_READ: ClassVar[frozenset[str]] = frozenset({"action_response"})

    function: str = ""
    arguments: dict[str, Any] = field(default_factory=dict)
    output: Any = None
    action_request_id: str | None = None
    error: str | None = None

    @property
    def role(self) -> MessageRole:
        return MessageRole.ACTION

    @property
    def request_id(self) -> str | None:
        """Alias for action_request_id."""
        return self.action_request_id

    @property
    def result(self) -> Any:
        """Alias for output."""
        return self.output

    @property
    def success(self) -> bool:
        """True when no error was recorded."""
        return self.error is None

    @property
    def rendered(self) -> str:
        """Render action response as YAML."""
        from lionagi.libs.schema.minimal_yaml import minimal_yaml

        doc = {"Function": self.function}
        if self.arguments:
            doc["Arguments"] = self.arguments
        if self.output is not None or self.success:
            doc["Output"] = self.output
        if not self.success:
            doc["Error"] = self.error
        return minimal_yaml(doc).strip()

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ActionResponseContent:
        """Construct ActionResponseContent from a dict; handles legacy nested action_response key."""
        cls._check_names(data)
        function, arguments = _unwrap_action_data(data, "action_response")

        # output and error are only in the response variant; pull from the same
        # source (inner or outer) that function/arguments came from.
        if "action_response" in data:
            inner = data["action_response"]
            output = inner.get("output")
            error = inner.get("error")
        else:
            output = data.get("output")
            error = data.get("error")

        return cls(
            function=function,
            arguments=arguments,
            output=output,
            action_request_id=_coerce_id_field(data, "action_request_id"),
            error=error,
        )


class ActionResponse(Message):
    """Message carrying the result of an executed action/function."""

    _role: ClassVar[MessageRole] = MessageRole.ACTION
    _content_type: ClassVar[type] = ActionResponseContent
    content: ActionResponseContent

    @classmethod
    def answering(
        cls,
        request: ActionRequest,
        output: Any = None,
        *,
        sender: SenderRecipient = None,
        recipient: SenderRecipient = None,
    ) -> ActionResponse:
        """The response to `request` that holds `output`. The two name each other: the response holds the
        request's id, and the request is given the response's."""
        response = cls(
            content={
                "function": request.content.function,
                "arguments": request.content.arguments,
                "output": output,
                "action_request_id": str(request.id),
            },
            sender=sender,
            recipient=recipient,
        )
        request.content.action_response_id = str(response.id)
        return response

    @property
    def function(self) -> str:
        return self.content.function

    @property
    def arguments(self) -> dict[str, Any]:
        return self.content.arguments

    @property
    def output(self) -> Any:
        return self.content.output
