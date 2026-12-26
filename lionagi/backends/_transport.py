"""What the HTTP backends share: the form a key takes, the redaction that keeps every readable copy
of it out of what the provider sends back, the opener every request goes out on, and the wait before a
retry (lionagi ADR-0157 D5).
"""

from __future__ import annotations

import asyncio
import base64
import datetime
import email.utils
import http.client
import ipaddress
import json
import math
import re
import socket
import ssl
import threading
import time
import urllib.parse
import urllib.request
from collections.abc import Collection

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


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Follows no redirect, so a 3xx surfaces as the `HTTPError` it is and ends the attempt. The standard
    handler copies the request's headers, the key's among them, onto a new request to wherever the
    `Location` names: another host, or plain http, an address never checked as the backend's own."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


# when, on `time.monotonic`, the request `_open` is sending on this thread must have its response's
# status line and headers by; unset outside a send
_SENDING = threading.local()


def _bound(sock: socket.socket) -> None:
    """Cuts *sock*'s wait for its next operation to what is left of the request this thread is sending.
    A socket timeout bounds one operation, and a connect, a TLS handshake or a `sendall` as a whole,
    but each read alone: a server or proxy that sends a few bytes at a time keeps the tunnel's reply
    or the response's status line and headers coming as long as it likes. Cut before each operation,
    the request's timeout bounds them all together. Past it, `TimeoutError`; outside a send the
    socket's timeout is left as it is."""
    ends = getattr(_SENDING, "ends", None)
    if ends is None:
        return
    left = ends - time.monotonic()
    if left <= 0:
        raise TimeoutError("timed out")
    sock.settimeout(left)


class _BoundSocket(socket.socket):
    """A plain connection's socket, every wait cut by `_bound`: the proxy tunnel's reply is read on it,
    and a plain-http request is sent and answered on it."""

    def recv(self, *args, **kwargs):
        _bound(self)
        return super().recv(*args, **kwargs)

    def recv_into(self, *args, **kwargs):
        _bound(self)
        return super().recv_into(*args, **kwargs)

    def send(self, *args, **kwargs):
        _bound(self)
        return super().send(*args, **kwargs)

    def sendall(self, *args, **kwargs):
        _bound(self)
        return super().sendall(*args, **kwargs)


class _BoundTLS:
    """Cuts every wait of a TLS socket by `_bound`: `recv` and `recv_into` read through `read`, and
    `sendall` sends through `send`. Put in front of the socket class a context already has, so what
    that class does in its handshake or its reads still runs."""

    def do_handshake(self, *args, **kwargs):
        _bound(self)
        return super().do_handshake(*args, **kwargs)

    def read(self, *args, **kwargs):
        _bound(self)
        return super().read(*args, **kwargs)

    def send(self, *args, **kwargs):
        _bound(self)
        return super().send(*args, **kwargs)


class _BoundSSLSocket(_BoundTLS, ssl.SSLSocket):
    """A TLS connection's socket where the context has the standard socket class."""


# each socket class a context had, with `_BoundTLS` in front of it
_BOUND_TLS: dict[type, type] = {ssl.SSLSocket: _BoundSSLSocket}
_BOUND_TLS_LOCK = threading.Lock()


def _bound_tls(cls: type) -> type:
    """*cls* with `_BoundTLS` in front of it, made once per class; a class that has it already is
    returned as it is."""
    if issubclass(cls, _BoundTLS):
        return cls
    with _BOUND_TLS_LOCK:
        bound = _BOUND_TLS.get(cls)
        if bound is None:
            bound = _BOUND_TLS[cls] = type(f"_Bound{cls.__name__}", (_BoundTLS, cls), {})
        return bound


def _time_left(ends: float) -> float:
    left = ends - time.monotonic()
    if left <= 0:
        raise TimeoutError("timed out")
    return left


