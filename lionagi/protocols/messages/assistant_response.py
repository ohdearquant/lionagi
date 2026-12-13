# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from dataclasses import dataclass
from typing import Any, ClassVar

from pydantic import BaseModel

from .base import SenderRecipient
from .message import Message, MessageContent, MessageRole


def parse_assistant_response(
    response: BaseModel | list[BaseModel] | dict | str | Any,
) -> tuple[str, dict | list[dict]]:
    """Extract text and raw response from Anthropic/OpenAI/Claude Code formats; returns (text, raw)."""
    return _parse_assistant_response(response)[:2]


def _is_tool_call(part: Any) -> bool:
    """Check the envelope or block being normalized, never a tool's arguments."""
    if not isinstance(part, dict):
        return False
    kind = part.get("type")
    return (
        bool(part.get("tool_calls"))
        or part.get("function_call") is not None
        or part.get("finish_reason") in ("tool_calls", "function_call")
        or part.get("stop_reason") == "tool_use"
        or kind in ("tool_use", "server_tool_use", "mcp_tool_use")
        or (isinstance(kind, str) and kind.endswith("_call"))
    )


def _parse_assistant_response(response: Any) -> tuple[str, Any, bool, bool]:
    """Collect text, raw output and evidence before missing fields become empty strings."""
    responses = [response] if not isinstance(response, list) else response
    text_contents = []
    model_responses = []
    text_present = False
    tool_call = False

    def add_text(value: str, *, present: bool = True) -> None:
        nonlocal text_present
        text_present |= present
        text_contents.append(value)

    for item in responses:
        if isinstance(item, BaseModel):
            item = item.model_dump(exclude_none=True, exclude_unset=True)

        model_responses.append(item)

        if isinstance(item, dict):
            tool_call |= _is_tool_call(item)
            # Anthropic standard
            if "content" in item:
                content = item["content"]
                content = [content] if not isinstance(content, list) else content
                for c in content:
                    tool_call |= _is_tool_call(c)
                    if isinstance(c, dict) and c.get("type") == "text":
                        add_text(c["text"])
                    elif isinstance(c, str):
                        add_text(c)

            # OpenAI chat completions standard
            elif "choices" in item:
                choices = item["choices"]
                choices = [choices] if not isinstance(choices, list) else choices
                for choice in choices:
                    tool_call |= _is_tool_call(choice)
                    if "message" in choice:
                        message = choice["message"]
                    elif "delta" in choice:
                        message = choice["delta"]
                    else:
                        continue
                    tool_call |= _is_tool_call(message)
                    value = message.get("content")
                    add_text(value or "", present=isinstance(value, str))

            # OpenAI responses API standard
            elif "output" in item:
                output = item["output"]
                output = [output] if not isinstance(output, list) else output
                for out in output:
                    tool_call |= _is_tool_call(out)
                    if isinstance(out, dict) and out.get("type") == "message":
                        content = out.get("content", [])
                        if isinstance(content, list):
                            for c in content:
                                tool_call |= _is_tool_call(c)
                                if isinstance(c, dict) and c.get("type") == "output_text":
                                    add_text(c.get("text", ""), present="text" in c)
                                elif isinstance(c, str):
                                    add_text(c)

            # Claude Code standard
            elif "result" in item:
                add_text(item["result"])

        elif isinstance(item, str):
            add_text(item)

    text = "".join(text_contents)
    model_response = model_responses[0] if len(model_responses) == 1 else model_responses

    return text, model_response, text_present, tool_call


@dataclass(slots=True)
class AssistantResponseContent(MessageContent):
    """Content for assistant responses; holds extracted text in assistant_response."""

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

    @classmethod
    def from_response(
        cls,
        response: BaseModel | list[BaseModel] | dict | str | Any,
        sender: SenderRecipient | None = None,
        recipient: SenderRecipient | None = None,
    ) -> "AssistantResponse":
        """Create an AssistantResponse from raw model output in any supported provider format."""
        text, model_response, text_present, tool_call = _parse_assistant_response(response)
        metadata = {"model_response": model_response}
        if not text or text.isspace():
            metadata["reply_evidence"] = {"text_present": text_present, "tool_call": tool_call}

        return cls(
            content=AssistantResponseContent(assistant_response=text),
            sender=sender,
            recipient=recipient or MessageRole.USER,
            metadata=metadata,
        )
