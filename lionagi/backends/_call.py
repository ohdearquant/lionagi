"""One call of an HTTP backend: the settings every such backend has, and the loop that asks for the key,
sends, tries again, reads the answer and keeps the bill (lionagi ADR-0157). A backend brings its
protocol: the request's body, the request itself, and what its answer says.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from asyncio import CancelledError  # by name: tests stand in for the module's `asyncio`
from asyncio import timeout as _bounded
from collections.abc import Callable
from dataclasses import KW_ONLY, dataclass, field, replace
from typing import Any, ClassVar

from pydantic import BaseModel

from lionagi.runtime.actor import Message, Reply
from lionagi.runtime.parts import AnswerPart, Parts
from lionagi.runtime.spec import Spec, spec_name

from ._headers import WRITTEN, checked, through, without
from ._transport import (
    _KEY,
    _KEY_FORM,
    _calibrated,
    _ceiling,
    _deadline,
    _endpoint,
    _extra,
    _hidden,
    _input_estimate,
    _limits,
    _over_ceiling,
    _passed,
    _past,
    _retries,
    _retry_after,
    _wait,
    _why,
)
from .credentials import CredentialError, CredentialProvider, Key, _Default, ask, named
from .markup import (
    _COMMAND,
    _MARKED,
    _UNOFFERED,
    _UNREAD,
    native_calls_text,
    normalize,
    tool_calls_text,
)

__all__ = ("BackendError", "Said", "HTTPBackend")


class BackendError(RuntimeError):
    """A call that came to no answer."""

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        retry_after: float | None = None,
        headers: dict | None = None,
        over_ceiling: bool = False,
        declined: bool = False,
    ) -> None:
        super().__init__(message)
        self.status = status  # the HTTP status it was refused with, also one named in a body
        self.retry_after = retry_after  # the refusing response's `Retry-After`, in seconds
        self.headers = (
            headers or {}
        )  # the refusing response's, so its limits and request id are kept
        self.over_ceiling = over_ceiling  # not sent: its input is over the model's input ceiling
        self.declined = declined  # the model declined to answer, which another may not


@dataclass(frozen=True)
class Said:
    """What an answer says, whatever protocol it came in."""

    text: str
    calls: list[dict]  # its native tool calls, in the shape of a chat completion's
    finish: (
        str | None
    )  # as a chat completion names it; `length` is an answer cut at the output limit
    native_finish: Any  # as the provider named it
    prompt: int | None  # the tokens of the prompt, as the provider counted them
    kept: dict  # what the call's envelope keeps of the response beside all this
    message: Any  # the answer as it came, kept when nothing in it can be read
    # whether an answer with nothing in it is the model's turn, or else a fault of the provider's
    finished: bool
    # why it is not the whole of an answer, whatever text it has
    fault: str | None = None
    again: bool = True  # whether another request may bring what this one did not
    declined: bool = False  # the fault is that the model declined


@dataclass
class HTTPBackend:
    """One model behind one endpoint. Every setting but the model is given by name."""

    images: ClassVar[bool] = True  # a message's images are sent (lionagi ADR-0158 D7)
    # an answer is given as it is written, to `on_part` (ADR-0159 D12)
    parts: ClassVar[bool] = True
    _error: ClassVar[type[BackendError]] = BackendError
    # the fields that ask for an answer as it is written
    _streamed: ClassVar[dict] = {"stream": True}
    _path: ClassVar[str] = ""  # what `url` has after the address of the server
    _key_header: ClassVar[str] = "Authorization"  # the one the key rides
    _written: ClassVar[frozenset[str]] = WRITTEN  # the names of those the backend writes itself

    model: str
    _: KW_ONLY
    timeout: float = 300.0
    # a turn is a whole program, so the cap is sized for one: at 8192, 3 of 125 turns that wrote
    # 40 to 52 actions were cut mid-tag on the first ten SWE-bench instances. None sends no limit, so
    # the provider's own applies
    max_tokens: int | None = 32768
    temperature: float | None = None
    # sequences that end the completion; the text before them is the answer
    stop: list[str] | None = None
    # on a failure that may pass (`_transient`, and an empty or errored answer), with backoff
    retries: int = 4
    # asked for the key once per call (ADR-0157 D5); the account it names rides the call's envelope
    credentials: CredentialProvider | None = None
    url: str = (
        ""  # where the requests go; one that is not the provider's own needs `credentials`, or None
    )
    # the specs offered as the provider's own tools, for a run that uses native tool calling (lionagi
    # ADR-0157 D3): built with the specs of the profile the backend serves; empty sends none
    tools: tuple[Spec, ...] = ()
    calls: list[dict] = field(default_factory=list)  # response envelope per call, minus the text
    # the whole call's bound, in seconds (lionagi ADR-0029): asking for the key, every attempt and every
    # wait between them. A call past it ends with its envelope landed and an error naming the deadline.
    # None bounds each request by `timeout` alone
    deadline: float | None = None
    # request fields the backend has no setting for, sent as written, e.g. {"top_p": 0.9}; one it writes
    # itself is refused (lionagi ADR-0158 D6)
    extra: dict | None = None
    # headers that go with every request, such as one a gateway asks for; one the backend writes itself is
    # refused, and no error shows a value (lionagi ADR-0158 D6)
    headers: dict[str, str] | None = field(default=None, repr=False)
    # the input the model accepts, in tokens (lionagi ADR-0130): a request estimated over it is refused
    # before it is sent, with nothing counted. None checks nothing
    max_input_tokens: int | None = None
    # each tool by the name it is offered under, with its description and the schema of its parameters
    _offered: list[dict] = field(init=False, repr=False, compare=False, default_factory=list)
    _names: dict[str, str] = field(init=False, repr=False, compare=False, default_factory=dict)
    # the provider's count per token the input estimate counted, raised as calls report it
    _input_scale: float = field(default=1.0, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        _endpoint(self.url, anywhere=True)
        if self._strays():
            raise ValueError(
                "credentials are given for any url but the provider's own: a provider, or None for a "
                "server that takes no key"
            )
        _ceiling(self.max_input_tokens)
        _deadline(self.deadline)
        _retries(self.retries)
        self.headers = self._given() or None  # a copy, which the caller's table does not change
        self.tools = tuple(self.tools)
        self._offered, self._names = _offer(self.tools)
        self._check_protocol()
        if self.extra is not None:
            self._check_extra(self.extra)
            # with none offered, the field is the caller's: a provider has tools of its own
            if self.tools:
                _extra(self.extra, ("tools",))

    # what a backend brings

    def _check_protocol(self) -> None:
        """Refuses a setting the protocol this backend speaks has no field for."""

    def _check_extra(self, extra: object) -> None:
        """Refuses an `extra` that names a field of the request this backend writes itself."""
        raise NotImplementedError

    def body(self, messages: list[Message]) -> dict:
        """The request for the view."""
        raise NotImplementedError

    async def _send(
        self,
        payload: bytes,
        key: str | None,
        messages: list[Message],
        heard: Callable[[dict], None],
        say: Callable[[str], None] | None = None,
    ) -> dict:
        """One request: the body of its answer. `heard` takes the response's headers as soon as they are
        read, and `say` the text of an answer that comes as a stream, as it comes."""
        raise NotImplementedError

    async def _attempt(
        self,
        payload: bytes,
        key: str | None,
        messages: list[Message],
        heard: Callable[[dict], None],
        say: Callable[[str], None] | None,
        paid: Callable[[dict], None],
    ) -> dict:
        """One attempt at an answer, as `_send` gives it. A protocol whose answer can take several requests gives
        `paid` the body of each but the last."""
        return await self._send(payload, key, messages, heard, say)

    def _spend(self, data: dict) -> dict:
        """What one answer reports it used, as `_bill` reads it."""
        return _table(data.get("usage"))

    def _said(self, data: dict) -> Said:
        raise NotImplementedError

    def _bill(self, spent: list[dict], last: dict) -> dict:
        """The call's `usage`, `usage_complete`, `total_cost_usd` and `cost_complete`, over every attempt
        in `spent`; an empty one is an attempt that may have been billed and reported nothing. `last` is
        the answering attempt's. With no attempt the cost is a known zero."""
        raise NotImplementedError

    def _given(self) -> dict[str, str]:
        given = checked({} if self.headers is None else self.headers, self._written)
        if self.credentials is not None and self._key_header.lower() in map(str.lower, given):
            raise ValueError(
                f"the key is sent in the header {self._key_header!r}: give the key, or the header and no key"
            )
        return given

    def _strays(self) -> bool:
        """Whether the key the backend reads when it is given none would go where it is not for. It is for the
        slip of a url without credentials: the same variable given on purpose is sent."""
        return isinstance(self.credentials, _Default) and self.credentials.strays(self.url)

    def _check_key(self, key: Key) -> None:
        """Refuses a key that is not for this backend's address."""

    async def _asked(self) -> tuple[str | None, str | None]:
        """The key for this call, and the account it is of."""
        if self._strays():  # `url` was set afterwards
            raise self._error(
                "the credentials are for the provider's own address, and url is another: give the "
                "backend credentials for it"
            )
        if self.credentials is None:
            return None, None
        got = await ask(self.credentials)
        if not _KEY.fullmatch(got.value):
            # a trailing newline would fail inside the request, which would count it as sent
            raise CredentialError(f"{got.source} is not {_KEY_FORM}")
        self._check_key(got)
        return got.value, got.account

    # the call

    async def __call__(
        self, messages: list[Message], *, on_part: Callable[[AnswerPart], None] | None = None
    ) -> str:
        """The model's answer. `on_part` is given its text as it is written too: joined, what came of the last
        attempt is the text returned."""
        # cut at the deadline, the call's own cancellation lands its envelope, naming the deadline
        try:
            async with _bounded(self.deadline) as limit:
                return await self._call(messages, limit, on_part)
        except TimeoutError:
            if self.deadline is None or not limit.expired():
                raise
        raise self._error(_past(self.deadline))  # past the handler, with no context

    async def _call(
        self,
        messages: list[Message],
        limit: asyncio.Timeout,
        on_part: Callable[[AnswerPart], None] | None = None,
    ) -> str:
        t0 = time.monotonic()
        account = None  # the key's account, once the provider has answered
        counted = None  # the request's input as the estimate counted it, when it was counted
        over = False  # whether the estimate is over the model's ceiling
        try:
            body = self.body(messages)
            if on_part is not None:
                body = {**self._streamed, **body}
                if (
                    "stream" in self._streamed
                ):  # whatever `extra` says: the parts are read off a stream
                    body["stream"] = True
            if self.max_input_tokens is not None:
                # off the loop: a long body takes a while to count, and the encoding's first use reads its file
                counted, estimate = await asyncio.to_thread(
                    _input_estimate, body, self.max_input_tokens, self._input_scale
                )
                if over := estimate > self.max_input_tokens:
                    raise self._error(
                        _over_ceiling(estimate, self.max_input_tokens, self._input_scale)
                    )
            key, account = await self._asked()
            payload = json.dumps(body).encode()
            # what is taken out of all that is told of an answer, and not out of the answer
            hidden = _hidden(self._given(), key)
        except CancelledError:
            # cancelled while the provider was asked: nothing was sent, and the envelope says so
            self._bill_failure([], _why(limit, self.deadline), 0, t0)
            raise
        except Exception as e:
            # refused here, nothing sent: the envelope says so, with a known zero
            unsent = (
                str(e)
                if isinstance(e, (BackendError, CredentialError))
                else f"the request could not be built: {type(e).__name__}"
            )
            self._bill_failure([], unsent, 0, t0, account=account)
        else:
            unsent = None
        if unsent is not None:
            # past the handler, with no context
            raise self._error(unsent, over_ceiling=over)
        spent: list[dict] = []  # every response's usage, so a retried attempt's bill is not lost
        headers: dict = {}  # the last response's
        posting = False  # a request is out: cancelled there, its bill is unknown, not absent
        sent = 0  # requests sent, the attempts a cancelled or unreadable call reports
        parts = None if on_part is None else Parts(on_part, _MARKED)

        def heard(got: dict) -> None:
            nonlocal headers
            headers = got

        def paid(got: dict) -> None:
            spent.append(through(self._spend(got), hidden))

        def failed(error: str, attempts: int, message: Any = None) -> None:
            self._bill_failure(spent, error, attempts, t0, headers, account, message)

        try:
            for attempt in range(self.retries + 1):
                if _passed(limit):
                    # the deadline is due and its timer has not had a turn, held back by work on the
                    # loop thread (a key answered there, the body serialized): checked with nothing
                    # between it and the dispatch, so no request goes out past it (lionagi ADR-0029 D2)
                    failed(_past(self.deadline), sent)
                    raise self._error(_past(self.deadline))
                try:
                    posting = True
                    sent += 1
                    say = None if parts is None else _said_in(parts, sent)
                    data = await self._attempt(payload, key, messages, heard, say, paid)
                except BackendError as e:
                    posting = False
                    headers = e.headers or headers
                    if str(e).startswith("request failed"):
                        # it went out and no readable answer came back: billed or not is unknown
                        spent.append({})
                    if attempt < self.retries and _transient(str(e), e.headers):
                        await asyncio.sleep(_wait(attempt, e.retry_after))
                        continue
                    failed(str(e), attempt + 1)
                    raise
                posting = False
                paid(data)
                if data.get("error"):
                    # a 200 whose body is the provider's error, not a choice: named by its own code and
                    # retried only when that code is transient, never because its prose says timeout
                    err = (
                        data["error"]
                        if isinstance(data["error"], dict)
                        else {"message": data["error"]}
                    )
                    error = without(_told_of(err), hidden)
                    if attempt < self.retries and _transient(f"HTTP {err.get('code')}", headers):
                        await asyncio.sleep(_wait(attempt, _retry_after(headers)))
                        continue
                    failed(error, attempt + 1)
                    code = str(err.get("code"))  # a number, or its digits as a text
                    raise self._error(error, status=int(code) if code.isdecimal() else None)
                said = self._said(data)
                if said.fault:
                    said = replace(said, fault=without(said.fault, hidden))
                if said.fault and not said.again:
                    failed(said.fault, attempt + 1, said.message)
                    raise self._error(said.fault, declined=said.declined)
                text = said.text
                if self.tools and said.calls:
                    # tools were offered, and the answer is its text then its calls in order, each
                    # written as the LNDL of the same command (lionagi ADR-0157 D3)
                    text = native_calls_text(text, said.calls, self._names)
                elif said.calls:
                    # No tools were offered, so the model wrote a part of its turn in its native tool-call
                    # format and the provider parsed it out of the content. That part is put back as the
                    # text the model wrote, after the text that stayed (ADR-0151/C4): the tag text sits in
                    # the call's name (40 of 952 Mini-50 turns came this way; as a JSON dump 21 of them
                    # were unreadable)
                    calls = tool_calls_text(said.calls)
                    text = f"{text}\n{calls}" if text.strip() else calls
                if said.fault is None and (text or said.finish == "length"):
                    break
                if said.fault is None and said.finished:
                    # a finished answer with nothing in it: the provider billed 80 to 220 output tokens
                    # and returned content, reasoning and refusal all null (about 1 call in 100 with
                    # thinking off, mostly the second turn). There is nothing to read, so sample again;
                    # if it stays empty the loop is told a blank turn came back and goes on
                    if attempt < self.retries:
                        await asyncio.sleep(1.0)
                        continue
                    break
                # an errored choice, or one broken off: the provider's fault, not the model's turn
                if attempt < self.retries:
                    await asyncio.sleep(_wait(attempt, _retry_after(headers)))
                    continue
                came = "no whole" if text.strip() else "empty"
                why = said.fault or f"finish_reason={said.finish}"
                error = f"{came} answer after {attempt + 1} attempts, {without(why, hidden)}"
                failed(error, attempt + 1, said.message)
                raise self._error(error)
            envelope = {
                **through(said.kept, hidden),
                "finish_reason": through(said.finish, hidden),
                "native_finish_reason": through(said.native_finish, hidden),
                "attempts": attempt + 1,
                "duration_api_ms": int((time.monotonic() - t0) * 1000),  # retries and backoff too
                **self._bill(spent, spent[-1]),
                "limits": _limits(headers),
            }
            if said.calls:
                envelope["tool_calls"] = said.calls
            if not text.strip():
                # nothing readable came back: keep the whole message, so the turn can be diagnosed
                # from the record instead of reproduced (12 of 1022 Mini-50 turns came back blank
                # with 37 to 140 output tokens and no finish reason, and nothing said what they were)
                envelope["message"] = said.message
            if account is not None:
                envelope["account"] = account
            if len(spent) > 1:
                envelope["attempt_usage"] = spent
            # the prompt the answering attempt sent; the envelope's usage sums every attempt for the bill
            self._input_scale = _calibrated(self._input_scale, counted, said.prompt)
            # the provider's own markup around a tag is rewritten to the tag before the runtime reads it
            reply = Reply(
                normalize(text),
                prompt_tokens=said.prompt,
                cost=envelope["total_cost_usd"],
                limited=said.finish == "length",
            )
            if parts is not None:
                # an attempt of which nothing has come yet is one too
                parts.add(AnswerPart("", sent))
                parts.end(reply)
        except CancelledError:
            if posting:
                spent.append({})
            failed(_why(limit, self.deadline), sent)
            raise
        except BackendError:
            raise
        except Exception as e:
            # anything else still lands a failed envelope; the error names the class only,
            # since its text may carry what the provider sent, and a request out when it was raised
            # may have been billed
            if posting:
                spent.append({})
            unread = f"the response could not be read: {type(e).__name__}"
            failed(unread, sent)
        else:
            self.calls.append(envelope)
            return reply
        raise self._error(unread)  # past the handler, with no context

    def _bill_failure(
        self,
        spent: list[dict],
        error: str,
        attempts: int,
        t0: float,
        headers: dict | None = None,
        account: str | None = None,
        message: Any = None,
    ) -> None:
        """Every call that ends in an error lands on `calls` as a failed envelope carrying what was
        observed: the attempts the provider billed, or may have billed (a blank answer,
        then the transport failing); none when it was refused before any, here or by the provider, whose
        cost is a complete zero. `message` is what the provider sent that is no whole answer."""
        self.calls.append(
            {
                "error": error,
                "attempts": attempts,
                "duration_api_ms": int((time.monotonic() - t0) * 1000),
                **self._bill(spent, {}),
                "limits": _limits(headers or {}),
                "attempt_usage": spent,
                # the account as the provider named it, checked again: a name outside the label form
                # is recorded nowhere
                **({"account": account} if named(account) else {}),
                **({"message": message} if message else {}),
            }
        )


