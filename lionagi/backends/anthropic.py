"""The Messages endpoint as a chat-completion backend (lionagi ADR-0157 D9): the view in as the provider's own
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

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from itertools import groupby
from typing import ClassVar

from lionagi.runtime.actor import Message
from lionagi.runtime.record import Image

from . import _transport
from ._call import BackendError, HTTPBackend, Said, _n, _table
from ._headers import WRITTEN
from ._transport import _endpoint, _extra, _retry_after, _Stream
from .credentials import CredentialProvider, Environment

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
    "model_context_window_exceeded": "length",
    "server_timeout": "length",
    "tool_use": "tool_calls",
}
# the requests one answer may take, where the provider pauses the turn
_REQUESTS = 5
# the errors a stream names in words, as the HTTP status each has when it is the answer itself
_AS_STATUS = {
    "rate_limit_error": 429,
    "api_error": 500,
    "timeout_error": 504,
    "overloaded_error": 529,
}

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


class AnthropicError(BackendError):
    """A call of the Messages backend that came to no answer."""


def priced(model: str) -> bool:
    """Whether `PRICES` prices the model, so a budgeted account can refuse one it cannot."""
    return model in PRICES


@dataclass(kw_only=True)
class Anthropic(HTTPBackend):
    _error: ClassVar[type[BackendError]] = AnthropicError
    _path: ClassVar[str] = "/messages"
    _key_header: ClassVar[str] = "x-api-key"
    _written: ClassVar[frozenset[str]] = WRITTEN | {"anthropic-version"}

    # the model's thinking effort (low, medium, high), fixed for the run; None sends no thinking setting
    # and the model decides. The current models take adaptive thinking under an effort; a budget in
    # tokens is refused (measured 2026-10-09: `thinking.type.enabled` is a 400 on all three)
    effort: str | None = None
    # the cache life on every breakpoint: 5m, or 1h for calls spaced past five minutes. None marks none,
    # so nothing is written to the provider's cache
    ttl: str | None = "5m"
    credentials: CredentialProvider | None = Environment(ENV)
    url: str = URL
    # the previous call's tail, by entry name
    _tail: str | None = field(default=None, init=False, repr=False)

    def _check_protocol(self) -> None:
        if self.ttl is not None and self.ttl not in TTLS:
            raise ValueError(f"ttl is one of {', '.join(TTLS)}, or None, not {self.ttl!r}")

    def _check_extra(self, extra: object) -> None:
        written = {"model", "max_tokens", "messages", "system", "temperature", "stop_sequences"}
        # the two an effort is written as, which are the caller's to give when there is none
        effort = set() if self.effort is None else {"thinking", "output_config"}
        _extra(extra, written | effort)

    def body(self, messages: list[Message]) -> dict:
        """The request for the view: the head as `system` with a breakpoint, the rest as text blocks, the
        previous call's tail pinned when the view still holds it, the tail marked. Three breakpoints at
        most, one TTL on all of them."""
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
            # only the head is system; a notification mid-conversation goes as user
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
        if self._offered:
            # before the system text in the order the cache reads them, so a breakpoint there holds them too
            body["tools"] = [
                {
                    **{k: v for k, v in tool.items() if k != "parameters"},
                    "input_schema": tool["parameters"],
                }
                for tool in self._offered
            ]
        if self.effort is not None:
            body["thinking"] = {"type": "adaptive"}
            body["output_config"] = {"effort": self.effort}
        return body | (self.extra or {})

    async def _attempt(
        self,
        payload: bytes,
        key: str | None,
        messages: list[Message],
        heard: Callable[[dict], None],
        say: Callable[[str], None] | None,
        paid: Callable[[dict], None],
    ) -> dict:
        self._tail = messages[-1].name  # the provider may hold the prefix whatever comes back
        content: list[dict] = []
        for left in reversed(range(_REQUESTS)):
            stream = None if say is None else _Blocks(say, content)
            data = await _post(
                payload, self.timeout, key, heard, stream, url=self.url, given=self._given()
            )
            content += data.get("content") or []
            if data.get("stop_reason") != "pause_turn" or data.get("error") or not left:
                break
            paid(data)
            payload = _going_on(payload, data)
        return {**data, "content": content}

    def _spend(self, data: dict) -> dict:
        # the request's TTL beside the usage: every breakpoint carried it, so a write the response does not
        # split is still priced at it. `PRICES` are Anthropic's, so another server's bill is not known
        model = data.get("model") if self.url == URL else None
        return {**_table(data.get("usage")), "model": model, "ttl": self.ttl}

    def _said(self, data: dict) -> Said:
        content = data.get("content") or []
        stop = data.get("stop_reason")
        spent = self._spend(data)
        # the count holds what the provider's own tools brought, which the view does not
        ran = any(str(b.get("type")).endswith("_tool_result") for b in content)
        fault = None
        if stop == "refusal":  # the same model usually declines the same request again
            details = data.get("stop_details") or {}
            why = details.get("explanation") or details.get("category")
            fault = f"the model declined: {why}" if why else "the model declined"
        elif stop == "pause_turn":  # as often as it was carried on
            fault = f"the provider paused the answer {_REQUESTS} times, stop_reason=pause_turn"
        elif stop == "schema_enforcement_failed":
            fault = f"finish_reason={stop}"
        return Said(
            text=_text(content),
            calls=[
                {
                    "id": b.get("id"),
                    "type": "function",
                    "function": {"name": b.get("name"), "arguments": b.get("input")},
                }
                for b in content
                if b.get("type") == "tool_use"
            ],
            finish=_STOP.get(stop, stop),
            native_finish=stop,
            prompt=None if ran else _prompt(spent),
            kept={
                **{k: v for k, v in data.items() if k not in ("content", "usage")},
                "tier": _tier(spent),
            },
            # its thinking blocks are not kept (D1)
            message=[b for b in content if b.get("type") not in ("thinking", "redacted_thinking")],
            finished=True,
            fault=fault,
            again=stop not in ("refusal", "pause_turn"),
            declined=stop == "refusal",
        )

    def _bill(self, spent: list[dict], last: dict) -> dict:
        return {
            "usage": _usage(spent),
            "usage_complete": _counted(spent),
            "total_cost_usd": _cost(spent) if spent else 0.0,
            "cost_complete": _complete(spent),
        }

    def _told(self, headers: dict) -> dict:
        return {"limits": _limits(headers)}


def _going_on(payload: bytes, paused: dict) -> bytes:
    """The request that carries a paused turn on: what came of it as it came, and the container its files are in."""
    body = json.loads(payload)
    body["messages"].append({"role": "assistant", "content": paused["content"]})
    if container := paused.get("container"):
        body["container"] = container["id"]
    return json.dumps(body).encode()


def _text(content: list[dict]) -> str:
    """The text of an answer. Blocks of text that stand side by side are one text, which citations cut anywhere, and
    one that another block stands before is a line of its own."""
    runs = groupby(content, lambda b: b.get("type") == "text")
    said = ("".join(b.get("text") or "" for b in blocks) for texts, blocks in runs if texts)
    return "\n".join(filter(None, said))


class _Blocks(_Stream):
    """The events of a message, whose blocks come one after the other, and after those of `before`."""

    def __init__(self, say: Callable[[str], None], before: list[dict]) -> None:
        super().__init__(say)
        self._message: dict = {}
        self._usage: dict = {}
        self._blocks: dict[int, dict] = {}
        self._written: dict[int, list[str]] = {}  # the text of a block, or the JSON of its input
        # whether another block came since the last text, if there was one
        self._between: bool | None = before[-1]["type"] != "text" if _text(before) else None

    def add(self, event: dict) -> str:
        kind = event["type"]
        if kind == "message_start":
            self._message = {k: v for k, v in event["message"].items() if k != "usage"}
            self._usage = dict(_table(event["message"].get("usage")))
        elif kind == "content_block_start":
            block = self._blocks[event["index"]] = event["content_block"]
            if block["type"] == "text":
                self._written[event["index"]] = []
                return self._add(event["index"], block["text"])
            if self._between is not None:
                self._between = True
        elif kind == "content_block_delta":
            delta = event["delta"]
            if delta["type"] == "text_delta":
                return self._add(event["index"], delta["text"])
            if delta["type"] == "input_json_delta":
                self._written.setdefault(event["index"], []).append(delta["partial_json"])
            block = self._blocks[event["index"]]
            if delta["type"] in ("thinking_delta", "signature_delta"):
                name = delta["type"].removesuffix("_delta")
                block[name] = (block.get(name) or "") + delta[name]
            if delta["type"] == "citations_delta":
                block["citations"] = [*(block.get("citations") or ()), delta["citation"]]
        elif kind == "message_delta":
            self._message |= event["delta"]
            # the counts so far, those of the start among them
            self._usage |= {k: v for k, v in _table(event.get("usage")).items() if v is not None}
        elif kind == "message_stop":
            self.ended = True
        elif kind == "error":
            error = event["error"]
            code = _AS_STATUS.get(error["type"], error["type"])
            said = f"{error['type']}: {error.get('message')}"
            # the counts of an answer that broke off are not what it will be billed for
            self._message["error"], self._usage = {"code": code, "message": said}, {}
            self.ended = True
        return ""

    def _add(self, at: int, text: str) -> str:
        """`text` of the block `at`, as `_text` has it in the whole."""
        if not text:
            return ""
        self._written[at].append(text)
        line, self._between = "\n" if self._between else "", False
        return line + text

    def whole(self) -> dict:
        content = []
        for at, block in sorted(self._blocks.items()):
            written = "".join(self._written.get(at, ()))
            if block["type"] == "text":
                block = {**block, "text": written}
            elif written:
                try:
                    block = {**block, "input": json.loads(written)}
                except (ValueError, RecursionError):  # cut at the output limit: kept as written
                    block = {**block, "input": written}
            content.append(block)
        usage = {"usage": self._usage} if self._usage else {}
        return {**self._message, "content": content, **usage}


COUNTS = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens")


def _part(part: str | Image) -> dict:
    """One block of a message. The protocol has no detail for an image, so an `Image`'s is not sent."""
    if isinstance(part, str):
        return {"type": "text", "text": part}
    if part.data is None:
        return {"type": "image", "source": {"type": "url", "url": part.url}}
    media, data = part.data
    return {"type": "image", "source": {"type": "base64", "media_type": media, "data": data}}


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
    """The prompt count: fresh input, cache read and cache write together; None when any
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
    """Whether every attempt reported all four counts and a prompt (`_prompt`), and no count of its
    thinking that cannot be read, so the usage above is the whole."""
    return all(
        _n(s, "output_tokens") is not None and _prompt(s) and not _thought_unread(s) for s in spent
    )


def _thought_unread(u: dict) -> bool:
    part = u.get("output_tokens_details")
    if part is None or (isinstance(part, dict) and part.get("thinking_tokens") is None):
        return False  # it names none
    return _n(part, "thinking_tokens") is None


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
    the request's one TTL, which every breakpoint carried."""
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


