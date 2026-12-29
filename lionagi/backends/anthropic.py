"""The Messages endpoint as a chat-completion backend (lion1 ADR-0028): the view in as the provider's own
shape, text out, the prompt cache placed by the backend.

The head rides as `system`, one text block with a breakpoint. Every other message is one text block
under `user` or `assistant`, a notification as `user`. Two more breakpoints: the previous call's tail,
while the view still holds it (the provider looks back twenty blocks for an entry, and a turn with many
results adds more than that), and the current tail. One TTL per backend, on every breakpoint.

The key comes from the backend's credential provider, asked once per call, by default
`ANTHROPIC_API_KEY` in the environment (ADR-0157 D5). It rides the request header only: never an envelope,
an error or a log, and everything the provider sends back is scrubbed of it. Cost is computed from `PRICES`,
dated below, per request at the request's tier; a served model the table lacks has no cost.
"""

from __future__ import annotations

import asyncio
import http.client
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from asyncio import CancelledError  # by name: tests stand in for the module's `asyncio`
from asyncio import timeout as _bounded
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import ClassVar

from lionagi.runtime.actor import Message, Reply
from lionagi.runtime.record import Image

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
from .markup import normalize, tool_calls_text

__all__ = (
    "URL",
    "PRICES",
    "PRICES_DATED",
    "AnthropicError",
    "priced",
    "Anthropic",
)

URL = "https://api.anthropic.com/v1/messages"
VERSION = "2023-06-01"
ENV = "ANTHROPIC_API_KEY"  # the variable the default credential provider reads
TTLS = ("5m", "1h")
_EMPTY = "[empty]"  # a text block must hold text; an empty entry is sent as this
_STOP = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "max_tokens": "length",
    "tool_use": "tool_calls",
}
_COUNT_MAX = 10**9  # tokens; a count past this is no attempt's, and reads as unknown

PRICES_DATED = "2026-10-09"
# dollars per million tokens: base input, 5m write, 1h write, cache read, output; keyed by the served
# model, as the response names it. A tier is (prompt tokens the band ends at, prices); None ends nowhere
PRICES: dict[str, tuple[tuple[int | None, tuple[float, float, float, float, float]], ...]] = {
    "claude-haiku-5-5": (
        (100_000, (0.10, 0.125, 0.20, 0.01, 0.50)),
        (None, (0.50, 0.625, 1.00, 0.05, 2.50)),
    ),
    "claude-haiku-4-5": ((None, (1.00, 1.25, 2.00, 0.10, 5.00)),),
    "claude-sonnet-5-5": ((None, (2.00, 2.50, 4.00, 0.10, 10.00)),),
    "claude-sonnet-5": ((None, (2.00, 2.50, 4.00, 0.20, 10.00)),),
    "claude-opus-5-5": ((None, (4.00, 5.00, 8.00, 0.20, 20.00)),),
    "claude-opus-5": ((None, (5.00, 6.25, 10.00, 0.50, 25.00)),),
}


class AnthropicError(RuntimeError):
    def __init__(
        self,
        message: str,
        status: int | None = None,
        retry_after: float | None = None,
        headers: dict | None = None,
        over_ceiling: bool = False,
    ) -> None:
        super().__init__(message)
        self.over_ceiling = over_ceiling  # not sent: its input is over the model's input ceiling
        self.status = status
        self.retry_after = retry_after
        self.headers = (
            headers or {}
        )  # the refusing response's, so its limits and request id are kept


def priced(model: str) -> bool:
    """Whether `PRICES` prices the model, so a budgeted account can refuse one it cannot (lion1 ADR-0028/C4)."""
    return model in PRICES


