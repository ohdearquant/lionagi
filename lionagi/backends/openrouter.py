"""The OpenAI-compatible chat-completion backend (lionagi ADR-0157 D9): the view in as
a real message array, text out. One backend per base URL: OpenRouter by default, and any server that
speaks the OpenAI chat-completions protocol (OpenAI, DeepSeek, Groq, NVIDIA NIM, Perplexity, Ollama,
a model served on the user's own machine) by its `url`. OpenRouter's own request fields, usage
accounting, provider routing, reasoning control and attribution headers, are sent only with
`routing` on, since other servers refuse an argument they do not know.

The endpoint is https, or plain http to a loopback address only, so a local model server runs
without TLS and nothing else does. A server on the user's own machine may need no key: with no
credential provider the request carries no Authorization header.

Unlike the CLI shapes, this one sends the view as separate messages with their roles, so the
provider's prefix cache can hit on everything that did not change since the last turn. Usage and
cost come back on the response (`usage.cost` when `usage: {include: true}` is asked for), so the
bench reads them off the envelope like the CLI's, and the reply hands the cost to the run.

The key comes from the backend's credential provider, asked once per call, by default
`OPENROUTER_API_KEY` in the environment (lionagi ADR-0157 D5). It is never logged.
"""

from __future__ import annotations

import hmac
import ipaddress
import json
import os
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass, fields
from typing import ClassVar

from lionagi.runtime.actor import Message
from lionagi.runtime.record import Image

from . import _transport
from ._call import BackendError, HTTPBackend, Said, _n, _table, _told_of
from ._transport import _extra, _retry_after, _Stream
from .credentials import CredentialProvider, Environment, Key

__all__ = (
    "URL",
    "ChatCompletions",
    "ChatCompletionsError",
    "OpenRouter",
    "OpenRouterError",
)

URL = "https://openrouter.ai/api/v1/chat/completions"
ENV = "OPENROUTER_API_KEY"  # the variable the default credential provider reads
_ROUTER_STEM = "sk-or-"  # how every OpenRouter key opens
# the endings that say the answer was broken off, as the providers' pages name them: the first of OpenAI's, the
# second of OpenRouter's, the last two of DeepSeek's. A server may have words of its own for a good one
_BROKEN = ("content_filter", "error", "insufficient_system_resource", "aborted")


def _router_key(credentials: object) -> bool:
    """Whether *credentials* read `ENV`, OpenRouter's own variable: that key rides OpenRouter's `URL`
    alone, whether the backend was built with it, copied with `dataclasses.replace` or had `url` set
    afterwards. On Windows a variable's name is read in any case, so it is compared that way there."""
    if not isinstance(credentials, Environment):
        return False
    if os.name == "nt":
        return credentials.variable.upper() == ENV
    return credentials.variable == ENV


def _router_value(value: str) -> bool:
    """Whether *value* is OpenRouter's key: of the form OpenRouter's keys take, wherever it was read
    from and however long it was kept, or the key `ENV` holds now. The guard follows the key, not the
    provider: one written by hand that hands over OpenRouter's key, wraps the default or kept the key
    after the variable changed is refused at another address as the default is. A key a provider kept
    that is not of that form and is no longer what `ENV` holds carries nothing that marks it as
    OpenRouter's, so it is not recognised and is sent to the other address."""
    if value.lower().startswith(_ROUTER_STEM):
        return True
    held = os.environ.get(ENV)
    return bool(held) and hmac.compare_digest(
        value.encode("utf-8", "surrogateescape"), held.encode("utf-8", "surrogateescape")
    )


class ChatCompletionsError(BackendError):
    """A call of a chat-completions backend that came to no answer."""


OpenRouterError = ChatCompletionsError


