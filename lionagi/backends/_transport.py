"""What the HTTP backends share: the form a key takes, the redaction that keeps every readable copy
of it out of what the provider sends back, the one request they send, on connections kept between
requests, and the wait before a retry (lionagi ADR-0157 D5).
"""

from __future__ import annotations

import asyncio
import base64
import datetime
import email.utils
import json
import math
import re
import urllib.parse
from collections.abc import AsyncGenerator, Callable, Collection
from dataclasses import dataclass

import httpx

from lionagi.runtime.record import IMAGE_TOKENS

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


def _connect() -> httpx.AsyncClient:
    """What the backends' requests go out on. No redirect is followed: it would carry the key to an
    address nobody named. The environment names a proxy for a remote address only, since a key goes to
    this machine's own over plain http. A connection is kept a minute, so the next turn of a conversation
    opens none; the time a request may take is `_post`'s."""
    return httpx.AsyncClient(
        follow_redirects=False,
        limits=httpx.Limits(max_keepalive_connections=100, keepalive_expiry=60.0),
        timeout=httpx.Timeout(None),
        mounts={f"all://{host}": None for host in ("localhost", "127.0.0.1", "[::1]")},
    )


# the client of each event loop that sends, with the generator that closes it as the loop ends
_CLIENTS: dict[
    asyncio.AbstractEventLoop, tuple[httpx.AsyncClient, AsyncGenerator[httpx.AsyncClient]]
] = {}


async def _until_the_loop_ends(client: httpx.AsyncClient) -> AsyncGenerator[httpx.AsyncClient]:
    """Yields *client* once. `asyncio.run` closes the generators its loop leaves open before it closes
    the loop, and this one closes the client's connections there."""
    try:
        yield client
    finally:
        _CLIENTS.pop(asyncio.get_running_loop(), None)
        await client.aclose()


async def _client() -> httpx.AsyncClient:
    """The running loop's client: a connection belongs to the loop it was opened on."""
    loop = asyncio.get_running_loop()
    if loop not in _CLIENTS:
        for ended in [known for known in _CLIENTS if known.is_closed()]:
            del _CLIENTS[ended]  # closed without closing its generators
        client = _connect()
        holder = _until_the_loop_ends(client)
        _CLIENTS[loop] = client, holder
        await anext(holder)
    return _CLIENTS[loop][0]


@dataclass(frozen=True)
class _Answer:
    """What one request came to: `data`, the parsed body, or `error`, what went wrong, with the status a
    refusal had. Every text in it is the provider's with the key redacted."""

    headers: dict[str, str]
    data: dict | None = None
    error: str | None = None
    status: int | None = None


async def _post(
    url: str,
    headers: dict[str, str],
    payload: bytes,
    key: str | None,
    timeout: float,
    read: Callable[[object], dict | None],
    heard: Callable[[dict[str, str]], None] | None = None,
) -> _Answer:
    """One request, sent and answered within `timeout` as a whole. `read` gives the parsed body in the
    shape its backend reads, or None for one it cannot. Everything the provider sent back, the body, the
    headers and the text of any error, is redacted of the key before it leaves here; a body that needed
    it says so (`key_redacted`). `heard` takes the headers as soon as they are read, so a call cancelled
    while the body is still coming names its response. An error is returned and not raised, so none
    carries the exception it came from, whose text the provider wrote (lion1 ADR-0009 S32)."""
    windows = _windows(key) if key else {}
    # a header's name is case-insensitive and kept lowered, so it is matched in any case in one pass:
    # a hop may hand the key in it case-folded, and lowering only after redacting would let it through
    folded = {w: frozenset(f.lower() for f in fs) for w, fs in windows.items()}

    def red(text: str) -> str:
        # with no key sent there is nothing of it to find; an empty key would match everywhere
        return _redact(text, key, windows) if key else text

    try:
        client = await _client()
    except (ImportError, ValueError) as e:  # a proxy of a kind httpx cannot use as installed
        return _Answer({}, error=f"the environment's proxy cannot be used: {e}")
    got: dict[str, str] = {}
    status = None
    try:
        async with (
            asyncio.timeout(timeout),
            client.stream("POST", url, content=payload, headers=headers) as response,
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
            raw = (await response.aread()).decode(errors="replace")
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
        data = read(json.loads(raw))
        if data is not None:
            # the parser decodes an escape the text held, so a key written in escapes shows here
            data, redacted = _scrubbed(data, key, windows) if key else (data, False)
            return _Answer(got, {**data, "key_redacted": True} if redacted else data)
    except (ValueError, RecursionError):
        pass  # not JSON, an integer past the parser's digit limit, or nested past its depth
    # an answer nothing can read: transient like a cut body, and the billed attempts before it stay
    return _Answer(got, error=f"request failed: unreadable response body: {red(raw)[:500]}")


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
    envelope or reply (lion1 ADR-0028/C3). An echo built to evade, split or re-encoded, is not recognised:
    the provider holds the key already, and what this guards is an accidental copy into the records."""
    text = text.replace(key, "[key]")
    windows = _windows(key) if windows is None else windows
    spans = sorted(
        (j, j + w)
        for w, ws in windows.items()
        if ws
        for j in range(len(text) - w + 1)
        if text[j : j + w] in ws
    )
    if not spans:
        return text
    merged = [list(spans[0])]
    for start, end in spans[1:]:
        if start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    out, at = [], 0
    for start, end in merged:
        out += [text[at:start], "[key]"]
        at = end
    return "".join(out) + text[at:]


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


class _InputUncountedError(RuntimeError):
    """The request's input could not be counted, so it was not sent: a ceiling that cannot be checked
    refuses rather than admits. The text names the tokenizer and the failure's class, never its text."""


def _count(text: str) -> int:
    """`o200k_base` tokens in *text*. The encoding's file is fetched on first use and cached after."""
    try:
        import tiktoken

        encoding = tiktoken.get_encoding("o200k_base")
    except Exception as e:
        raise _InputUncountedError(
            "the request was refused before sending: its input could not be counted, the o200k_base"
            f" tokenizer is unavailable ({type(e).__name__})"
        ) from None
    return len(encoding.encode(text, disallowed_special=()))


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
    counted = _count(text)
    return None if images else counted, math.ceil(counted * scale) + images * IMAGE_TOKENS


def _over_ceiling(estimate: int, ceiling: int, scale: float) -> str:
    """The refusal of a request whose estimated input is over the model's input ceiling."""
    scaled = (
        f", times {scale:.3f}, the provider's own count per counted token" if scale > 1.0 else ""
    )
    return (
        f"the request was refused before sending: its input is estimated at {estimate:,} tokens, over"
        f" the model's input ceiling of {ceiling:,} (o200k_base tokens over the system, messages and"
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
    itself, and `stream`, since an answer is read whole."""
    if not isinstance(value, dict) or not all(isinstance(name, str) for name in value):
        raise TypeError(f"{what} is a dict of request fields by name")
    if taken := sorted(set(value) & set(written)):
        raise ValueError(f"{what} names {', '.join(taken)}, which the backend writes itself")
    if value.get("stream"):
        raise ValueError(f"{what} asks for a stream, and an answer is read whole")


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
