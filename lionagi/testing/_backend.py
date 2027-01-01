# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""The model behind ``TestBranch`` and ``scripted_imodel``: the chat-completions backend with a script in
place of its server, so a reply is read, billed and refused by the code that does it for a provider."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

from lionagi.backends.credentials import CredentialProvider
from lionagi.backends.markup import native_calls_text
from lionagi.backends.openrouter import ChatCompletions, ChatCompletionsError
from lionagi.runtime.actor import Message
from lionagi.runtime.parts import AnswerPart

from ._env import DEFAULT_SCRIPTED_MODEL, ENV_SCRIPT_PATH, resolve_script_path
from ._script import ScriptExhaustedError, ScriptModel
from ._types import (
    ErrorResponse,
    RecordedCall,
    ResponseEntry,
    StreamResponse,
    StructuredResponse,
    ToolCallResponse,
)

__all__ = ("ScriptPlayer", "Scripted")

# a name that never resolves (RFC 2606): a scripted call is answered here and nothing is sent
_NOWHERE = "https://scripted.invalid/v1/chat/completions"
# how each kind of scripted error reads when a server or the connection to it gives it
_ERRORS = {
    "rate_limit": "HTTP 429: ",
    "server_error": "HTTP 500: ",
    "bad_request": "HTTP 400: ",
    "timeout": "request failed: TimeoutError: ",
    "value_error": "",
}
# the answer chosen for the call under way: chosen on the event loop, so calls made at once take the
# script's answers in the order they were made
_CHOSEN: ContextVar[list[tuple[ResponseEntry, RecordedCall]]] = ContextVar("_CHOSEN")


class ScriptPlayer:
    """A script as it is played: what it answers next, and the calls it has answered."""

    def __init__(self, script: Any = None) -> None:
        if script is None:
            script = resolve_script_path()
        self._missing = script is None
        self._script = ScriptModel() if script is None else ScriptModel.coerce(script)
        self._lock = threading.Lock()
        self.calls: list[RecordedCall] = []

    @property
    def script(self) -> ScriptModel:
        return self._script

    def attach_script(self, source: Any) -> None:
        """Play another script from its start. The calls answered so far stay."""
        script = ScriptModel.coerce(source)
        script.reset()
        self._script, self._missing = script, False

    def clear_calls(self) -> None:
        self.calls.clear()

    def take(self, payload: dict[str, Any]) -> tuple[ResponseEntry, RecordedCall]:
        """The script's answer to a request, and the record of the call."""
        with self._lock:
            if self._missing:
                raise ScriptExhaustedError(
                    f"a scripted model was given no script, and {ENV_SCRIPT_PATH} names none"
                )
            entry, matched_by = self._script.next(payload, len(self.calls))
            call = RecordedCall(
                index=len(self.calls),
                payload=payload,
                headers={},
                response_type=entry.type,
                response=None,
                matched_by=matched_by,
            )
            self.calls.append(call)
        return entry, call


@dataclass(kw_only=True)
class Scripted(ChatCompletions):
    """A chat-completions model whose server is a script. It asks for no key and tries nothing again
    unless `retries` says so, when the next try takes the script's next answer."""

    model: str = DEFAULT_SCRIPTED_MODEL
    max_tokens: int | None = None
    retries: int = 0
    credentials: CredentialProvider | None = None
    url: str = _NOWHERE
    routing: bool = False
    _player: ScriptPlayer = field(default_factory=ScriptPlayer, repr=False)

    async def _call(
        self,
        messages: list[Message],
        limit: asyncio.Timeout,
        on_part: Callable[[AnswerPart], None] | None = None,
    ) -> str:
        try:
            chosen = [self._player.take(self.body(messages))]
        except ScriptExhaustedError as e:
            self._bill_failure([], str(e), 0, time.monotonic())
            raise
        token = _CHOSEN.set(chosen)
        try:
            return await super()._call(messages, limit, on_part)
        finally:
            _CHOSEN.reset(token)

    async def _send(
        self,
        payload: bytes,
        key: str | None,
        messages: list[Message],
        heard: Callable[[dict], None],
        say: Callable[[str], None] | None = None,
    ) -> dict:
        chosen = _CHOSEN.get()
        try:
            entry, call = chosen.pop() if chosen else self._player.take(json.loads(payload))
        except ScriptExhaustedError as e:  # at another try
            raise ChatCompletionsError(str(e)) from None
        if isinstance(entry, ErrorResponse):
            await asyncio.sleep(min(entry.delay_ms / 1000, self.timeout))
            said = _ERRORS[entry.kind]
            status = int(said[5:8]) if said.startswith("HTTP ") else None
            raise ChatCompletionsError(said + entry.message, status=status)
        if say is not None:
            call.was_streamed = True
            for text in _texts(entry):
                say(text)
                await asyncio.sleep(0)  # a reader takes it before the next one comes
        call.response = {
            "id": f"chatcmpl-scripted-{uuid4().hex[:12]}",
            "object": "chat.completion",
            "created": 0,
            "model": self.model,
            "choices": [{"index": 0, **self._choice(entry)}],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "cost": 0.0},
        }
        return call.response

    def _choice(self, entry: ResponseEntry) -> dict[str, Any]:
        content: str | None
        if isinstance(entry, ToolCallResponse):
            offered = {command: name for name, command in self._names.items()}
            function = {
                "name": offered.get(entry.name, entry.name),
                "arguments": json.dumps(entry.arguments),
            }
            calls = [
                {
                    "id": entry.id or f"call_{uuid4().hex[:10]}",
                    "type": "function",
                    "function": function,
                }
            ]
            if self.tools:
                message = {"role": "assistant", "content": None, "tool_calls": calls}
                return {"message": message, "finish_reason": "tool_calls"}
            # no tool was offered as the provider's own, so the call is written as the turn would write it
            content = native_calls_text("", calls, {entry.name: entry.name})
        elif isinstance(entry, StructuredResponse):
            content = json.dumps(entry.data)
        elif isinstance(entry, StreamResponse):
            content = "".join(_texts(entry))
        else:
            content = entry.content
        return {"message": {"role": "assistant", "content": content}, "finish_reason": "stop"}


def _texts(entry: ResponseEntry) -> list[str]:
    """The pieces a reply is scripted to come in. Any but a `StreamResponse` comes whole."""
    if not isinstance(entry, StreamResponse):
        return []
    return [c.content or "" for c in entry.chunks if c.type == "text"]