@dataclass(kw_only=True)
class ChatCompletions(HTTPBackend):
    _error: ClassVar[type[BackendError]] = ChatCompletionsError
    # a stream counts its tokens only when it is asked to
    _streamed: ClassVar[dict] = {"stream": True, "stream_options": {"include_usage": True}}

    provider: dict | None = None  # OpenRouter provider routing, e.g. {"order": ["DeepSeek"]}
    reasoning: dict | None = None  # OpenRouter reasoning control, e.g. {"enabled": False}
    # None sends no key, for a server on the user's own machine that takes none. Left out, it is
    # `OPENROUTER_API_KEY` in the environment, which rides OpenRouter's own `URL` alone: a backend at
    # any other address that would read it is refused, built or called, so that key never rides a url
    # it was not read for
    credentials: CredentialProvider | None = Environment(ENV)
    url: str = URL  # the chat-completions endpoint
    routing: bool = True  # OpenRouter's own request fields and headers; off for every other server
    # the body field the output limit rides: OpenAI's newer models take only max_completion_tokens
    limit_field: str = "max_tokens"

    def __post_init__(self) -> None:
        _endpoint(self.url)
        if _router_key(self.credentials) and self.url != URL:
            raise ValueError(
                "credentials are given for any url but OpenRouter's own: a provider, or None "
                f"for a server that takes no key; {ENV} is read for OpenRouter's address alone"
            )
        super().__post_init__()

    def _check_protocol(self) -> None:
        if self.limit_field not in ("max_tokens", "max_completion_tokens"):
            raise ValueError(
                f"limit_field is max_tokens or max_completion_tokens, not {self.limit_field!r}"
            )
        if not self.routing and (self.provider or self.reasoning is not None):
            # OpenRouter's fields would be refused by the server, or worse, silently ignored
            raise ValueError("provider and reasoning are OpenRouter's fields: set routing=True")

    def _check_extra(self, extra: object) -> None:
        written = {"model", "messages", "max_tokens", "max_completion_tokens", "temperature"}
        written |= {"stop"}
        _extra(extra, written | {"usage", "provider", "reasoning"} if self.routing else written)

    def body(self, messages: list[Message]) -> dict:
        body: dict = {"model": self.model, "messages": _roled(messages)}
        if self.max_tokens is not None:
            body[self.limit_field] = self.max_tokens
        if self.routing:
            body["usage"] = {"include": True}
        if self.temperature is not None:
            body["temperature"] = self.temperature
        if self.provider:
            body["provider"] = self.provider
        if self.reasoning is not None:
            body["reasoning"] = self.reasoning
        if self.stop:
            body["stop"] = self.stop
        if self._offered:
            body["tools"] = [{"type": "function", "function": tool} for tool in self._offered]
        return body | (self.extra or {})

    async def _asked(self) -> tuple[str | None, str | None]:
        if _router_key(self.credentials) and self.url != URL:
            raise OpenRouterError(
                f"the credentials read {ENV}, which is for OpenRouter's own address, and url "
                "is another: give the backend credentials for it"
            )
        if self.credentials is None:
            return None, None
        return await super()._asked()

    def _check_key(self, key: Key) -> None:
        if self.url != URL and _router_value(key.value):
            raise OpenRouterError(
                f"{key.source} is OpenRouter's key, which is for OpenRouter's own address, "
                "and url is another: give the backend credentials for it"
            )

    async def _send(
        self,
        payload: bytes,
        key: str | None,
        messages: list[Message],
        heard: Callable[[dict], None],
        say: Callable[[str], None] | None = None,
    ) -> dict:
        """One request: its answer as a chat completion. A backend for another protocol sends its own
        request here and has the answer read into this shape."""
        stream = None if say is None else _Chunks(say)
        return await _post(payload, key, self.timeout, self.url, self.routing, stream=stream)

    def _spend(self, data: dict) -> dict:
        return _figures(data.get("usage"))

    def _said(self, data: dict) -> Said:
        choice = (data.get("choices") or [{}])[0]
        message = choice.get("message") or {}
        finish, error = choice.get("finish_reason"), choice.get("error")
        fault = None
        if declined := message.get("refusal"):
            fault = f"the model declined: {declined}"
        elif error or self._broken(finish, message):
            why = _told_of(error) if error else message.get("finish_message")
            fault = f"finish_reason={finish}" + (f", {why}" if why else "")
        return Said(
            text=_text(message.get("content")),
            calls=message.get("tool_calls") or [],
            finish=finish,
            native_finish=choice.get("native_finish_reason"),
            prompt=_n(data.get("usage"), "prompt_tokens"),
            kept={k: v for k, v in data.items() if k != "choices"},
            message=message,
            finished=finish == "stop",
            fault=fault,
            again=not declined,
            declined=bool(declined),
        )

    def _broken(self, finish: str | None, message: dict) -> bool:
        """Whether the answer ended before it was whole, and not at the output limit."""
        return finish in _BROKEN

    def _bill(self, spent: list[dict], last: dict) -> dict:
        return {
            "usage": _usage(spent, last),
            "usage_complete": _counted(spent),
            "total_cost_usd": _cost(spent) if spent else 0.0,
            "cost_complete": _complete(spent),
        }