def _said_in(parts: Parts, attempt: int) -> Callable[[str], None]:
    return lambda text: parts.add(AnswerPart(text, attempt))


# tokens; a count past this is no attempt's, and reads as unknown
_COUNT_MAX = 10**9


def _table(value: object) -> dict:
    """A table of what an answer used, or an empty one where it is none: an answer is not refused for the
    way its bill is written."""
    return value if isinstance(value, dict) else {}


def _n(u: object, key: str) -> int | None:
    """A count as the provider reported it; None when it is absent, not a count or past any attempt's
    (`_COUNT_MAX`): an unknown is never read as zero."""
    v = _table(u).get(key)
    return v if isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= _COUNT_MAX else None


def _told_of(error: object) -> str:
    """What an error says that came in the body of an answer."""
    err = error if isinstance(error, dict) else {"message": error}
    told = f"error {err.get('code')}: {err.get('message')}"
    return f"{told} {json.dumps(err['metadata'])}" if err.get("metadata") else told


def _transient(message: str, headers: dict) -> bool:
    """Whether the same request may succeed later: as the provider says itself, where it does."""
    if (said := headers.get("x-should-retry")) in ("true", "false"):
        return said == "true"
    if message.startswith("HTTP 402"):
        return "retry-after" in headers  # the credit is held by other requests, and not used up
    return message.startswith(("HTTP 408", "HTTP 409", "HTTP 429", "HTTP 5", "request failed"))


# the names every protocol takes for a tool: the chat-completions one is the narrowest
_TOOL_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")


def _offer(specs: tuple[Spec, ...]) -> tuple[list[dict], dict[str, str]]:
    """Each spec as a tool, derived from the spec alone, and the map from the name each is offered under
    back to its command. A command's dots, which the protocols do not take in a name, are offered as
    `__`; two specs offered under one name are refused, as is a name a protocol would refuse and a
    command outside the form the parser reads, so every call the provider makes to an offered tool is
    written back as its command."""
    tools: list[dict] = []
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
        told = {"description": schema["description"]} if schema.get("description") else {}
        tools.append({"name": offered, **told, "parameters": schema})
    return tools, names
