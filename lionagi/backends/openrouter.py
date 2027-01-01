"""The OpenAI-compatible chat-completion backend (lion1 ADR-0009, lionagi ADR-0157 D9): the view in as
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

import asyncio
import hmac
import http.client
import ipaddress
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from asyncio import CancelledError  # by name: tests stand in for the module's `asyncio`
from asyncio import timeout as _bounded
from collections.abc import Callable
from dataclasses import dataclass, field, fields
from typing import Any, ClassVar

from pydantic import BaseModel

from lionagi.runtime.actor import Message, Reply
from lionagi.runtime.record import Image
from lionagi.runtime.spec import Spec, spec_name

from . import _transport
from ._transport import (
    _KEY,
    _KEY_FORM,
    _calibrated,
    _ceiling,
    _deadline,
    _extra,
    _input_estimate,
    _InputUncountedError,
    _left,
    _over_ceiling,
    _passed,
    _past,
    _redact,
    _retries,
    _retry_after,
    _scrubbed,
    _sends_by,
    _wait,
    _why,
    _windows,
)
from .credentials import CredentialError, CredentialProvider, Environment, ask, named
from .markup import (
    _COMMAND,
    _UNOFFERED,
    _UNREAD,
    native_calls_text,
    normalize,
    tool_calls_text,
)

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


class ChatCompletionsError(RuntimeError):
    def __init__(
        self,
        message: str,
        retry_after: float | None = None,
        over_ceiling: bool = False,
        status: int | None = None,
    ) -> None:
        super().__init__(message)
        self.over_ceiling = over_ceiling  # not sent: its input is over the model's input ceiling
        self.retry_after = retry_after  # the refusing response's `Retry-After`, in seconds
        self.status = status  # the HTTP status it was refused with, also one named in a body


OpenRouterError = ChatCompletionsError


@dataclass
class ChatCompletions:
    images: ClassVar[bool] = True  # a message's images are sent (lionagi ADR-0158 D7)

    model: str
    timeout: float = 300.0
    # a turn is a whole program, so the cap is sized for one: at 8192, 3 of 125 turns that wrote
    # 40 to 52 actions were cut mid-tag on the first ten SWE-bench instances. None sends no limit, so
    # the provider's own applies
    max_tokens: int | None = 32768
    temperature: float | None = None
    provider: dict | None = None  # OpenRouter provider routing, e.g. {"order": ["DeepSeek"]}
    reasoning: dict | None = None  # OpenRouter reasoning control, e.g. {"enabled": False}
    stop: list[str] | None = (
        None  # sequences that end the completion; the text before them is the answer
    )
    retries: int = 4  # on a transient failure (429, 5xx, an empty or errored choice), with backoff
    # asked for the key once per call (ADR-0157 D5); the account it names rides the call's envelope.
    # None sends no key, for a server on the user's own machine that takes none. Left out, it is
    # `OPENROUTER_API_KEY` in the environment, which rides OpenRouter's own `URL` alone: a backend at
    # any other address that would read it is refused, built or called, so that key never rides a url
    # it was not read for
    credentials: CredentialProvider | None = Environment(ENV)
    url: str = URL  # the chat-completions endpoint
    routing: bool = True  # OpenRouter's own request fields and headers; off for every other server
    # the body field the output limit rides: OpenAI's newer models take only max_completion_tokens
    limit_field: str = "max_tokens"
    # the specs offered as the provider's tool schemas, for a run that uses native tool calling
    # (lionagi ADR-0157 D3): built with the specs of the profile the backend serves; empty sends none
    tools: tuple[Spec, ...] = ()
    calls: list[dict] = field(default_factory=list)  # response envelope per call, minus the text
    # the whole call's bound, in seconds (lionagi ADR-0029): asking for the key, every attempt and every
    # wait between them. A call past it ends with its envelope landed and an error naming the deadline.
    # None bounds each request by `timeout` alone. Keyword-only, so no field moves from its place
    deadline: float | None = field(default=None, kw_only=True)
    # request fields the backend has no setting for, sent as written, e.g. {"top_p": 0.9}; one it writes
    # itself is refused (lionagi ADR-0158 D6)
    extra: dict | None = field(default=None, kw_only=True)
    # the input the model accepts, in tokens (lionagi ADR-0130): a request estimated over it is refused
    # before it is sent, with nothing counted. None checks nothing. Last, so every earlier field keeps
    # its place
    max_input_tokens: int | None = None
    _schemas: list[dict] = field(init=False, repr=False, compare=False, default_factory=list)
    _names: dict[str, str] = field(init=False, repr=False, compare=False, default_factory=dict)
    # the provider's count per token the input estimate counted, raised as calls report it
    _input_scale: float = field(default=1.0, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        _endpoint(self.url)
        _ceiling(self.max_input_tokens)
        _deadline(self.deadline)
        _retries(self.retries)
        if _router_key(self.credentials) and self.url != URL:
            raise ValueError(
                "credentials are given for any url but OpenRouter's own: a provider, or None "
                f"for a server that takes no key; {ENV} is read for OpenRouter's address alone"
            )
        self.tools = tuple(self.tools)
        self._schemas, self._names = _tool_schemas(self.tools)
        self._check_protocol()
        if self.extra is not None:
            self._check_extra(self.extra)

    def _check_protocol(self) -> None:
        """Refuses a setting the protocol this backend speaks has no field for."""
        if self.limit_field not in ("max_tokens", "max_completion_tokens"):
            raise ValueError(
                f"limit_field is max_tokens or max_completion_tokens, not {self.limit_field!r}"
            )
        if not self.routing and (self.provider or self.reasoning is not None):
            # OpenRouter's fields would be refused by the server, or worse, silently ignored
            raise ValueError("provider and reasoning are OpenRouter's fields: set routing=True")

    def _check_extra(self, extra: object) -> None:
        """Refuses an `extra` that names a field of the request this backend writes itself."""
        written = {"model", "messages", "max_tokens", "max_completion_tokens", "temperature"}
        written |= {"stop", "tools"}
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
        if self._schemas:
            body["tools"] = self._schemas
        return body | (self.extra or {})

    def _send(
        self, by: float | None, payload: bytes, key: str | None, timeout: float
    ) -> dict | None:
        """One request, on a worker thread: its answer as a chat completion, or None where the call's
        deadline (`by`) passed before it was sent. A backend for another protocol sends its own request
        here and has the answer read into this shape, so the retries, the deadline, the bill and the
        redaction are one code for every such backend."""
        return _post_by(by, payload, key, timeout, self.url, self.routing)

    async def __call__(self, messages: list[Message]) -> str:
        # cut at the deadline, the call's own cancellation lands its envelope, naming the deadline
        try:
            async with _bounded(self.deadline) as limit:
                return await self._call(messages, limit)
        except TimeoutError:
            if self.deadline is None or not limit.expired():
                raise
        raise OpenRouterError(_past(self.deadline))  # past the handler, with no context (S32)

    async def _call(self, messages: list[Message], limit: asyncio.Timeout) -> str:
        t0 = time.monotonic()
        account = None  # the key's account, once the provider has answered
        counted = None  # the request's input as the estimate counted it, when it was counted
        over = False  # whether the estimate is over the model's ceiling
        try:
            body = self.body(messages)
            if self.max_input_tokens is not None:
                try:
                    # off the loop: a long body takes a while to count, and the encoding's first use
                    # reads its file
                    counted, estimate = await asyncio.to_thread(
                        _input_estimate, body, self.max_input_tokens, self._input_scale
                    )
                except _InputUncountedError as e:
                    raise OpenRouterError(str(e)) from None
                if over := estimate > self.max_input_tokens:
                    raise OpenRouterError(
                        _over_ceiling(estimate, self.max_input_tokens, self._input_scale)
                    )
            key = None
            if _router_key(self.credentials) and self.url != URL:
                raise OpenRouterError(
                    f"the credentials read {ENV}, which is for OpenRouter's own address, and url "
                    "is another: give the backend credentials for it"
                )
            if self.credentials is not None:
                got = await ask(self.credentials)
                if not _KEY.fullmatch(got.value):
                    # refused as the Messages backend refuses it: a trailing newline failed inside the
                    # request, which counted it as sent
                    raise CredentialError(f"{got.source} is not {_KEY_FORM}")
                if self.url != URL and _router_value(got.value):
                    raise OpenRouterError(
                        f"{got.source} is OpenRouter's key, which is for OpenRouter's own address, "
                        "and url is another: give the backend credentials for it"
                    )
                key, account = got.value, got.account
            payload = json.dumps(body).encode()
        except CancelledError:
            # cancelled while the provider was asked: nothing was sent, and the envelope says so
            self._bill_failure([], _why(limit, self.deadline), 0, t0)
            raise
        except Exception as e:
            # refused here, nothing sent: the envelope says so, with a known zero (lion1 ADR-0009/C5)
            unsent = (
                str(e)
                if isinstance(e, (OpenRouterError, CredentialError))
                else f"the request could not be built: {type(e).__name__}"
            )
            self._bill_failure([], unsent, 0, t0, account)
        else:
            unsent = None
        if unsent is not None:
            # past the handler, with no context (lion1 ADR-0009 S32)
            raise OpenRouterError(unsent, over_ceiling=over)
        spent: list[dict] = []  # every response's usage, so a retried attempt's bill is not lost
        posting = False  # a request is out: cancelled there, its bill is unknown, not absent
        sent = 0  # requests sent, the attempts a cancelled or unreadable call reports
        try:
            for attempt in range(self.retries + 1):
                if _passed(limit):
                    # the deadline is due and its timer has not had a turn, held back by work on the
                    # loop thread (a key answered there, the body serialized): checked with nothing
                    # between it and the dispatch, so no request goes out past it (lionagi ADR-0029 D2)
                    self._bill_failure(spent, _past(self.deadline), sent, t0, account)
                    raise OpenRouterError(_past(self.deadline))
                try:
                    posting = True
                    sent += 1
                    data = await asyncio.to_thread(
                        self._send, _sends_by(limit), payload, key, _left(limit, self.timeout)
                    )
                except OpenRouterError as e:
                    posting = False
                    if str(e).startswith("request failed"):
                        spent.append(
                            {}
                        )  # it went out and no readable answer came back: billed or not is unknown
                    if attempt < self.retries and _transient(str(e)):
                        await asyncio.sleep(_wait(attempt, e.retry_after))
                        continue
                    self._bill_failure(spent, str(e), attempt + 1, t0, account)
                    raise
                posting = False
                if data is None:
                    # the deadline passed while the request waited for a worker: it was not sent
                    sent -= 1
                    self._bill_failure(spent, _past(self.deadline), sent, t0, account)
                    raise OpenRouterError(_past(self.deadline))
                spent.append(data.get("usage") or {})
                if data.get("error"):
                    # a 200 whose body is the provider's error, not a choice: named by its own code and
                    # retried only when that code is transient, never because its prose says timeout
                    err = (
                        data["error"]
                        if isinstance(data["error"], dict)
                        else {"message": data["error"]}
                    )
                    error = f"error {err.get('code')}: {err.get('message')}"
                    if err.get("metadata"):
                        error += f" {json.dumps(err['metadata'])}"
                    if attempt < self.retries and _transient(f"HTTP {err.get('code')}"):
                        await asyncio.sleep(2.0 * 2**attempt)
                        continue
                    self._bill_failure(spent, error, attempt + 1, t0, account)
                    code = str(err.get("code"))  # a number, or its digits as a text
                    raise OpenRouterError(error, status=int(code) if code.isdecimal() else None)
                choice = (data.get("choices") or [{}])[0]
                message = choice.get("message") or {}
                text = message.get("content") or ""
                finish = choice.get("finish_reason")
                if self._schemas and message.get("tool_calls"):
                    # tools were offered, and the answer is its text then its calls in order, each
                    # written as the LNDL of the same command (lionagi ADR-0157 D3)
                    text = native_calls_text(text, message["tool_calls"], self._names)
                elif not text and message.get("tool_calls"):
                    # No tools were offered, so the model wrote its turn in its native tool-call format
                    # and the provider parsed it out of the content. That is the model's turn: the tag
                    # text sits in the call's name, and it is handed back as the text the model wrote
                    # (40 of 952 Mini-50 turns came this way; as a JSON dump 21 of them were unreadable)
                    text = tool_calls_text(message["tool_calls"])
                if text or finish == "length":
                    break
                if finish == "stop":
                    # a finished answer with nothing in it: the provider billed 80 to 220 output tokens
                    # and returned content, reasoning and refusal all null (about 1 call in 100 with
                    # thinking off, mostly the second turn). There is nothing to read, so sample again;
                    # if it stays empty the loop is told a blank turn came back and goes on
                    if attempt < self.retries:
                        await asyncio.sleep(1.0)
                        continue
                    break
                # an errored choice: the provider's fault, not the model's turn
                if attempt < self.retries:
                    await asyncio.sleep(2.0 * 2**attempt)
                    continue
                error = f"empty answer after {attempt + 1} attempts, finish_reason={finish}"
                self._bill_failure(spent, error, attempt + 1, t0, account)
                raise OpenRouterError(error)
            envelope = {k: v for k, v in data.items() if k != "choices"}
            envelope["finish_reason"] = choice.get("finish_reason")
            envelope["native_finish_reason"] = choice.get("native_finish_reason")
            if message.get("tool_calls"):
                envelope["tool_calls"] = message["tool_calls"]
            if not text.strip():
                # nothing readable came back: keep the whole message, so the turn can be diagnosed
                # from the record instead of reproduced (12 of 1022 Mini-50 turns came back blank
                # with 37 to 140 output tokens and no finish reason, and nothing said what they were)
                envelope["message"] = message
            envelope["attempts"] = attempt + 1
            envelope["duration_api_ms"] = int(
                (time.monotonic() - t0) * 1000
            )  # retries and backoff included
            envelope["usage"] = _usage(spent, data.get("usage") or {})
            envelope["usage_complete"] = _counted(spent)
            envelope["total_cost_usd"] = _cost(spent)
            envelope["cost_complete"] = _complete(spent)
            if account is not None:
                envelope["account"] = account
            if len(spent) > 1:
                envelope["attempt_usage"] = spent
            refused = None
            if not self._schemas and message.get("content") and message.get("tool_calls"):
                # the model's turn in both channels: read by halves, either could run without the other,
                # so none of it runs and the model is told (ADR-0151/C4); the envelope keeps the calls
                refused = (
                    "the turn came back in two channels, as text and as a native tool call, and nothing "
                    "in it was executed: write the whole turn as text, the tags included; this "
                    "conversation has no tool-call API"
                )
            # the prompt the answering attempt sent; the envelope's usage sums every attempt for the bill
            # the provider's own markup around a tag is rewritten to the tag before the runtime reads it
            prompt = (data.get("usage") or {}).get("prompt_tokens")
            self._input_scale = _calibrated(self._input_scale, counted, prompt)
            reply = Reply(
                normalize(text),
                prompt_tokens=prompt,
                cost=envelope["total_cost_usd"],
                refused=refused,
                limited=finish == "length",
            )
        except CancelledError:
            if posting:
                spent.append({})
            self._bill_failure(spent, _why(limit, self.deadline), sent, t0, account)
            raise
        except OpenRouterError:
            raise
        except Exception as e:
            # anything else still lands a failed envelope (lion1 ADR-0009/C5); the error names the class only,
            # since its text may carry what the provider sent, and a request out when it was raised
            # may have been billed
            if posting:
                spent.append({})
            unread = f"the response could not be read: {type(e).__name__}"
            self._bill_failure(spent, unread, sent, t0, account)
        else:
            self.calls.append(envelope)
            return reply
        raise OpenRouterError(unread)  # past the handler, with no context (lion1 ADR-0009 S32)

    def _bill_failure(
        self,
        spent: list[dict],
        error: str,
        attempts: int,
        t0: float,
        account: str | None = None,
    ) -> None:
        """Every call that ends in an error lands on `calls` as a failed envelope carrying what was
        observed (lion1 ADR-0009/C5): the attempts the provider billed, or may have billed (a blank answer,
        then the transport failing); none when it was refused before any, whose cost is a complete
        zero."""
        self.calls.append(
            {
                "error": error,
                "attempts": attempts,
                "duration_api_ms": int((time.monotonic() - t0) * 1000),
                "usage": _usage(spent, {}),
                "usage_complete": _counted(spent),
                "total_cost_usd": _cost(spent) if spent else 0.0,
                "cost_complete": _complete(spent),
                "attempt_usage": spent,
                # the account as the provider named it, checked again: a name outside the label form
                # is recorded nowhere
                **({"account": account} if named(account) else {}),
            }
        )


OpenRouter = ChatCompletions  # the backend at its defaults: OpenRouter's endpoint, routing on

# the names the chat-completions protocol takes for a tool
_TOOL_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")


def _tool_schemas(specs: tuple[Spec, ...]) -> tuple[list[dict], dict[str, str]]:
    """Each spec as the provider's tool schema, derived from the spec alone, and the map from the name
    each is offered under back to its command. A command's dots, which the protocol does not take in
    a name, are offered as `__`; two specs offered under one name are refused, as is a name the
    protocol would refuse and a command outside the form the parser reads, so every call the provider
    makes to an offered tool is written back as its command."""
    schemas: list[dict] = []
    names: dict[str, str] = {}
    for spec in specs:
        if not (isinstance(spec, type) and issubclass(spec, BaseModel)):
            raise TypeError(f"tools are specs, Pydantic model classes, not {spec!r}")
        command = spec_name(spec)
        offered = command.replace(".", "__")
        if not _TOOL_NAME.fullmatch(offered):
            raise ValueError(f"spec {command!r} has no name a tool schema takes: {offered!r}")
        if not _COMMAND.fullmatch(command) or command in (_UNOFFERED, _UNREAD):
            raise ValueError(f"spec {command!r} has no name a call is written back under")
        if offered in names:
            raise ValueError(
                f"specs {names[offered]!r} and {command!r} are both offered as {offered!r}"
            )
        names[offered] = command
        schema = spec.model_json_schema()
        function = {"name": offered, "parameters": schema}
        if schema.get("description"):
            function["description"] = schema["description"]
        schemas.append({"type": "function", "function": function})
    return schemas, names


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
        "input_tokens": None if prompt is None else prompt - (cached or 0),
        "cache_read_input_tokens": cached,
        "cache_creation_input_tokens": 0,
        "output_tokens": completion,
        "reasoning_output_tokens": reasoning,
    }


def _total(figures) -> int | None:
    known = [n for n in figures if n is not None]
    return sum(known) if known else None


def _counted(spent: list[dict]) -> bool:
    """Whether every attempt reported both token counts, so the usage above is the whole."""
    return all(s.get(k) is not None for s in spent for k in _COUNTS)


def _cost(spent: list[dict]) -> float | None:
    """The known subtotal; `_complete` says whether every attempt is in it."""
    costs = [s.get("cost") for s in spent if s.get("cost") is not None]
    return sum(costs) if costs else None


def _complete(spent: list[dict]) -> bool:
    return all(s.get("cost") is not None for s in spent)


def _transient(message: str) -> bool:
    return message.startswith(("HTTP 429", "HTTP 5", "request failed"))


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


def _post_by(
    by: float | None,
    payload: bytes,
    key: str | None,
    timeout: float,
    url: str = URL,
    attribution: bool = True,
    **wire: Any,
) -> dict | None:
    """`_post` on a worker thread, unless the call's deadline (`by`, on `time.monotonic`) passed while
    the request waited for that worker: then nothing is sent and None comes back (lionagi ADR-0029 D2)."""
    if by is not None and time.monotonic() >= by:
        return None
    return _post(payload, key, timeout, url, attribution, **wire)


def _post(
    payload: bytes,
    key: str | None,
    timeout: float,
    url: str = URL,
    attribution: bool = True,
    *,
    header: str | None = None,
    read: Callable[[object], dict | None] | None = None,
) -> dict:
    """One request. The provider's text in an error or an answer is redacted of the key, as the Messages
    backend redacts it (lion1 ADR-0009 S32), and an answer in a shape `__call__` cannot read is a failed attempt.
    With no key there is nothing to redact, and no Authorization header is sent. `header` names the
    header the key rides alone, where it is not `Authorization` as a bearer token; `read` turns another
    protocol's answer into a chat completion, or gives None for one it cannot read."""
    _endpoint(url)
    windows = _windows(key) if key else {}
    headers = {"Content-Type": "application/json"}
    if key and header:
        headers[header] = key
    elif key:
        headers["Authorization"] = f"Bearer {key}"
    if attribution:
        headers["HTTP-Referer"] = "https://github.com/ohdearquant/lionagi"
        headers["X-Title"] = "lionagi"
    elif (urllib.parse.urlsplit(url).hostname or "").lower() == "api.perplexity.ai":
        headers["X-Pplx-Integration"] = "lionagi"
    req = urllib.request.Request(  # noqa: S310 - https, or http to loopback, checked above
        url,
        data=payload,
        headers=headers,
        method="POST",
    )

    def red(text: str) -> str:
        # with no key sent there is nothing of it to find; an empty key would match everywhere
        return _redact(text, key, windows) if key else text

    retry_after = status = None
    ends = time.monotonic() + timeout  # the whole request, body included, within its timeout
    try:
        with _transport._open(req, timeout=timeout) as resp:
            raw = _transport._read_by(resp, ends, timeout).decode(errors="replace")
    except urllib.error.HTTPError as e:
        # the status first: a refusal whose body is cut mid-read is still that refusal, and retried as one
        retry_after = _retry_after({k.lower(): v for k, v in (e.headers or {}).items()})
        try:
            # redacted whole, then cut: cut first, an echo across the 500th character kept its start
            detail = red(_transport._read_by(e, ends, timeout).decode(errors="replace"))[:500]
        except (http.client.HTTPException, OSError) as cut:
            detail = f"(the body could not be read: {type(cut).__name__})"
        finally:
            e.close()
        status, error = e.code, f"HTTP {e.code}: {detail}"
    except urllib.error.URLError as e:
        # the transport's text can carry a proxy's or a server's line: redacted like a body
        error = f"request failed: {red(str(e.reason))}"
    except (http.client.HTTPException, OSError) as e:
        # a response cut mid-body, a garbled status line, a socket that reset or a TLS stream ended
        # early: transient, retried like a 503 (run-2 of the hard45 unaided arm lost two instances at
        # their first call to an uncaught IncompleteRead; an SSLEOFError or a BadStatusLine escaped
        # the same way, with no envelope)
        error = f"request failed: {type(e).__name__}: {red(str(e))}"
    else:
        error = None
    if error is not None:
        # raised past the handler, so the error keeps no context: the exception it replaces, whose text
        # or body the provider wrote, is unredacted (lion1 ADR-0009 S32)
        raise OpenRouterError(error, retry_after=retry_after, status=status)
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        data = None  # not JSON, an integer past the parser's digit limit, or nested past its depth
    if read is not None:
        data = read(data)
    if _readable(data):
        try:
            data, redacted = _scrubbed(data, key, windows) if key else (data, False)
        except RecursionError:
            data = None
        else:
            if redacted:
                data["key_redacted"] = True
            return data
    # an answer nothing can read: transient like a cut body, and the billed attempts before it stay
    raise OpenRouterError(f"request failed: unreadable response body: {red(raw)[:500]}")