class _Lookup:
    """One lookup of a name and port, run in a thread of its own; every request that asks for that
    name and port while it runs waits on this one."""

    def __init__(self, host: str, port: int) -> None:
        self.key = (host, port)
        self.done = threading.Event()
        self.infos: list | None = None
        self.error: Exception | None = None

    def run(self) -> None:
        try:
            self.infos = socket.getaddrinfo(*self.key, 0, socket.SOCK_STREAM)
        except Exception as exc:  # handed to each request waiting on it, raised there
            self.error = exc
        finally:
            _forget(self)
            self.done.set()


# the lookups running now, one per name and port: a resolver that never answers holds one thread per
# name a request asked for, never one per request
_LOOKUPS: dict[tuple[str, int], _Lookup] = {}
_LOOKUPS_LOCK = threading.Lock()
# names looked up at once; while this many wait on the resolver, a request for another name fails at once
_LOOKUPS_MAX = 32


def _forget(lookup: _Lookup) -> None:
    with _LOOKUPS_LOCK:
        if _LOOKUPS.get(lookup.key) is lookup:
            del _LOOKUPS[lookup.key]


def _resolve(host: str, port: int, ends: float) -> list:
    """The addresses of *host*, looked up within what is left of the request. The lookup cannot be
    cut short, so it runs in a thread of its own; past the time left it is left to finish there and
    the request ends with `TimeoutError`. A request for a name and port already being looked up waits
    on that lookup instead of starting another, and while `_LOOKUPS_MAX` lookups are running a request
    for any other name ends with `OSError`. A host given as an address is not looked up."""
    left = _time_left(ends)
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
    with _LOOKUPS_LOCK:
        lookup = _LOOKUPS.get((host, port))
        if lookup is None:
            if len(_LOOKUPS) >= _LOOKUPS_MAX:
                raise OSError(f"{_LOOKUPS_MAX} name lookups are already waiting on the resolver")
            lookup = _LOOKUPS[(host, port)] = _Lookup(host, port)
            try:
                threading.Thread(target=lookup.run, name="lionagi-resolve", daemon=True).start()
            except BaseException:
                del _LOOKUPS[(host, port)]
                raise
    if not lookup.done.wait(left):
        raise TimeoutError("timed out")
    if lookup.error is not None:
        raise lookup.error
    return lookup.infos


def _bound_connection(address, timeout, source_address=None) -> _BoundSocket:
    """What `http.client` connects with, as a `_BoundSocket`. In a send, the host's name is looked up
    and each of its addresses tried in turn within what is left of the request, as
    `socket.create_connection` tries them, so neither a slow lookup nor a run of unreachable
    addresses takes longer than the request's timeout. Outside a send it is `create_connection`."""
    ends = getattr(_SENDING, "ends", None)
    if ends is None:
        sock = socket.create_connection(address, timeout, source_address)
        wait = sock.gettimeout()
        bound = _BoundSocket(sock.family, sock.type, sock.proto, sock.detach())
        bound.settimeout(wait)
        return bound
    host, port = address
    error: OSError | None = None
    for family, kind, proto, _name, where in _resolve(host, port, ends):
        sock = None
        try:
            sock = _BoundSocket(family, kind, proto)
            sock.settimeout(_time_left(ends))
            if source_address:
                sock.bind(source_address)
            sock.connect(where)
            return sock
        except OSError as exc:
            if sock is not None:
                sock.close()
            error = exc
            if isinstance(exc, TimeoutError) and ends <= time.monotonic():
                break
    if error is None:
        raise OSError("getaddrinfo returns an empty list")
    raise error


class _BoundHTTPConnection(http.client.HTTPConnection):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._create_connection = _bound_connection


class _BoundHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._create_connection = _bound_connection
        # the context this connection wraps its socket with; set on the context, as `ssl` documents,
        # because the socket is made inside the wrap. The class the context has stays behind the bound
        # one, so a check it makes still runs; outside a send the bound class changes nothing
        self._context.sslsocket_class = _bound_tls(self._context.sslsocket_class)


_BOUND = {
    http.client.HTTPConnection: _BoundHTTPConnection,
    http.client.HTTPSConnection: _BoundHTTPSConnection,
}


