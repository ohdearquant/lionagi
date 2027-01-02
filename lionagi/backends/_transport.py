"""What the HTTP backends share: the form a key takes, the redaction that keeps every readable copy
of it out of what the provider sends back, the one request they send, on connections kept between
requests, the reading of an answer that comes as a stream (ADR-0159 D12), and the wait before
a retry (lionagi ADR-0157 D5).
"""

from __future__ import annotations

import asyncio
import base64
import datetime
import email.utils
import ipaddress
import json
import math
import re
import urllib.parse
from collections.abc import Callable, Collection, Mapping
from contextlib import aclosing
from dataclasses import dataclass

import httpx

from lionagi.ln import _http
from lionagi.ln._tokens import count_tokens
from lionagi.runtime.record import IMAGE_TOKENS

from ._headers import merged, secrets, small, without

# what a header value takes: one line of printable ASCII, no space, and a length no key form approaches;
# at least the eight characters `_redact` matches by, so a shorter value cannot turn ordinary text into
# a match and every encoding of the whole key holds a window
_KEY = re.compile(r"[\x21-\x7e]{8,1024}")
_KEY_FORM = "one line of printable ASCII, 8 to 1024 characters, which the request header takes"
# the start every key of a provider's form shares, printed in its documentation: `sk-ant-api03-` here,
# `sk-or-v1-` for the router. It names the form, never a key, so a window wholly inside it is no match
_PUBLIC = re.compile(r"sk-(?:ant-[a-z]+[0-9]+|or-v[0-9]+)-")
_RETRY_AFTER_MAX = (
    120.0  # seconds; the longest one wait: a longer `Retry-After` or backoff waits this many
)


@dataclass(frozen=True)
class _Answer:
    """What one request came to: `data`, the parsed body, or `error`, what went wrong, with the status a
    refusal had. Every text in it is the provider's with the key redacted."""

    headers: dict[str, str]
    data: dict | None = None
    error: str | None = None
    status: int | None = None


class _Stream:
    """An answer that comes as events, put together as the body it would have been. A backend brings `add`,
    which takes the next event, gives the text it adds to the answer and sets `ended` at the one the answer
    ends with, and `whole`, the body. `say` is given the text as it comes, with the key taken out of it."""

    def __init__(self, say: Callable[[str], None]) -> None:
        self.say = say
        self.ended = False

    def add(self, event: dict) -> str:
        raise NotImplementedError

    def whole(self) -> dict:
        raise NotImplementedError


# what reading an event in another shape than the protocol's raises
_MISREAD = (ValueError, RecursionError, TypeError, AttributeError, KeyError, IndexError)


def _endpoint(url: object, *, anywhere: bool = False) -> None:
    """Refuses an endpoint that is not https, or plain http to a loopback address, or with `anywhere` to
    any. A URL carrying a user or a password is refused too: the key rides the header, never the address."""
    parts = urllib.parse.urlsplit(url) if isinstance(url, str) else None
    host = (parts.hostname or "") if parts else ""
    if parts and host and not (parts.username or parts.password):
        if parts.scheme == "https" or (parts.scheme == "http" and (anywhere or _loopback(host))):
            return
    # named without its user, password, query or fragment, where a refused address may carry a key
    shown = (
        urllib.parse.urlunsplit((parts.scheme, parts.netloc.rpartition("@")[2], parts.path, "", ""))
        if parts
        else type(url).__name__
    )
    taken = "http" if anywhere else "http to a loopback"
    raise ValueError(
        f"url is an https address, or {taken} address, with no user in it: not {shown!r}"
    )


def _in_the_clear(url: str) -> bool:
    """Whether what is sent to `url` can be read on its way: it is plain http to another machine."""
    parts = urllib.parse.urlsplit(url)
    return parts.scheme == "http" and not _loopback(parts.hostname or "")


def _loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