@dataclass
class Anthropic:
    images: ClassVar[bool] = True  # a message's images are sent (lionagi ADR-0158 D7)

    model: str
    timeout: float = 300.0
    # a turn is a whole program, sized as the router's is (lion1 ADR-0009/D1)
    max_tokens: int = 32768
    temperature: float | None = None
    stop: list[str] | None = (
        None  # sequences that end the completion; the text before them is the answer
    )
    # the model's thinking effort (low, medium, high), fixed for the run; None sends no thinking setting
    # and the model decides. The current models take adaptive thinking under an effort; a budget in
    # tokens is refused (measured 2026-10-09: `thinking.type.enabled` is a 400 on all three)
    effort: str | None = None
    # the cache life on every breakpoint: 5m, or 1h for calls spaced past five minutes. None marks none,
    # so nothing is written to the provider's cache
    ttl: str | None = "5m"
    retries: int = (
        4  # on a transient failure (429, 5xx, a transport failure, an empty answer), with backoff
    )
    # asked for the key once per call (ADR-0157 D5); the account it names rides the call's envelope
    credentials: CredentialProvider = field(default_factory=lambda: Environment(ENV))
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
    _tail: str | None = field(
        default=None, init=False, repr=False
    )  # the previous call's tail, by entry name
    # the provider's count per token the input estimate counted, raised as calls report it
    _input_scale: float = field(default=1.0, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        _ceiling(self.max_input_tokens)
        _deadline(self.deadline)
        _retries(self.retries)
        if self.ttl is not None and self.ttl not in TTLS:
            raise ValueError(f"ttl is one of {', '.join(TTLS)}, or None, not {self.ttl!r}")
        if self.extra is not None:
            written = {"model", "max_tokens", "messages", "system", "temperature", "stop_sequences"}
            # the two an effort is written as, which are the caller's to give when there is none
            effort = set() if self.effort is None else {"thinking", "output_config"}
            _extra(self.extra, written | effort)

    def body(self, messages: list[Message]) -> dict:
        """The request for the view: the head as `system` with a breakpoint, the rest as text blocks, the
        previous call's tail pinned when the view still holds it, the tail marked. Three breakpoints at
        most, one TTL on all of them (lion1 ADR-0028/C1)."""
        head = messages[0] if messages and messages[0].role == "system" else None
        rest = messages[1:] if head is not None else list(messages)
        if not rest:
            raise AnthropicError(
                "the view has no message after the head; the endpoint takes at least one"
            )
        mark = None if self.ttl is None else {"type": "ephemeral", "ttl": self.ttl}
        out: list[dict] = []
        pinned = False
        for i, m in enumerate(rest):
            blocks = [_part(p) for p in m.parts or (m.content if m.content.strip() else _EMPTY,)]
            last = i == len(rest) - 1
            if mark and (
                last
                or (not pinned and not m.folded and m.name is not None and m.name == self._tail)
            ):
                blocks[-1]["cache_control"] = dict(mark)
                pinned = pinned or not last
            # only the head is system; a notification mid-conversation goes as user (lion1 ADR-0009/C1)
            out.append(
                {"role": "assistant" if m.role == "assistant" else "user", "content": blocks}
            )
        body: dict = {"model": self.model, "max_tokens": self.max_tokens, "messages": out}
        if head is not None:
            text = {"type": "text", "text": head.content}
            body["system"] = [{**text, "cache_control": dict(mark)} if mark else text]
        if self.temperature is not None:
            body["temperature"] = self.temperature
        if self.stop:
            body["stop_sequences"] = self.stop
        if self.effort is not None:
            body["thinking"] = {"type": "adaptive"}
            body["output_config"] = {"effort": self.effort}
        return body | (self.extra or {})

    async def __call__(self, messages: list[Message]) -> str:
        # cut at the deadline, the call's own cancellation lands its envelope, naming the deadline
        try:
            async with _bounded(self.deadline) as limit:
                return await self._call(messages, limit)
        except TimeoutError:
            if self.deadline is None or not limit.expired():
                raise
        raise AnthropicError(_past(self.deadline))  # past the handler, with no context (S32)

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
                    raise AnthropicError(str(e)) from None
                if over := estimate > self.max_input_tokens:
                    raise AnthropicError(
                        _over_ceiling(estimate, self.max_input_tokens, self._input_scale)
                    )
            got = await ask(self.credentials)
            if not _KEY.fullmatch(got.value):
                raise CredentialError(f"{got.source} is not {_KEY_FORM}")
            key, account = got.value, got.account
            payload = json.dumps(body).encode()
        except CancelledError:
            # cancelled while the provider was asked: nothing was sent, and the envelope says so
            self._bill_failure([], _why(limit, self.deadline), 0, t0, {})
            raise
        except Exception as e:
            # refused here, nothing sent: the envelope says so, with a known zero (lion1 ADR-0028/C2), and the
            # tail stays where the last request left it
            unsent = (
                str(e)
                if isinstance(e, (AnthropicError, CredentialError))
                else f"the request could not be built: {type(e).__name__}"
            )
            self._bill_failure([], unsent, 0, t0, {}, account)
        else:
            unsent = None
        if unsent is not None:
            # past the handler, with no context (lion1 ADR-0009 S32)
            raise AnthropicError(unsent, over_ceiling=over)
        tail = messages[-1].name
        # every response's usage with its served model, so a retried attempt's bill is not lost
        spent: list[dict] = []
        headers: dict = {}
        # the worker's record of the requests, under one lock: `sent` counts those it took up, refusals
        # included, and `landed` holds the last one's answer or error once it has one. A cancellation
        # closes the record and reads it in one step, so no request leaves after the count is taken
        lock = threading.Lock()
        closed = False
        sent = 0
        landed: tuple[dict, dict] | AnthropicError | None = None
        handled = 0  # the requests whose outcome the loop took in

        heard: dict = {}  # the headers of the request out, once the worker has read them
        allowed = self.timeout  # the next request's transport timeout, within the call's deadline
        by = None  # the call's deadline on the worker's clock (`_sends_by`), or None

        def hear(h: dict) -> None:
            nonlocal heard
            with lock:
                heard = h

        def dispatch() -> tuple[dict, dict] | None:
            nonlocal sent, landed, heard
            with lock:
                if closed:
                    return None  # the call ended while this waited for a worker: nothing goes out
                if by is not None and time.monotonic() >= by:
                    # its deadline passed while this waited for a worker: nothing goes out, and the
                    # loop, which reads None as that, ends the call (lionagi ADR-0029 D2)
                    return None
                landed = None
                heard = {}
                sent += 1
            try:
                answer = _post(payload, allowed, key, heard=hear)
            except AnthropicError as e:
                with lock:
                    landed = e
                raise
            with lock:
                landed = answer
            return answer

        def overtaken() -> int:
            # the call ends while a request is out: the worker's record decides what it billed, and the
            # provider may hold the prefix. The requests sent, read as the record closes
            nonlocal closed, headers
            with lock:
                closed = True
                count, outcome, seen = sent, landed, heard
            if count == handled:
                return count
            self._tail = tail
            if isinstance(outcome, tuple):
                spent.append(self._spend(outcome[0]))  # answered, then overtaken: its bill is known
                headers = outcome[1]
            elif isinstance(outcome, AnthropicError) and not str(outcome).startswith(
                "request failed"
            ):
                headers = outcome.headers or headers  # refused by the provider: nothing billed
            else:
                spent.append({})  # still out, or lost in transport: billed or not is unknown
                headers = seen or headers  # its response's, when the worker had read them
            return count

        try:
            for attempt in range(self.retries + 1):
                if _passed(limit):
                    # the deadline is due and its timer has not had a turn, held back by work on the
                    # loop thread (a key answered there, the body serialized): checked with nothing
                    # between it and the dispatch, so no request goes out past it (lionagi ADR-0029 D2)
                    self._bill_failure(spent, _past(self.deadline), sent, t0, headers, account)
                    raise AnthropicError(_past(self.deadline))
                try:
                    allowed = _left(limit, self.timeout)
                    by = _sends_by(limit)
                    answer = await asyncio.to_thread(dispatch)
                except AnthropicError as e:
                    handled = sent
                    headers = e.headers or headers
                    self._tail = tail  # sent: the provider may hold the prefix whatever came back
                    if str(e).startswith("request failed"):
                        # it went out and no readable answer came back: billed or not is unknown
                        spent.append({})
                    if attempt < self.retries and _transient(str(e)):
                        await asyncio.sleep(_wait(attempt, e.retry_after))
                        continue
                    self._bill_failure(spent, str(e), attempt + 1, t0, headers, account)
                    raise
                if answer is None:
                    # the deadline passed while the request waited for a worker: it was not sent
                    self._bill_failure(spent, _past(self.deadline), sent, t0, headers, account)
                    raise AnthropicError(_past(self.deadline))
                data, headers = answer
                handled = sent
                self._tail = tail
                spent.append(self._spend(data))
                content = data.get("content") or []
                texts = [b.get("text") or "" for b in content if b.get("type") == "text"]
                uses = [b for b in content if b.get("type") == "tool_use"]
                text = "\n".join(texts)
                stop = data.get("stop_reason")
                if not text.strip() and uses:
                    # no tools were offered, so a tool_use block is the model's turn in its native shape:
                    # handed back as the text it wrote, as the router does (ADR-0151/C4)
                    text = tool_calls_text(
                        [
                            {
                                "id": u.get("id"),
                                "function": {"name": u.get("name"), "arguments": u.get("input")},
                            }
                            for u in uses
                        ]
                    )
                if text or stop == "max_tokens":
                    break
                # a finished answer with nothing in it: sampled again, then handed over blank
                if attempt < self.retries:
                    await asyncio.sleep(1.0)
                    continue
                break
            envelope = {k: v for k, v in data.items() if k not in ("content", "usage")}
            envelope["finish_reason"] = _STOP.get(stop, stop)
            envelope["native_finish_reason"] = stop
            if uses:
                envelope["tool_calls"] = uses
            if not text.strip():
                # nothing readable came back: keep the content, so the turn can be diagnosed from the
                # record, less its thinking blocks, which are not kept (D1)
                envelope["message"] = [
                    b for b in content if b.get("type") not in ("thinking", "redacted_thinking")
                ]
            envelope["attempts"] = attempt + 1
            envelope["duration_api_ms"] = int(
                (time.monotonic() - t0) * 1000
            )  # retries and backoff included
            envelope["usage"] = _usage(spent)
            envelope["usage_complete"] = _counted(spent)
            envelope["total_cost_usd"] = _cost(spent)
            envelope["cost_complete"] = _complete(spent)
            envelope["tier"] = _tier(spent[-1])
            envelope["limits"] = _limits(headers)
            if account is not None:
                envelope["account"] = account
            if len(spent) > 1:
                envelope["attempt_usage"] = spent
            refused = None
            if text.strip() and texts and any(t.strip() for t in texts) and uses:
                # the model's turn in both channels: read by halves, either could run without the other,
                # so none of it runs and the model is told (ADR-0151/C4); the envelope keeps the calls
                refused = (
                    "the turn came back in two channels, as text and as a native tool call, and nothing in "
                    "it was executed: write the whole turn as text, the tags included; this conversation "
                    "has no tool-call API"
                )
            prompt = _prompt(spent[-1])
            self._input_scale = _calibrated(self._input_scale, counted, prompt)
            reply = Reply(
                normalize(text),
                prompt_tokens=prompt,
                cost=envelope["total_cost_usd"],
                refused=refused,
                limited=envelope["finish_reason"] == "length",
            )
        except CancelledError:
            self._bill_failure(spent, _why(limit, self.deadline), overtaken(), t0, headers, account)
            raise
        except AnthropicError:
            raise
        except Exception as e:
            # anything else past the preflight still lands a failed envelope (lion1 ADR-0009/C5); the error names
            # the class only, since its text may carry what the provider sent
            error = f"the response could not be read: {type(e).__name__}"
            self._bill_failure(spent, error, overtaken(), t0, headers, account)
        else:
            self.calls.append(envelope)
            return reply
        raise AnthropicError(error)  # past the handler, with no context (lion1 ADR-0009 S32)

    def _spend(self, data: dict) -> dict:
        # the request's TTL beside the usage: every breakpoint carried it, so a write the response does not
        # split is still priced at it (lion1 ADR-0028/C2)
        return {**(data.get("usage") or {}), "model": data.get("model"), "ttl": self.ttl}

    def _bill_failure(
        self,
        spent: list[dict],
        error: str,
        attempts: int,
        t0: float,
        headers: dict,
        account: str | None = None,
    ) -> None:
        """Every call that ends in an error lands on `calls` as a failed envelope carrying what was
        observed (lion1 ADR-0009/C5): the attempts the provider billed, or may have billed; none when it was
        refused before any, here or by the provider, whose cost is a complete zero. The last response's
        limits and request id ride it, a refusal's included."""
        self.calls.append(
            {
                "error": error,
                "attempts": attempts,
                "duration_api_ms": int((time.monotonic() - t0) * 1000),
                "usage": _usage(spent),
                "usage_complete": _counted(spent),
                "total_cost_usd": _cost(spent) if spent else 0.0,
                "cost_complete": _complete(spent),
                "limits": _limits(headers),
                "attempt_usage": spent,
                # the account as the provider named it, checked again: a name outside the label form
                # is recorded nowhere
                **({"account": account} if named(account) else {}),
            }
        )


COUNTS = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens")


def _part(part: str | Image) -> dict:
    """One block of a message. The protocol has no detail for an image, so an `Image`'s is not sent."""
    if isinstance(part, str):
        return {"type": "text", "text": part}
    if part.data is None:
        return {"type": "image", "source": {"type": "url", "url": part.url}}
    media, data = part.data
    return {"type": "image", "source": {"type": "base64", "media_type": media, "data": data}}


def _n(u: dict, key: str) -> int | None:
    """A count as the provider reported it; None when it is absent, not a count or past any attempt's
    (`_COUNT_MAX`): an unknown is never read as zero."""
    v = u.get(key) if isinstance(u, dict) else None
    return v if isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= _COUNT_MAX else None


def _split(u: dict) -> tuple[int | None, int | None]:
    """Cache writes by TTL as the response split them; unknown when it did not."""
    cc = u.get("cache_creation") or {}
    return _n(cc, "ephemeral_5m_input_tokens"), _n(cc, "ephemeral_1h_input_tokens")


def _sum(spent: list[dict], read) -> int | None:
    """Summed over the attempts that reported the figure; None when none did."""
    known = [v for v in (read(s) for s in spent) if v is not None]
    return sum(known) if known else None


def _add(*counts: int | None) -> int | None:
    return sum(counts) if all(c is not None for c in counts) else None  # type: ignore[arg-type]


def _prompt(u: dict) -> int | None:
    """The prompt count: fresh input, cache read and cache write together (lion1 ADR-0009/C2); None when any
    of the three is unknown or they sum to zero, since no request is sent with an empty prompt and a
    non-positive figure anchors nothing."""
    p = _add(
        _n(u, "input_tokens"),
        _n(u, "cache_read_input_tokens"),
        _n(u, "cache_creation_input_tokens"),
    )
    return p or None


def _usage(spent: list[dict]) -> dict:
    """Summed over the attempts that reported each figure, in the shape the router and the CLI report,
    so the bench reads all alike; a figure no attempt reported is None. The cache write split beside it,
    None when no response split it."""
    inp, read, write, out = (_sum(spent, lambda s, k=k: _n(s, k)) for k in COUNTS)
    w5 = _sum(spent, lambda s: _split(s)[0])
    w1h = _sum(spent, lambda s: _split(s)[1])
    thinking = _sum(spent, lambda s: _n(s.get("output_tokens_details") or {}, "thinking_tokens"))
    return {
        "prompt_tokens": _add(inp, read, write) or None,
        "completion_tokens": out,
        "input_tokens": inp,
        "cache_read_input_tokens": read,
        "cache_creation_input_tokens": write,
        "cache_creation": {"ephemeral_5m_input_tokens": w5, "ephemeral_1h_input_tokens": w1h},
        "output_tokens": out,
        "reasoning_output_tokens": thinking,
    }


def _counted(spent: list[dict]) -> bool:
    """Whether every attempt reported all four counts and a prompt (`_prompt`), so the usage above is the
    whole."""
    return all(_n(s, k) is not None for s in spent for k in COUNTS) and all(
        _prompt(s) for s in spent
    )


def _prices(u: dict) -> tuple[float, float, float, float, float] | None:
    tiers = PRICES.get(str(u.get("model") or ""))
    if not tiers:
        return None
    prompt = _prompt(u)
    if prompt is None:
        return None
    for end, prices in tiers:
        if end is None or prompt <= end:
            return prices
    return None


def _tier(u: dict) -> str | None:
    """Which price band the attempt fell in, for a model priced by prompt length; None for the rest."""
    tiers = PRICES.get(str(u.get("model") or ""))
    if not tiers or len(tiers) == 1:
        return None
    prompt = _prompt(u)
    if prompt is None:
        return None
    for end, _ in tiers:
        if end is None:
            return f"over {tiers[-2][0]}"
        if prompt <= end:
            return f"up to {end}"
    return None


def _attempt_cost(u: dict) -> float | None:
    """What one attempt cost at the served model's prices and its tier; None when the table lacks the
    model or any of the four counts is unknown. A write the response did not split at all is priced at
    the request's one TTL, which every breakpoint carried (lion1 ADR-0028/C1, C2)."""
    counts = [_n(u, k) for k in COUNTS]
    prices = _prices(u)
    if prices is None or any(c is None for c in counts):
        return None
    inp, read, write, out = counts
    base, p5, p1h, p_read, p_out = prices
    if "cache_creation" not in u:
        if write and u.get("ttl") not in TTLS:
            return None
        w5, w1h = (0, write) if u.get("ttl") == "1h" else (write, 0)
    else:
        # a split the response carries is read as it is: half of one, one not a count, or one not
        # summing to the write it splits certifies nothing, and the bill stays open
        w5, w1h = _split(u)
        if w5 is None or w1h is None or w5 + w1h != write:
            return None
    return (inp * base + w5 * p5 + w1h * p1h + read * p_read + out * p_out) / 1_000_000  # type: ignore[operator]


def _cost(spent: list[dict]) -> float | None:
    """The known subtotal; `_complete` says whether every attempt is in it."""
    costs = [c for c in (_attempt_cost(s) for s in spent) if c is not None]
    return sum(costs) if costs else None


def _complete(spent: list[dict]) -> bool:
    return all(_attempt_cost(s) is not None for s in spent)


def _limits(headers: dict) -> dict:
    """The rate-limit headers of the answering response, and its request id."""
    return {
        k: v
        for k, v in headers.items()
        if k.startswith("anthropic-ratelimit-") or k == "request-id"
    }


def _transient(message: str) -> bool:
    return message.startswith(("HTTP 429", "HTTP 5", "request failed"))


def _post(
    payload: bytes, timeout: float, key: str, heard: Callable[[dict], None] | None = None
) -> tuple[dict, dict]:
    """One request under the key; the parsed body and the response headers, lowercased. Everything the
    provider sent back, the body, the headers and the text of any error, is redacted of the key before
    it leaves here; a body that needed it says so (`key_redacted`). `heard` takes the headers as soon as
    they are read, so a call that ends while the body is still coming names its response."""
    windows = _windows(key)
    req = urllib.request.Request(  # noqa: S310 - the URL is the module constant, https
        URL,
        data=payload,
        headers={
            "x-api-key": key,
            "anthropic-version": VERSION,
            "content-type": "application/json",
        },
        method="POST",
    )
    headers: dict = {}
    # a header's name is case-insensitive and kept lowered, so it is matched in any case in one pass:
    # a hop may hand the key in it case-folded, and lowering only after redacting would let it through
    folded = {w: frozenset(f.lower() for f in fs) for w, fs in windows.items()}

    def read(items) -> dict:
        return {
            _redact(k.lower(), key.lower(), folded): _redact(str(v), key, windows) for k, v in items
        }

    ends = time.monotonic() + timeout  # the whole request, body included, within its timeout
    try:
        with _transport._open(req, timeout=timeout) as resp:
            # the headers first: a body cut mid-read still names its response on the failed envelope
            headers = read(resp.headers.items())
            if heard is not None:
                heard(headers)
            raw = _transport._read_by(resp, ends, timeout).decode(errors="replace")
    except urllib.error.HTTPError as e:
        # the status and headers first: a refusal whose body is cut mid-read is still that refusal
        headers = read(e.headers.items())
        if heard is not None:
            heard(headers)
        try:
            # redacted whole, then cut: cut first, an echo across the 500th character kept its start
            detail = _redact(
                _transport._read_by(e, ends, timeout).decode(errors="replace"), key, windows
            )[:500]
        except (http.client.HTTPException, OSError) as cut:
            detail = f"(the body could not be read: {type(cut).__name__})"
        finally:
            e.close()
        failed = AnthropicError(
            f"HTTP {e.code}: {detail}",
            status=e.code,
            retry_after=_retry_after(headers),
            headers=headers,
        )
    except urllib.error.URLError as e:
        # the transport's text can carry a proxy's or a server's line: redacted like a body
        failed = AnthropicError(f"request failed: {_redact(str(e.reason), key, windows)}")
    except (http.client.HTTPException, OSError) as e:
        # a response cut mid-body or a socket that reset: transient, retried like a 503
        failed = AnthropicError(
            f"request failed: {type(e).__name__}: {_redact(str(e), key, windows)}", headers=headers
        )
    else:
        failed = None
    if failed is not None:
        # raised past the handler, so the error keeps no context: the exception it replaces, whose text
        # or body the provider wrote, is unredacted (lion1 ADR-0009 S32)
        raise failed
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        data = None  # not JSON, an integer past the parser's digit limit, or nested past its depth
    if _readable(data):
        try:
            data, redacted = _scrubbed(data, key, windows)
        except RecursionError:
            data = None
        else:
            if redacted:
                data["key_redacted"] = True
            return data, headers
    # an answer nothing can read: transient like a cut body, and the billed attempts before it stay; its
    # headers are kept, so the failed envelope names this response, not an earlier one
    raise AnthropicError(
        f"request failed: unreadable response body: {_redact(raw, key, windows)[:500]}",
        headers=headers,
    )


def _readable(data: object) -> bool:
    """Whether the body is a message in the shape the backend reads: content a list of blocks, each text
    block's text a string, usage, when present, a table (a usage of 0 is refused though the reader
    would take it as none), the stop reason text; a 200 in another shape, or without content, is a
    failed attempt, not an exception and not a blank answer."""
    if not isinstance(data, dict):
        return False
    content, usage = data.get("content"), data.get("usage")
    return (
        isinstance(content, list)
        and all(
            isinstance(b, dict) and (b.get("type") != "text" or isinstance(b.get("text"), str))
            for b in content
        )
        and (usage is None or isinstance(usage, dict))
        and isinstance(data.get("stop_reason"), str | None)
    )