class _BoundOpen:
    """Opens each connection as its bound kind, so the request's timeout bounds everything up to
    the response's headers (`_bound`)."""

    def do_open(self, http_class, req, **http_conn_args):
        return super().do_open(_BOUND.get(http_class, http_class), req, **http_conn_args)


class _BoundHTTPHandler(_BoundOpen, urllib.request.HTTPHandler):
    pass


class _BoundHTTPSHandler(_BoundOpen, urllib.request.HTTPSHandler):
    pass


# what a handler defines to open a connection itself: any of them takes part in opening a request
_OPENS = ("default_open", "http_open", "https_open")
# how each bound handler opens its scheme: urllib's own `<scheme>_open`, which hands its connection
# class to `_BoundOpen.do_open`, which opens it bound. A subclass that replaces either opens its
# connections its own way, whatever its class says
_KEPT = (
    (_BoundHTTPHandler, "http_open", urllib.request.HTTPHandler.http_open),
    (_BoundHTTPSHandler, "https_open", urllib.request.HTTPSHandler.https_open),
)


# how an object answers for its attributes: a handler whose class defines any of them could hand the
# opener an open these checks never read on its class, so this transport refuses it
_ANSWERS = ("__getattribute__", "__getattr__", "__dir__")


def _build_opener(*handlers: urllib.request.BaseHandler) -> urllib.request.OpenerDirector:
    """The standard handlers, the environment's proxies among them as `urlopen` has them, with every
    redirect refused and http and https opened by the bound handlers; *handlers* are added after
    them.

    A handler that can open a connection itself, whatever its class (one that defines
    `default_open`, `http_open` or `https_open`), must be a bound handler: a subclass of
    `_BoundHTTPHandler` opening http, or of `_BoundHTTPSHandler` opening https, which then stands in
    for the bound handler of its scheme. Any other would open its connections unbound, and a response
    sent slowly would outlast the request's timeout, so it is refused with `TypeError`. So is a bound
    handler that replaces how it opens its scheme, on its class or on the instance: it keeps urllib's
    `http_open` or `https_open` and the bound `do_open`, or it is no bound handler. So is any handler
    that answers for its own attributes (`__getattribute__`, `__getattr__` or `__dir__`): the opener
    asks it for its opens, and it could answer with one no check here read. So is a handler whose
    class is made by a metaclass other than `type`: the checks read the class, and its metaclass could
    answer them with attributes its instances do not have. A `ProxyHandler` is not
    such a handler: the opens it is given for its proxies' schemes point the
    request at the proxy and hand it on to the bound handlers."""

    def kind(h) -> type:
        return h if isinstance(h, type) else type(h)

    for h in handlers:
        k = kind(h)
        if type(k) is not type:
            raise TypeError(
                f"{k.__qualname__} is made by the metaclass {type(k).__qualname__}, which could "
                "answer the checks here with attributes its instances do not have, so the opener "
                "could be handed an open unbound by the request's timeout; a handler's class is "
                "made by type"
            )
        answers = [m for m in _ANSWERS if getattr(k, m, None) is not getattr(object, m, None)]
        if answers:
            raise TypeError(
                f"{k.__qualname__} answers for its own attributes ({', '.join(answers)}), so the "
                "opener could be handed an open no check here read, unbound by the request's "
                "timeout; a handler keeps the plain attribute lookup"
            )
        opens = {m for m in _OPENS if any(m in vars(c) for c in k.__mro__)}
        if not issubclass(k, urllib.request.ProxyHandler):
            opens |= {m for m in _OPENS if m in getattr(h, "__dict__", {})}
        own = {} if isinstance(h, type) else getattr(h, "__dict__", {})
        for bound, name, kept in _KEPT:
            if not issubclass(k, bound):
                continue
            changed = [
                m
                for m, want in ((name, kept), ("do_open", _BoundOpen.do_open))
                if getattr(k, m) is not want or m in own
            ]
            if changed:
                raise TypeError(
                    f"{k.__qualname__} replaces how a bound handler opens its connections "
                    f"({', '.join(changed)}), so they would be unbound by the request's timeout; "
                    f"a bound handler keeps urllib's {name} and the bound do_open"
                )
            opens.discard(name)
        if opens:
            raise TypeError(
                f"{k.__qualname__} would open connections itself ({', '.join(sorted(opens))}), "
                "unbound by the request's timeout; a handler that opens http or https must be a "
                f"subclass of {_BoundHTTPHandler.__name__} or {_BoundHTTPSHandler.__name__}"
            )
    ours = [
        mine
        for mine in (_BoundHTTPHandler, _BoundHTTPSHandler)
        if not any(issubclass(kind(h), mine) for h in handlers)
    ]
    return urllib.request.build_opener(_NoRedirect, *ours, *handlers)