async def _post(
    url: str,
    headers: dict[str, str],
    payload: bytes,
    key: str | None,
    timeout: float,
    read: Callable[[object], dict | None],
    heard: Callable[[dict[str, str]], None] | None = None,
    stream: _Stream | None = None,
    given: Mapping[str, str] | None = None,
) -> _Answer:
    """One request, sent and answered within `timeout` as a whole. `read` gives the parsed body in the
    shape its backend reads, or None for one it cannot. Everything the provider sent back, the body, the
    headers and the text of any error, is redacted of the key before it leaves here; a body that needed
    it says so (`key_redacted`). `heard` takes the headers as soon as they are read, so a call cancelled
    while the body is still coming names its response. An error is returned and not raised, so none
    carries the exception it came from, whose text the provider wrote. `stream` reads an
    answer that comes as an event stream; one that comes whole all the same is read as without it. `given`
    are the program's own headers, sent where `headers` has none of the name; their values are taken out of
    the errors and of the response's headers, and not out of an answer, whose words they may be."""
    given = given or {}
    windows = _windows(key) if key else {}
    theirs = _hidden(given, key, windows)
    # a header's name is case-insensitive and kept lowered, so it is matched in any case in one pass:
    # a hop may hand the key in it case-folded, and lowering only after redacting would let it through
    folded = {w: frozenset(f.lower() for f in fs) for w, fs in windows.items()}

    def red(text: str) -> str:
        # with no key sent there is nothing of it to find; an empty key would match everywhere
        # the key goes first: a header's value may be a run of its characters, and would break it up
        return without(_redact(text, key, windows) if key else text, theirs)

    def unreadable(raw: str) -> _Answer:
        # an answer nothing can read: transient like a cut body, and the billed attempts before it stay
        return _Answer(got, error=f"request failed: unreadable response body: {red(raw)[:500]}")

    try:
        client = await _http.client()
    except httpx.ProxyError as e:
        return _Answer({}, error=str(e))
    got: dict[str, str] = {}
    status = None
    try:
        async with (
            asyncio.timeout(timeout),
            client.stream("POST", url, content=payload, headers=merged(given, headers)) as response,
        ):
            # the status and headers first: a refusal whose body is cut mid-read is still that refusal,
            # and an answer's cut body still names its response
            got = {
                _redact(k.lower(), key.lower(), folded) if key else k.lower(): red(v)
                for k, v in response.headers.multi_items()
            }
            if heard is not None:
                heard(got)
            if not response.is_success:
                status = response.status_code
            kind = response.headers.get("content-type", "").partition(";")[0].strip().lower()
            if stream is not None and status is None and kind == "text/event-stream":
                clean = _Cleaned(stream.say, key, windows) if key else None
                async with aclosing(_http.events(response.aiter_bytes())) as events:
                    async for event in events:
                        raw = event.decode(errors="replace")
                        if raw.strip() == "[DONE]":
                            stream.ended = True
                            continue
                        try:
                            said = stream.add(json.loads(raw))
                        except _MISREAD:
                            return unreadable(raw)
                        if said:
                            (clean.add if clean else stream.say)(said)
                if not stream.ended:
                    return _Answer(
                        got, error="request failed: the stream ended before the answer did"
                    )
                if clean:
                    clean.end()
                raw, body = "", stream.whole()
            else:
                raw, body = (await response.aread()).decode(errors="replace"), None
    except (httpx.HTTPError, httpx.InvalidURL, OSError) as e:
        if status is not None:
            detail = f"(the body could not be read: {type(e).__name__})"
            return _Answer(got, error=f"HTTP {status}: {detail}", status=status)
        # unreachable, out of time, reset or cut mid-body: transient, retried like a 503
        why = str(e)
        if isinstance(e, TimeoutError):
            why = f"the response did not arrive in full within {timeout:g} s"
        return _Answer(got, error=f"request failed: {type(e).__name__}: {red(why)}")
    if status is not None:
        # redacted whole, then cut: cut first, an echo across the 500th character kept its start
        return _Answer(got, error=f"HTTP {status}: {red(raw)[:500]}", status=status)
    try:
        data = read(json.loads(raw) if body is None else body)
        if data is not None:
            # the parser decodes an escape the text held, so a key written in escapes shows here
            data, redacted = _scrubbed(data, key, windows) if key else (data, False)
            return _Answer(got, {**data, "key_redacted": True} if redacted else data)
    except (ValueError, RecursionError):
        pass  # not JSON, an integer past the parser's digit limit, or nested past its depth
    return unreadable(raw)


