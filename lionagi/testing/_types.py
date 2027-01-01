# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Internal types for ``lionagi.testing``: response entry variants, ``WhenMatcher``, and ``RecordedCall``."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, Union

from pydantic import BaseModel, Field

ResponseType = Literal["text", "tool_call", "structured", "stream", "error"]

ErrorKind = Literal["rate_limit", "timeout", "server_error", "bad_request", "value_error"]


class WhenMatcher(BaseModel):
    """When an entry is given: once every condition that is set holds. With none set it has its place in the
    order, like an entry without a ``when``."""

    model_config = {"extra": "forbid"}

    prompt_contains: str | None = None
    prompt_regex: str | None = None
    has_tool: str | None = None  # request includes a tool with this name
    after_calls: int | None = None  # only match after N prior calls
    call_index: int | None = None  # only match on the Nth call (0-indexed)

    def is_empty(self) -> bool:
        return all(getattr(self, f) is None for f in type(self).model_fields)


class _BaseResponse(BaseModel):
    """Base for response entries. The ``type`` discriminator lives on subclasses."""

    model_config = {"extra": "forbid"}

    when: WhenMatcher | None = None


class TextResponse(_BaseResponse):
    type: Literal["text"] = "text"
    content: str


class ToolCallResponse(_BaseResponse):
    """Model requests a tool call. ``arguments`` is serialized to JSON in the payload."""

    type: Literal["tool_call"] = "tool_call"
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    id: str | None = None  # tool_call id (auto-generated if not provided)


class StructuredResponse(_BaseResponse):
    """Structured/JSON response — ``data`` serialized as message content for ``branch.parse()`` validation."""

    type: Literal["structured"] = "structured"
    data: dict[str, Any]


class StreamChunkSpec(BaseModel):
    """One chunk inside a StreamResponse."""

    model_config = {"extra": "forbid"}

    type: Literal["system", "thinking", "text", "tool_use", "tool_result", "result", "error"]
    content: str | None = None
    tool_name: str | None = None
    tool_id: str | None = None
    tool_input: dict[str, Any] | None = None
    tool_output: Any = None
    is_error: bool = False
    is_delta: bool = False
    metadata: dict[str, Any] = Field(default_factory=dict)


class StreamResponse(_BaseResponse):
    """A reply in parts. The model answers with the text of its ``text`` chunks, joined, and ``Branch.run``
    with ``parts=True`` gives each of them as it comes."""

    type: Literal["stream"] = "stream"
    chunks: list[StreamChunkSpec]


class ErrorResponse(_BaseResponse):
    """Inject an exception at this call site."""

    type: Literal["error"] = "error"
    kind: ErrorKind = "value_error"
    message: str = "scripted error"
    delay_ms: int = 0


ResponseEntry = Union[
    TextResponse,
    ToolCallResponse,
    StructuredResponse,
    StreamResponse,
    ErrorResponse,
]


@dataclass(slots=True)
class RecordedCall:
    """One call a script answered; read them with ``TestBranch.calls(branch)``."""

    index: int
    payload: dict[str, Any]
    headers: dict[str, Any]
    response_type: str
    response: Any
    was_streamed: bool = False
    matched_by: str = "positional"
    when_index: int | None = None  # if matched via when:, the response entry's index

    @property
    def last_user_message(self) -> str | None:
        return _last_user_message(self.payload)

    @property
    def system_message(self) -> str | None:
        msgs = self.payload.get("messages") or []
        for msg in msgs:
            if isinstance(msg, dict) and msg.get("role") in {"system", "developer"}:
                content = msg.get("content")
                if isinstance(content, str):
                    return content
        return None

    @property
    def tool_names(self) -> list[str]:
        return _tool_names(self.payload)


def _last_user_message(payload: dict[str, Any]) -> str | None:
    for msg in reversed(payload.get("messages") or []):
        if isinstance(msg, dict) and msg.get("role") == "user":
            content = msg.get("content")
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                return "".join(p.get("text", "") for p in content if isinstance(p, dict)) or None
    return None


def _tool_names(payload: dict[str, Any]) -> list[str]:
    tools = [t for t in payload.get("tools") or [] if isinstance(t, dict)]
    names = [(t.get("function") or {}).get("name") or t.get("name") for t in tools]
    return [name for name in names if name]


__all__ = (
    "ErrorKind",
    "ErrorResponse",
    "RecordedCall",
    "ResponseEntry",
    "ResponseType",
    "StreamChunkSpec",
    "StreamResponse",
    "StructuredResponse",
    "TextResponse",
    "ToolCallResponse",
    "WhenMatcher",
)