_OPENER = _build_opener()  # read at each request, so a test can stand another in


def _open(req: urllib.request.Request, timeout: float):
    """One request, sent on `_OPENER`: the only way a backend's request leaves. Connecting, a proxy's
    tunnel, the TLS handshake, sending, and the response's status line and headers all happen within
    *timeout* as a whole; the body is read within what is left of it by `_read_by`."""
    _SENDING.ends = time.monotonic() + timeout
    try:
        return _OPENER.open(req, timeout=timeout)
    finally:
        _SENDING.ends = None


# the most one read of a response body takes; a body is read a read at a time so that the time left is
# checked between reads
_CHUNK = 65_536


def _socket(resp: object) -> socket.socket | None:
    """The socket a urllib response reads from, or None when *resp* reads from none, as a recorded
    response does. A response hands its socket out through no public name: `http.client` keeps it on
    the reader under `fp.raw._sock`, and an `HTTPError` keeps that response as its own `fp`."""
    fp = getattr(resp, "fp", None)
    for _ in range(2):
        sock = getattr(getattr(fp, "raw", None), "_sock", None)
        if isinstance(sock, socket.socket):
            return sock
        fp = getattr(fp, "fp", None)
    return None


def _read_by(resp, ends: float, timeout: float) -> bytes:
    """The whole body of *resp*, read before `ends` on `time.monotonic`, the end of the request's
    `timeout` counted from when it was sent. A socket timeout bounds each read alone, so a server that
    sends a few bytes at a time keeps one `read()` going as long as it likes, and the worker thread the
    request runs on with it, past the request's timeout and the call's deadline. Read here a read at a
    time, each read's wait cut to what is left of the request's time; past it, `TimeoutError`."""
    parts: list[bytes] = []
    while True:
        left = ends - time.monotonic()
        if left <= 0:
            raise TimeoutError(f"the response did not arrive in full within {timeout:g} s")
        # asked each time: a response that gives its length lets go of its socket, and closes it, with
        # the read that takes its last byte
        if (sock := _socket(resp)) is not None:
            sock.settimeout(left)
        try:
            part = resp.read1(_CHUNK)
        except TimeoutError:
            # the read's wait was cut to the time left, so this is the request's time ending
            raise TimeoutError(
                f"the response did not arrive in full within {timeout:g} s"
            ) from None
        if not part:
            return b"".join(parts)
        parts.append(part)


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


def _left(limit: asyncio.Timeout, timeout: float) -> float:
    """The transport timeout for the next request: the backend's own, or what the call's deadline
    leaves when that is less. A request is sent only while the deadline is ahead (`_passed`), so what
    is left is above zero, which urllib would read as never blocking. The request as a whole is sent
    and answered within it, up to the response's headers by `_open` and the body by `_read_by`, so a
    server that keeps sending slowly cannot hold the request's worker past the deadline."""
    when = limit.when()
    if when is None:
        return timeout
    return max(min(timeout, when - asyncio.get_running_loop().time()), 0.001)


def _sends_by(limit: asyncio.Timeout) -> float | None:
    """The call's deadline on `time.monotonic`, the clock a worker thread reads, or None when the call
    has none: a request that waited for a worker until past it is not sent."""
    when = limit.when()
    if when is None:
        return None
    return time.monotonic() + (when - asyncio.get_running_loop().time())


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
