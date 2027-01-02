"""The Google Gemini backend (lionagi ADR-0157 D9): the view in as contents, text out.

The call itself, its retries, its deadline, its bill and the redaction of the key, is the
chat-completions backend's. What is here is the request to `generateContent` and the reader that turns
its answer into the shape that backend reads.

The key rides the `x-goog-api-key` header, never the address.
"""

from __future__ import annotations

import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass
from typing import ClassVar

from lionagi.runtime.actor import Message
from lionagi.runtime.record import Image

from ._call import _n, _table
from ._transport import _extra, _Stream
from .anthropic import _EMPTY
from .credentials import CredentialProvider, Environment
from .openrouter import ChatCompletions, _post, _refuse_set

__all__ = ("URL", "Gemini")

URL = "https://generativelanguage.googleapis.com/v1beta/models"

# how each reason Google gives for ending an answer reads as a chat completion's; any other is kept as
# written, in lower case
_FINISH = {
    "STOP": "stop",
    "MAX_TOKENS": "length",
    "CONTINUATION": "length",
    "SAFETY": "content_filter",
    "RECITATION": "content_filter",
    "BLOCKLIST": "content_filter",
    "PROHIBITED_CONTENT": "content_filter",
    "SPII": "content_filter",
}
# the media type an address tells by its ending
_ENDINGS = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "gif": "image/gif",
    "webp": "image/webp",
}


@dataclass(kw_only=True)
class Gemini(ChatCompletions):
    """One model behind Google's `generateContent` endpoint. `reasoning` is the protocol's own
    `thinkingConfig` table, such as `{"thinkingLevel": "low"}`, and an `extra` with a `generationConfig`
    adds to the one this backend writes, such as `{"generationConfig": {"topP": 0.9}}`. `url` is where the
    models are, whose names follow it."""

    _streamed: ClassVar[dict] = {}  # the address asks for a stream, and no field does
    _path: ClassVar[str] = "/models"
    _key_header: ClassVar[str] = "x-goog-api-key"

    credentials: CredentialProvider | None = Environment("GEMINI_API_KEY")
    url: str = URL
    routing: bool = False

    def _check_protocol(self) -> None:
        _refuse_set(self, ("provider", "routing", "limit_field"))
        if "?" in self.url or "#" in self.url:
            raise ValueError("the model's name follows url, so url has no query and no fragment")

    def _check_extra(self, extra: object) -> None:
        _extra(extra, ("contents", "systemInstruction"))
        if "generationConfig" in extra:  # type: ignore[operator]  # `_extra` let only a dict through
            _extra(
                extra["generationConfig"],  # type: ignore[index]
                ("maxOutputTokens", "temperature", "stopSequences", "thinkingConfig"),
                "extra's generationConfig",
            )

    def body(self, messages: list[Message]) -> dict:
        """The request for the view: the head as `systemInstruction`, the rest as contents, one for each
        run of messages by the same side. A part must hold text, so an empty message is sent as
        `[empty]`, and a head alone goes as the user's, since a request must hold contents."""
        headed = len(messages) > 1 and messages[0].role == "system"
        contents: list[dict] = []
        for m in messages[1:] if headed else messages:
            role = "model" if m.role == "assistant" else "user"
            parts = [_part(p) for p in m.parts or (m.content if m.content.strip() else _EMPTY,)]
            if contents and contents[-1]["role"] == role:
                contents[-1]["parts"] += parts
            else:
                contents.append({"role": role, "parts": parts})
        config: dict = {} if self.max_tokens is None else {"maxOutputTokens": self.max_tokens}
        if self.temperature is not None:
            config["temperature"] = self.temperature
        if self.stop:
            config["stopSequences"] = self.stop
        if self.reasoning is not None:
            config["thinkingConfig"] = self.reasoning
        extra = dict(self.extra or {})
        config |= extra.pop("generationConfig", {})
        body: dict = {"contents": contents, "generationConfig": config}
        if headed and messages[0].content.strip():
            body["systemInstruction"] = {"parts": [{"text": messages[0].content}]}
        if self._offered:
            # the protocol requires a description, so a spec without one is described by its command
            declared = [
                {
                    "name": tool["name"],
                    "description": tool.get("description", self._names[tool["name"]]),
                    "parametersJsonSchema": tool["parameters"],
                }
                for tool in self._offered
            ]
            body["tools"] = [{"functionDeclarations": declared}]
        return body | extra

    async def _send(
        self,
        payload: bytes,
        key: str | None,
        messages: list[Message],
        heard: Callable[[dict], None],
        say: Callable[[str], None] | None = None,
    ) -> dict:
        asked = "generateContent" if say is None else "streamGenerateContent?alt=sse"
        return await _post(
            payload,
            key,
            self.timeout,
            f"{self.url}/{urllib.parse.quote(self.model, safe='')}:{asked}",
            False,
            heard=heard,
            header=self._key_header,
            read=_completion,
            stream=None if say is None else _Pieces(say),
            given=self._given(),
        )

    def _broken(self, finish: str | None, message: dict) -> bool:
        # only STOP and MAX_TOKENS end an answer in order. A call that Google did not expect is the turn as well,
        # when the answer holds it
        if finish == "unexpected_tool_call" and message.get("tool_calls"):
            return False
        return finish not in ("stop", "length")


