"""The OpenAI Responses backend (lionagi ADR-0157 D9): the view in as input items, text out.

The call itself, its retries, its deadline, its bill and the redaction of the key, is the
chat-completions backend's. What is here is the request in the Responses protocol and the reader that
turns its answer into the shape that backend reads.

Every request carries the whole view and asks for no stored copy (`store` is false): the runtime keeps
the conversation, and no later request names an earlier response.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import ClassVar

from lionagi.runtime.actor import Message
from lionagi.runtime.record import Image

from ._transport import _extra, _Stream
from .credentials import CredentialProvider, Environment
from .openrouter import ChatCompletions, _post, _refuse_set, _roled

__all__ = ("URL", "OpenAIResponses")

URL = "https://api.openai.com/v1/responses"

# what the envelope keeps of the response beside its answer and its counts; the rest repeats the request
_KEPT = ("id", "model", "status", "incomplete_details", "service_tier", "created_at")
# the failures the response names in words that a second attempt can pass, as the HTTP status each is
_AS_STATUS = {"server_error": 500, "rate_limit_exceeded": 429}


@dataclass(kw_only=True)
class OpenAIResponses(ChatCompletions):
    """One model behind OpenAI's Responses endpoint. `reasoning` is the protocol's own table, such as
    `{"effort": "low"}`. The protocol has no stop sequences, so `stop` is refused."""

    _streamed: ClassVar[dict] = {"stream": True}
    _path: ClassVar[str] = "/responses"

    credentials: CredentialProvider | None = Environment("OPENAI_API_KEY")
    url: str = URL
    routing: bool = False

    def _check_protocol(self) -> None:
        _refuse_set(self, ("provider", "stop", "routing", "limit_field"))

    def _check_extra(self, extra: object) -> None:
        written = (
            "model",
            "input",
            "max_output_tokens",
            "store",
            "temperature",
            "reasoning",
        )
        _extra(extra, written)

    def body(self, messages: list[Message]) -> dict:
        # OpenAI takes a message without its type, and other servers of the protocol do not
        view = [{"type": "message", **m} for m in _roled(messages, _part)]
        body: dict = {"model": self.model, "input": view, "store": False}
        if self.max_tokens is not None:
            body["max_output_tokens"] = self.max_tokens
        if self.temperature is not None:
            body["temperature"] = self.temperature
        if self.reasoning is not None:
            body["reasoning"] = self.reasoning
        if self._offered:
            # left out, `strict` has the provider rewrite a schema so that every parameter is required
            body["tools"] = [
                {"type": "function", **tool, "strict": False} for tool in self._offered
            ]
        return body | (self.extra or {})

    async def _send(
        self,
        payload: bytes,
        key: str | None,
        messages: list[Message],
        heard: Callable[[dict], None],
        say: Callable[[str], None] | None = None,
    ) -> dict:
        stream = None if say is None else _Events(say)
        return await _post(
            payload,
            key,
            self.timeout,
            self.url,
            False,
            heard=heard,
            read=_completion,
            stream=stream,
            given=self._given(),
        )

    def _broken(self, finish: str | None, message: dict) -> bool:
        # as `_completion` names them: any other is a status that is not `completed`, or its reason
        return finish not in ("stop", "tool_calls", "length", None)


class _Events(_Stream):
    """The events of a response. The last one holds the whole of it."""

    def __init__(self, say: Callable[[str], None]) -> None:
        super().__init__(say)
        self._whole: dict = {}
        self._item: object = None  # the output item whose text is coming

    def add(self, event: dict) -> str:
        kind = event["type"]
        if kind in ("response.completed", "response.incomplete", "response.failed"):
            self._whole, self.ended = event["response"], True
        elif kind == "error":
            error = event.get("error") or {k: event.get(k) for k in ("code", "message")}
            self._whole, self.ended = {"error": error}, True
        elif kind == "response.output_text.delta" and event["delta"]:
            before, self._item = self._item, (event.get("output_index"),)
            # each message is a line of its own, as `_completion` reads them
            return ("\n" if before not in (None, self._item) else "") + event["delta"]
        return ""

    def whole(self) -> dict:
        return self._whole


def _part(part: str | Image) -> dict:
    """One part of an input that holds images, as the protocol writes it."""
    if isinstance(part, str):
        return {"type": "input_text", "text": part}
    return {"type": "input_image", "image_url": part.url, "detail": part.detail}


def _completion(data: object) -> dict | None:
    """A response as a chat completion, or None where its output is in no shape read here. The text is
    every message's, in order, each on its own line; reasoning and any other item is passed over."""
    if not isinstance(data, dict):
        return None
    out: dict = {k: data[k] for k in _KEPT if data.get(k) is not None}
    usage = data.get("usage")
    if isinstance(usage, dict):
        out["usage"] = {
            "prompt_tokens": usage.get("input_tokens"),
            "prompt_tokens_details": usage.get("input_tokens_details"),
            "completion_tokens": usage.get("output_tokens"),
            "completion_tokens_details": usage.get("output_tokens_details"),
            "total_tokens": usage.get("total_tokens"),
        }
        if "cost" in usage:  # OpenAI gives none, and other servers do
            out["usage"]["cost"] = usage["cost"]
    error = data.get("error")
    if error:
        code = error.get("code") if isinstance(error, dict) else None
        if isinstance(code, str) and code in _AS_STATUS:
            error = {"code": _AS_STATUS[code], "message": f"{code}: {error.get('message')}"}
        out["error"] = error
        return out
    items = data.get("output")
    if items is None:
        items = []
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        return None
    said: list[str] = []
    declined: list[str] = []
    calls: list[dict] = []
    for item in items:
        kind = item.get("type")
        if kind == "function_call":
            function = {"name": item.get("name"), "arguments": item.get("arguments")}
            calls.append({"id": item.get("call_id"), "type": "function", "function": function})
        elif kind == "message":
            parts = item.get("content") or []
            if not isinstance(parts, list) or not all(isinstance(p, dict) for p in parts):
                return None
            texts = [p.get("text") for p in parts if p.get("type") == "output_text"]
            if not all(isinstance(t, str) for t in texts):
                return None
            said.append("".join(texts))
            declined += [str(p.get("refusal")) for p in parts if p.get("type") == "refusal"]
    message: dict = {"content": "\n".join(t for t in said if t) or None}
    if declined:
        message["refusal"] = "\n".join(declined)
    if calls:
        message["tool_calls"] = calls
    status = data.get("status")
    details = data.get("incomplete_details")
    reason = details.get("reason") if isinstance(details, dict) else None
    native = reason or status
    if reason == "max_output_tokens":
        finish = "length"
    elif status == "completed":
        finish = "tool_calls" if calls else "stop"
    else:
        finish = native
    out["choices"] = [{"message": message, "finish_reason": finish, "native_finish_reason": native}]
    return out