_COUNTS = ("prompt_tokens", "completion_tokens")


def _readable(data: object) -> bool:
    """Whether the body is an answer in the shape `__call__` reads: the first choice a table whose message
    is a table, its content text, its tool calls a list; usage, when present, a table of counts and a
    cost. Stricter than the reader on purpose: a count is an integer, so a body writing 12.0 or a usage
    of 0 is refused though `__call__` could read it. A 200 in another shape is a failed attempt whose
    bill is unknown, not an exception."""
    if not isinstance(data, dict):
        return False
    usage = data.get("usage")
    if usage is not None:
        if not isinstance(usage, dict):
            return False
        details = [usage.get("prompt_tokens_details"), usage.get("completion_tokens_details")]
        if any(d is not None and not isinstance(d, dict) for d in details):
            return False
        counts = [usage.get(k) for k in _COUNTS] + [
            (details[0] or {}).get("cached_tokens"),
            (details[1] or {}).get("reasoning_tokens"),
        ]
        if any(n is not None and (type(n) is not int or n < 0) for n in counts):
            return False
        cost = usage.get("cost")
        # at most 1e300, so a sum of a call's attempts stays a float: an integer of 400 digits passed
        # `< inf`, and the sum raised in the failure path too, which then landed no envelope
        if cost is not None and (type(cost) not in (int, float) or not 0 <= cost <= 1e300):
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
    if message.get("content") is not None and not isinstance(message["content"], str):
        return False
    calls = message.get("tool_calls")
    if calls is None:
        return True
    # each call a table whose function is a table, as `tool_calls_text` reads them
    return isinstance(calls, list) and all(
        isinstance(c, dict) and (c.get("function") is None or isinstance(c["function"], dict))
        for c in calls
    )