OpenRouter = ChatCompletions  # the backend at its defaults: OpenRouter's endpoint, routing on


class _Chunks(_Stream):
    """The chunks of a chat completion."""

    def __init__(self, say: Callable[[str], None]) -> None:
        super().__init__(say)
        self._body: dict = {}
        self._choice: dict = {}
        self._message: dict = {}
        self._texts: dict[str, list[str]] = {}  # the message's fields that come in pieces
        self._calls: list[dict] = []
        self._at: dict[object, dict] = {}  # the call being written at each index

    def add(self, event: dict) -> str:
        self._body |= {k: v for k, v in event.items() if k != "choices" and v is not None}
        said = ""
        for choice in event.get("choices") or []:
            if choice.get("index"):
                continue  # another sample of the answer, which is not read whole either
            told = {k: v for k, v in choice.items() if k not in ("delta", "message")}
            self._choice |= {k: v for k, v in told.items() if v is not None}
            delta = choice.get("delta") or {}
            piece = _text(delta.get("content"))
            said += piece
            for k, v in delta.items():
                if k == "tool_calls":
                    self._call(v or [])
                elif k == "content" and isinstance(v, list):
                    self._texts.setdefault(k, []).append(piece)
                    if rest := [part for part in v if part.get("type") != "text"]:
                        self._message[_REASONS] = [*(self._message.get(_REASONS) or []), *rest]
                elif isinstance(v, str) and k != "role":
                    self._texts.setdefault(k, []).append(v)
                elif isinstance(v, list):  # the details of a reasoning come a few at a time
                    self._message[k] = [*(self._message.get(k) or []), *v]
                elif v is not None:
                    self._message[k] = v
        self.ended = self.ended or bool(
            self._choice.get("finish_reason") or self._body.get("error")
        )
        return said

    def _call(self, pieces: list[dict]) -> None:
        for piece in pieces:
            at, ident, function = piece.get("index"), piece.get("id"), piece.get("function") or {}
            call = self._at.get(at)
            # some servers write every call at one index, each with an id of its own
            if call is None or (ident and call["id"] and ident != call["id"]):
                call = {"id": None, "type": "function", "function": {"name": "", "arguments": ""}}
                self._at[at] = call
                self._calls.append(call)
            call["id"] = ident or call["id"]
            call["function"]["name"] = function.get("name") or call["function"]["name"]
            written = function.get("arguments") or ""
            call["function"]["arguments"] += (
                written if isinstance(written, str) else json.dumps(written)
            )

    def whole(self) -> dict:
        message = {**self._message, **{k: "".join(v) for k, v in self._texts.items()}}
        if self._calls:
            message["tool_calls"] = self._calls
        body = {**self._body, "choices": [{**self._choice, "message": message}]}
        return body | ({"object": "chat.completion"} if "object" in body else {})