async def _post(
    payload: bytes,
    timeout: float,
    key: str | None,
    heard: Callable[[dict], None] | None = None,
    stream: _Stream | None = None,
    *,
    url: str = URL,
    given: dict[str, str] | None = None,
) -> dict:
    """One request under the key, if there is one: the parsed body, redacted of the key. `heard` takes the
    response's headers, lowercased and redacted too, as soon as they are read."""
    _endpoint(url)
    sent = {"anthropic-version": VERSION, "content-type": "application/json"}
    if key:
        sent["x-api-key"] = key
    answer = await _transport._post(
        url,
        sent,
        payload,
        key,
        timeout,
        lambda data: data if _readable(data) else None,
        heard,
        stream,
        given,
    )
    if answer.data is None:
        raise AnthropicError(
            answer.error,
            status=answer.status,
            retry_after=_retry_after(answer.headers),
            headers=answer.headers,
        )
    return answer.data


def _readable(data: object) -> bool:
    """Whether the body is a message in the shape the backend reads: content a list of blocks, each text
    block's text a string, the stop reason text; a 200 in another shape, or without content, is a
    failed attempt, not an exception and not a blank answer."""
    if not isinstance(data, dict):
        return False
    content = data.get("content")
    return (
        isinstance(content, list)
        and all(
            isinstance(b, dict) and (b.get("type") != "text" or isinstance(b.get("text"), str))
            for b in content
        )
        and isinstance(data.get("stop_reason"), str | None)
    )