def _windows(key: str) -> dict[int, frozenset[str]]:
    """Eight of the key's characters in a row, as each form a reader decodes prints them, keyed by the
    width that takes: the key as sent and percent-escaped where an escaper must, eight characters; hex
    in either case, sixteen; every byte percent-escaped, in either case, twenty-four, since a key of
    unreserved characters is its own escaped form and only an escaper that escapes everything changes
    it; base64, standard and URL-safe, from each of the three byte alignments a longer encoded text
    can start it at, eight: two full groups, six of the key's bytes, which any eight of them in a row
    hold whatever the alignment, and full groups only, so no neighbouring byte decides a character.
    A window wholly inside the key's public start (`_PUBLIC`) is left out, so an answer that names the
    form is not rewritten; every window holding a character past it stays, told apart by its place in
    the form and never by its text, so a run of the secret part spelling the same characters matches."""
    whole = _forms(key)
    public = _PUBLIC.match(key)
    # each form of the public start begins the same form of the key, every form here encoding byte by
    # byte and base64 in full groups, so a window ending past that form's length holds a character past
    # the start
    head = _forms(public.group()) if public else {w: [""] * len(fs) for w, fs in whole.items()}
    return {
        w: frozenset(
            f[j : j + w]
            for f, h in zip(fs, head[w], strict=True)
            for j in range(max(len(h) - w + 1, 0), len(f) - w + 1)
        )
        for w, fs in whole.items()
    }