def _endpoint(url: object) -> None:
    """Refuses an endpoint that is not https, or plain http to a loopback address. A URL carrying a
    user or a password is refused too: the key rides the header, never the address."""
    parts = urllib.parse.urlsplit(url) if isinstance(url, str) else None
    host = (parts.hostname or "") if parts else ""
    if parts and host and not (parts.username or parts.password):
        if parts.scheme == "https" or (parts.scheme == "http" and _loopback(host)):
            return
    # named without its user, password, query or fragment, where a refused address may carry a key
    shown = (
        urllib.parse.urlunsplit((parts.scheme, parts.netloc.rpartition("@")[2], parts.path, "", ""))
        if parts
        else type(url).__name__
    )
    raise ValueError(
        f"url is an https address, or http to a loopback address, with no user in it: not {shown!r}"
    )


def _loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _usage(spent: list[dict], last: dict) -> dict:
    """Summed over every attempt: a sampled-again blank answer was billed too. A figure is summed over
    the attempts that reported it and is None when none did, so an attempt that reported nothing never
    reads as a zero; `_counted` says whether every attempt is in the sums. The same shape the CLI
    reports, so the bench reads both alike."""
    prompt = _total(s.get("prompt_tokens") for s in spent)
    cached = _total((s.get("prompt_tokens_details") or {}).get("cached_tokens") for s in spent)
    completion = _total(s.get("completion_tokens") for s in spent)
    reasoning = _total(
        (s.get("completion_tokens_details") or {}).get("reasoning_tokens") for s in spent
    )
    return {
        **last,
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "input_tokens": _total(_fresh(s) for s in spent),
        "cache_read_input_tokens": cached,
        "cache_creation_input_tokens": 0,
        "output_tokens": completion,
        "reasoning_output_tokens": reasoning,
    }


def _fresh(s: dict) -> int | None:
    """The part of an attempt's prompt that no cache held: all of it where the provider names no cached
    part, and None where it names one that is no count or is more than the prompt."""
    prompt, cached = (
        s.get("prompt_tokens"),
        (s.get("prompt_tokens_details") or {}).get("cached_tokens", 0),
    )
    return None if prompt is None or cached is None or cached > prompt else prompt - cached


def _total(figures) -> int | None:
    known = [n for n in figures if n is not None]
    return sum(known) if known else None


def _counted(spent: list[dict]) -> bool:
    """Whether every attempt is in every sum above: each reported both token counts, and no part of one
    that it named could not be read."""
    return all(
        _fresh(s) is not None
        and s.get("completion_tokens") is not None
        and (s.get("completion_tokens_details") or {}).get("reasoning_tokens", 0) is not None
        for s in spent
    )


def _cost(spent: list[dict]) -> float | None:
    """The known subtotal; `_complete` says whether every attempt is in it."""
    costs = [s.get("cost") for s in spent if s.get("cost") is not None]
    return sum(costs) if costs else None


def _complete(spent: list[dict]) -> bool:
    return all(s.get("cost") is not None for s in spent)


def _role(m: Message) -> str:
    return m.role if m.role in ("system", "user", "assistant") else "user"


def _part(part: str | Image) -> dict:
    """One part of an input that holds images, as the protocol writes it."""
    if isinstance(part, str):
        return {"type": "text", "text": part}
    return {"type": "image_url", "image_url": {"url": part.url, "detail": part.detail}}


def _roled(messages: list[Message], part: Callable[[str | Image], dict] = _part) -> list[dict]:
    """The view as the protocol's messages. Only the head is a system message; a SYSTEM notification
    mid-conversation goes as user, which every OpenAI-compatible provider accepts. An input that holds
    images goes as its parts, each written by *part*."""
    return [
        {
            "role": _role(m) if i == 0 else ("user" if m.role == "system" else _role(m)),
            "content": [part(p) for p in m.parts] if m.parts else m.content,
        }
        for i, m in enumerate(messages)
    ]


def _refuse_set(backend: ChatCompletions, names: tuple[str, ...]) -> None:
    """Refuses any field in *names* that holds something other than its default: a setting the backend's
    protocol does not take is an error when it is built, never left out of the request unsaid."""
    given = [
        f.name for f in fields(backend) if f.name in names and getattr(backend, f.name) != f.default
    ]
    if given:
        raise ValueError(f"{type(backend).__name__} does not take {', '.join(given)}")