class _Pieces(_Stream):
    """The pieces of an answer, each in the shape of a whole one. A count in a later one includes those before."""

    def __init__(self, say: Callable[[str], None]) -> None:
        super().__init__(say)
        self._body: dict = {}
        self._candidate: dict = {}
        self._parts: list[dict] = []

    def add(self, event: dict) -> str:
        self._body |= {k: v for k, v in event.items() if k != "candidates" and v is not None}
        said = ""
        for candidate in (event.get("candidates") or [])[:1]:
            self._candidate |= {k: v for k, v in candidate.items() if v is not None}
            parts = (candidate.get("content") or {}).get("parts") or []
            self._parts += parts
            said = "".join(p.get("text") or "" for p in parts if not p.get("thought"))
        blocked = (self._body.get("promptFeedback") or {}).get("blockReason")
        over = self._candidate.get("finishReason") or self._body.get("error") or blocked
        self.ended = self.ended or bool(over)
        return said

    def whole(self) -> dict:
        if self._body.get("error"):  # the counts so far are not what the answer will be billed for
            return {k: v for k, v in self._body.items() if k != "usageMetadata"}
        if not self._candidate:
            return self._body
        content = {"role": "model", "parts": self._parts}
        return {**self._body, "candidates": [{**self._candidate, "content": content}]}


def _part(part: str | Image) -> dict:
    """One part of a content. The request has no detail for one image, so an `Image`'s is not sent. Google
    fetches a picture given by its address, and is told its media type where the address ends in one; the
    protocol does not require it."""
    if isinstance(part, str):
        return {"text": part}
    if part.data is None:
        ending = part.url.partition("#")[0].partition("?")[0].rpartition(".")[2].lower()
        told = {"mimeType": _ENDINGS[ending]} if ending in _ENDINGS else {}
        return {"fileData": {"fileUri": part.url, **told}}
    media, data = part.data
    return {"inlineData": {"mimeType": media, "data": data}}


def _completion(data: object) -> dict | None:
    """An answer as a chat completion, or None where it is in no shape read here. The text is the first
    candidate's, its thoughts passed over. A prompt Google blocked has no candidate and is an error by
    the reason it gave, which the same prompt would meet again."""
    if not isinstance(data, dict):
        return None
    kept = {"id": "responseId", "model": "modelVersion", "prompt_feedback": "promptFeedback"}
    out: dict = {k: data[g] for k, g in kept.items() if data.get(g) is not None}
    usage = data.get("usageMetadata")
    if usage is not None:
        out["usage"] = _counts(usage)
    if data.get("error"):
        out["error"] = data["error"]
        return out
    candidates = data.get("candidates") or []
    if not isinstance(candidates, list):
        return None
    if not candidates:
        feedback = data.get("promptFeedback")
        blocked = feedback.get("blockReason") if isinstance(feedback, dict) else None
        if blocked:
            out["error"] = {"code": blocked, "message": "the prompt was blocked"}
        return out
    candidate = candidates[0]
    if not isinstance(candidate, dict):
        return None
    content = candidate.get("content") or {}
    parts = (content.get("parts") or []) if isinstance(content, dict) else None
    if not isinstance(parts, list) or not all(isinstance(p, dict) for p in parts):
        return None
    said = [p["text"] for p in parts if p.get("text") is not None and not p.get("thought")]
    asked = [p["functionCall"] for p in parts if p.get("functionCall") is not None]
    if not all(isinstance(t, str) for t in said) or not all(isinstance(c, dict) for c in asked):
        return None
    message: dict = {"content": "".join(said) or None}
    if asked:
        message["tool_calls"] = [
            {
                "id": c.get("id"),
                "type": "function",
                "function": {"name": c.get("name"), "arguments": c.get("args")},
            }
            for c in asked
        ]
    if candidate.get("finishMessage"):
        message["finish_message"] = candidate["finishMessage"]
    native = candidate.get("finishReason")
    finish = _FINISH.get(native, native.lower()) if isinstance(native, str) else None
    out["choices"] = [{"message": message, "finish_reason": finish, "native_finish_reason": native}]
    return out


def _counts(usage: object) -> dict:
    """Google's counts as a chat completion's, with None for one that is not a count. Google reports the
    answer and its thoughts apart, and both are output. Its total is "prompt + tool-use prompt +
    thoughts + response candidates", so the tool-use prompt is counted beside the prompt, not in it.
    A count of zero is left out, so an answer with no tokens beside its thoughts is what the total
    holds past the two prompts. One that is there and is no count is not a zero."""
    usage = _table(usage)
    prompt, answer, total = (
        _n(usage, f"{name}TokenCount") for name in ("prompt", "candidates", "total")
    )
    tools, thoughts = (
        0 if usage.get(name) is None else _n(usage, name)
        for name in ("toolUsePromptTokenCount", "thoughtsTokenCount")
    )
    written = None
    if answer is not None and thoughts is not None:
        written = answer + thoughts
    elif None not in (prompt, tools, total) and total >= prompt + tools:
        written = total - prompt - tools
    return {
        "prompt_tokens": prompt,
        "prompt_tokens_details": {"cached_tokens": usage.get("cachedContentTokenCount")},
        "completion_tokens": written,
        "completion_tokens_details": {"reasoning_tokens": usage.get("thoughtsTokenCount")},
        "total_tokens": total,
    }