def _forms(text: str) -> dict[int, list[str]]:
    raw = text.encode()
    forms: dict[int, list[str]] = {8: [text, urllib.parse.quote(text, safe="")], 16: [], 24: []}
    forms[16] += [raw.hex(), raw.hex().upper()]
    escaped = "".join(f"%{b:02X}" for b in raw)
    forms[24] += [escaped, escaped.lower()]
    for i in range(3):
        part = raw[i:]
        core = base64.b64encode(part[: len(part) // 3 * 3]).decode()
        forms[8] += [core, core.replace("+", "-").replace("/", "_")]
    return forms


def _redact(text: str, key: str, windows: dict[int, frozenset[str]] | None = None) -> str:
    """The provider's text with the key, and eight of its characters in a row in any form `_windows`
    names, replaced: an echo of the request's credential that a reader could decode reaches no error,
    envelope or reply. An echo built to evade, split or re-encoded, is not recognised:
    the provider holds the key already, and what this guards is an accidental copy into the records."""
    text = text.replace(key, "[key]")
    out, at = [], 0
    for start, end in _spans(text, _windows(key) if windows is None else windows):
        out += [text[at:start], "[key]"]
        at = end
    return "".join(out) + text[at:]


def _hidden(
    given: Mapping[str, str], key: str | None, windows: dict[int, frozenset[str]] | None = None
) -> frozenset[str]:
    """How what `secrets` finds in these headers would stand in a text the key was taken out of, for
    `without`: each whole, in the forms a key is looked for in (`_forms`), and one that holds the key as
    `_redact` leaves it. No run of its characters is looked for: it is often an ordinary word."""
    found: set[str] = set()
    for word in secrets(given.values()):
        forms = {f for fs in _forms(word).values() for f in fs if len(f) >= 8}
        if key and _redact(word, key, windows) != word:
            forms |= {_redact(f, key, windows) for f in forms} - {"[key]"}
        found |= forms
    return frozenset(map(small, found))


def _spans(text: str, windows: dict[int, frozenset[str]]) -> list[list[int]]:
    """Where the windows stand in the text, those that touch taken as one."""
    merged: list[list[int]] = []
    for start, end in sorted(
        (j, j + w)
        for w, ws in windows.items()
        if ws
        for j in range(len(text) - w + 1)
        if text[j : j + w] in ws
    ):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return merged


# every character a key, or a form of it, is written in
_PRINTED = "".join(map(chr, range(0x21, 0x7F)))


class _Cleaned:
    """Gives a text that comes in pieces on without the key, as `_redact` leaves the whole of it: what could
    begin a copy of the key is held until what comes after it shows whether it does. No copy holds a space, so
    that is never more than the last word."""

    def __init__(
        self, give: Callable[[str], None], key: str, windows: dict[int, frozenset[str]]
    ) -> None:
        self._give, self._key, self._windows = give, key, windows
        self._copies = {**windows, len(key): windows.get(len(key), frozenset()) | {key}}
        self._widest = max(self._copies)
        self._held = ""

    def add(self, text: str) -> None:
        text = self._held + text
        word = len(text) - len(text.rstrip(_PRINTED))
        # a copy that is not all here begins within the last characters, one fewer than the widest has
        cut = len(text) - min(word, self._widest - 1)
        if word >= self._widest:
            for start, end in _spans(text, self._copies):
                if start < cut <= end:  # a copy that what comes next may go on
                    cut = start
        self._held = text[cut:]
        if text[:cut]:
            self._give(_redact(text[:cut], self._key, self._windows))

    def end(self) -> None:
        if self._held:
            self._give(_redact(self._held, self._key, self._windows))


def _scrubbed(value: object, key: str, windows: dict[int, frozenset[str]]) -> tuple[object, bool]:
    """A parsed body with every string in it, names included, redacted of the key; and whether any was."""
    if isinstance(value, str):
        clean = _redact(value, key, windows)
        return clean, clean != value
    if isinstance(value, list):
        items = [_scrubbed(v, key, windows) for v in value]
        return [v for v, _ in items], any(c for _, c in items)
    if isinstance(value, dict):
        pairs = [(_scrubbed(k, key, windows), _scrubbed(v, key, windows)) for k, v in value.items()]
        return {k: v for (k, _), (v, _) in pairs}, any(ck or cv for (_, ck), (_, cv) in pairs)
    return value, False


# the request fields the input estimate counts, by each protocol's own names for them, and the smallest
# count the provider's own count of the same request calibrates the estimate from: a fixed per-request
# overhead weighs most on a small one
_COUNTED = ("system", "systemInstruction", "messages", "input", "contents", "tools")
# the ones that hold the conversation, and so its images, and how each protocol marks an image
_CONVERSATION = ("messages", "input", "contents")
_IMAGE_TYPES = ("image", "image_url", "input_image")
_IMAGE_KEYS = ("inlineData", "fileData")
_CALIBRATION_FLOOR = 4_000
# the most provider tokens per token counted here that a provider's report raises the estimate to:
# `o200k_base` spends a few bytes of ordinary text on a token and no tokenizer counts more than a token
# a byte, so a report past it counts something other than the request, and would refuse every later one
_SCALE_MAX = 8.0


def _without_images(messages: list[dict]) -> tuple[list[dict], int]:
    """A body's messages with their images left out, and how many there were."""
    out, images = [], 0
    for m in messages:
        key = "parts" if "parts" in m else "content"
        if isinstance(blocks := m.get(key), list):
            kept = [
                b
                for b in blocks
                if b.get("type") not in _IMAGE_TYPES and not any(k in b for k in _IMAGE_KEYS)
            ]
            images += len(blocks) - len(kept)
            m = {**m, key: kept}
        out.append(m)
    return out, images


def _input_estimate(body: dict, ceiling: int, scale: float) -> tuple[int | None, int]:
    """The body's input as counted, and the estimate checked against `ceiling` (lionagi ADR-0130,
    ADR-0157): `o200k_base` tokens over the body's system, messages and tools as JSON text, times
    `scale`. Every token spans at least one byte, so a body under `_CALIBRATION_FLOOR` bytes, whose
    count no calibration would read, and whose bytes times the scale are within the ceiling, fits
    without a count, and its count is None. Every larger body is counted, so the provider's own count
    of an ordinary turn calibrates the estimate before a turn near the ceiling needs it. Until the
    provider has counted a request the scale is 1.0, so the first request is checked by the count here
    alone, and one the provider counts higher can pass the ceiling (ADR-0130 D3, amended): the ceiling
    bounds the estimate, which the provider's counts raise toward its own.

    An image is no text to count: each adds `IMAGE_TOKENS` (ADR-0158 D7). The count of a body that holds
    one is None, since the provider's own count of it includes what the images cost."""
    held = {k: body[k] for k in _COUNTED if body.get(k) is not None}
    images = 0
    for k in _CONVERSATION:
        if k in held:
            held[k], n = _without_images(held[k])
            images += n
    text = json.dumps(list(held.values()), ensure_ascii=False)
    size = len(text.encode())
    bound = math.ceil(size * scale) + images * IMAGE_TOKENS
    if size < _CALIBRATION_FLOOR and bound <= ceiling:
        return None, bound
    counted = count_tokens(text)
    return None if images else counted, math.ceil(counted * scale) + images * IMAGE_TOKENS


def _over_ceiling(estimate: int, ceiling: int, scale: float) -> str:
    """The refusal of a request whose estimated input is over the model's input ceiling."""
    scaled = (
        f", times {scale:.3f}, the provider's own count per counted token" if scale > 1.0 else ""
    )
    return (
        f"the request was refused before sending: its input is estimated at {estimate:,} tokens, over"
        f" the model's input ceiling of {ceiling:,} (tokens counted over the system, messages and"
        f" tools{scaled}, and {IMAGE_TOKENS:,} for each image)"
    )


def _calibrated(scale: float, counted: int | None, reported: object) -> float:
    """The estimate's scale after a request the provider counted: raised to the provider's count per
    token counted here, never lowered, and only from a counted request of `_CALIBRATION_FLOOR` up. A
    report that is not a positive int, or is over `_SCALE_MAX` times the count, is no count of this
    request and leaves the scale as it was, so one bad report never refuses every later request."""
    if counted is None or counted < _CALIBRATION_FLOOR:
        return scale
    if type(reported) is not int or not 0 < reported <= _SCALE_MAX * counted:
        return scale
    return max(scale, reported / counted)


def _ceiling(value: object) -> None:
    """Refuses an input ceiling that is not a positive int or None."""
    if value is not None and (type(value) is not int or value <= 0):
        raise ValueError(f"max_input_tokens is a positive int or None, not {value!r}")


def _wait(attempt: int, retry_after: float | None) -> float:
    """The backoff, or the provider's `Retry-After` when it gave one, either within the one bound."""
    if retry_after is not None:
        return min(max(retry_after, 0.0), _RETRY_AFTER_MAX)
    return min(2.0 * 2**attempt, _RETRY_AFTER_MAX)


def _deadline(value: object) -> None:
    """Refuses a call deadline that is not a positive, finite number of seconds or None."""
    if value is None:
        return
    try:
        finite = type(value) in (int, float) and math.isfinite(value)
    except OverflowError:  # an int past a float's range, which no clock can add
        finite = False
    if not finite or value <= 0:
        raise ValueError(f"deadline is a positive number of seconds or None, not {value!r:.40}")


def _retries(value: object) -> None:
    """Refuses a count of further attempts that is not an int of 0 or more: below it no attempt is
    made at all."""
    if type(value) is not int or value < 0:
        raise ValueError(f"retries is an int of 0 or more, not {value!r:.40}")


def _extra(value: object, written: Collection[str], what: str = "extra") -> None:
    """Refuses a caller's own request fields the backend cannot send beside its own: a field it writes
    itself, and `stream`, which it writes when it is asked for the parts of an answer."""
    if not isinstance(value, dict) or not all(isinstance(name, str) for name in value):
        raise TypeError(f"{what} is a dict of request fields by name")
    if taken := sorted(set(value) & set(written)):
        raise ValueError(f"{what} names {', '.join(taken)}, which the backend writes itself")
    if value.get("stream"):
        raise ValueError(
            f"{what} asks for a stream: the backend does for a run that gives the parts of an answer, "
            "`Branch.run(..., parts=True)`"
        )


def _past(deadline: float) -> str:
    """What a call cut at its deadline says, on its envelope and in its error."""
    return f"no answer within the call's deadline of {deadline:g} s"


def _why(limit: asyncio.Timeout, deadline: float | None) -> str:
    """What a cancelled call's envelope says: the deadline that cut it, or `cancelled`."""
    return _past(deadline) if deadline is not None and limit.expired() else "cancelled"


def _passed(limit: asyncio.Timeout) -> bool:
    """The call's deadline is at or before now, whether or not its timer has had a turn to fire: work
    done on the loop thread, a key provider that answers synchronously, holds the timer back."""
    when = limit.when()
    return when is not None and when <= asyncio.get_running_loop().time()


def _limits(headers: dict) -> dict:
    """The rate limits a response tells of, and the id to name the request by to its provider."""
    return {
        k: v
        for k, v in headers.items()
        if k.startswith(("anthropic-ratelimit-", "x-ratelimit-"))
        or k in ("request-id", "x-request-id")
    }


def _retry_after(headers: dict) -> float | None:
    """`Retry-After` in seconds, or as an HTTP date read against now; None when absent or unreadable."""
    v = headers.get("retry-after")
    if v is None:
        return None
    try:
        delay = float(v)
    except ValueError:
        pass
    else:
        return delay if math.isfinite(delay) else None  # `nan` would wait forever, `inf` is no wait
    try:
        at = email.utils.parsedate_to_datetime(v)
    except (TypeError, ValueError, IndexError):
        return None
    if at is None:
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=datetime.UTC)
    return max((at - datetime.datetime.now(datetime.UTC)).total_seconds(), 0.0)