async def _post(
    payload: bytes,
    key: str | None,
    timeout: float,
    url: str = URL,
    attribution: bool = True,
    *,
    header: str | None = None,
    read: Callable[[object], dict | None] | None = None,
    stream: _Stream | None = None,
) -> dict:
    """One request. An answer in a shape `__call__` cannot read is a failed attempt. With no key, no
    Authorization header is sent. `header` names the header the key rides alone, where it is not
    `Authorization` as a bearer token; `read` turns another protocol's answer into a chat completion, or
    gives None for one it cannot read; `stream` puts one that comes as a stream together first."""
    _endpoint(url)
    headers = {"Content-Type": "application/json"}
    if key and header:
        headers[header] = key
    elif key:
        headers["Authorization"] = f"Bearer {key}"
    if attribution:
        headers["HTTP-Referer"] = "https://github.com/ohdearquant/lionagi"
        headers["X-Title"] = "lionagi"

    def completion(data: object) -> dict | None:
        data = data if read is None else read(data)
        return data if _readable(data) else None

    answer = await _transport._post(url, headers, payload, key, timeout, completion, stream=stream)
    if answer.data is None:
        raise OpenRouterError(
            answer.error, retry_after=_retry_after(answer.headers), status=answer.status
        )
    return answer.data


_COUNTS = {"prompt_tokens", "completion_tokens", "cached_tokens", "reasoning_tokens"}
_PARTS = {"prompt_tokens_details": "cached_tokens", "completion_tokens_details": "reasoning_tokens"}
_REASONS = "reasoning_details"  # where a message holds what the model thought, as a list


def _figures(usage: object) -> dict:
    """The usage as the provider wrote it, but for the figures read here: one that is no count, or no cost,
    is None, and one given as null is left out. The answer is the turn whatever its bill looks like, and a
    figure not understood is unknown."""
    read = {k: v for k, v in _table(usage).items() if v is not None}
    for name in read.keys() & _COUNTS:
        read[name] = _n(read, name)
    for name in read.keys() & _PARTS.keys():
        part = read[name]
        read[name] = _figures(part) if isinstance(part, dict) else {_PARTS[name]: None}
    if "cost" in read:
        cost = read["cost"]
        if isinstance(cost, dict):  # Perplexity gives the parts of it, and their sum
            cost = cost.get("total_cost")
        # at most 1e300, so the sum of a call's attempts is a number too
        priced = type(cost) in (int, float) and 0 <= cost <= 1e300
        read["cost"] = cost if priced else None
    return read


def _text(content: object) -> str:
    """The text of a message: a text, or the parts of one, of which those of another type are not it, such
    as what a reasoning model of Mistral's thought. Raises TypeError for any other."""
    if content is None or isinstance(content, str):
        return content or ""
    if not isinstance(content, list) or not all(isinstance(part, dict) for part in content):
        raise TypeError("the content is neither a text nor a list of parts")
    return "".join(part["text"] for part in content if part.get("type") == "text")


def _readable(data: object) -> bool:
    """Whether the body is an answer in the shape `__call__` reads: the first choice a table whose message
    is a table, its content a text or parts (`_text`), its tool calls a list. A 200 in another shape is a
    failed attempt whose bill is unknown, not an exception."""
    if not isinstance(data, dict):
        return False
    if data.get("error"):
        return True
    choices = data.get("choices")
    if choices is None:
        return True
    if not isinstance(choices, list):
        return False
    if not choices:
        return True
    choice = choices[0]
    if not isinstance(choice, dict):
        return False
    message = choice.get("message")
    if message is None:
        return True
    if not isinstance(message, dict):
        return False
    try:
        _text(message.get("content"))
    except (KeyError, TypeError):
        return False
    calls = message.get("tool_calls")
    if calls is None:
        return True
    # each call a table whose function is a table, as `tool_calls_text` reads them
    return isinstance(calls, list) and all(
        isinstance(c, dict) and (c.get("function") is None or isinstance(c["function"], dict))
        for c in calls
    )
