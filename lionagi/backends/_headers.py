"""The headers a program gives to go with every request to a server: an MCP server's (lionagi ADR-0157
D12) or a model's (ADR-0158 D6)."""

from __future__ import annotations

import re
import string
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence

_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")  # a header's name (RFC 9110)
# the value in `token=<value>; scope=read`, in quotes or not
_NAMED = re.compile(r'=\s*(?:"([^"]+)"|"?([^\s";,]+))')
# one character as a URL may write it, and as a JSON text may: by its code, or the character itself
_ESCAPED = (re.compile(r"%([0-9A-Fa-f]{2})()"), re.compile(r"\\(?:u00([0-9A-Fa-f]{2})|([\"'\\/]))"))
_SMALL = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)  # one letter for each
# the headers every request has from the client or from the connection
WRITTEN = frozenset({
    "accept-encoding", "connection", "content-length", "content-type", "host", "transfer-encoding",
})  # fmt: skip


def checked(given: object, written: Collection[str]) -> dict[str, str]:
    """The headers given, none of them one of `written`, by its name in small letters. No error shows a
    value: it may be a credential."""
    if not isinstance(given, Mapping):
        raise TypeError(f"headers are a mapping of names to values, not {type(given).__name__}")
    given = dict(given)  # what is checked is what is sent
    for name, value in given.items():
        if not isinstance(name, str) or not _NAME.fullmatch(name):
            raise ValueError("a header's name is not one HTTP takes")
        if name.lower() in written:
            raise ValueError(f"the client writes the header {name!r} itself")
        if not (isinstance(value, str) and sendable(value)):
            raise ValueError(
                f"the value of header {name!r} is not printable ASCII with no space at either end"
            )
    return given


def sendable(value: str) -> bool:
    """Whether a header may hold `value`: printable ASCII, with no space at either end."""
    return bool(value) and value.isascii() and value.isprintable() and value == value.strip()


def merged(under: Mapping[str, str], over: Mapping[str, str]) -> dict[str, str]:
    """The headers of both, those of `over` in place of any of `under` with the same name in any case."""
    names = {name.lower() for name in over}
    return {k: v for k, v in under.items() if k.lower() not in names} | dict(over)


def secrets(values: Iterable[str]) -> set[str]:
    """What of these values may be a credential: each of eight characters or more, which is the least a key
    has, and what may be one in it (`_held`). A shorter one may be a number or a word of the provider's
    own."""
    return {part for value in values for part in (value, *_held(value)) if len(part) >= 8}


def _held(value: str) -> Iterator[str]:
    """The last word of a header's value, its first part, the word after each scheme (`Bearer <word>`,
    with `; scope=read` after it or nothing), and each value it names (`token=<value>`)."""
    yield value.rpartition(" ")[2]
    parts = re.split("[;,]", value)
    yield parts[0].strip()
    for part in parts:
        for word in part.split()[1:2]:
            yield word.strip('"')
    for quoted, plain in _NAMED.findall(value):
        yield quoted or plain


def small(text: str) -> str:
    """`text` with its ASCII letters in small, which leaves every character at its place."""
    return text.translate(_SMALL)


def without(text: str, forms: Iterable[str]) -> str:
    """`text` with each of `forms`, given in small letters, taken out of it: in any case, and also where
    some of its characters are written as a URL or a JSON text writes them."""
    spans = sorted(span for read, at in _readings(text) for span in _places(read, at, forms))
    out, end = [], 0
    for start, stop in spans:
        if start >= end:
            out += [text[end:start], "[header]"]
        end = max(end, stop)
    return "".join(out) + text[end:]


def through(value: object, forms: Iterable[str]) -> object:
    """A parsed body with `forms` taken out of every text in it, the names of its fields left as they are."""
    if isinstance(value, str):
        return without(value, forms)
    if isinstance(value, list):
        return [through(v, forms) for v in value]
    if isinstance(value, dict):
        return {k: through(v, forms) for k, v in value.items()}
    return value


def _readings(text: str) -> Iterator[tuple[str, Sequence[int]]]:
    """`text` in small letters as it stands, and with what a URL or a JSON text escapes in it read, each
    with the place in `text` of every character and of the end."""
    yield small(text), range(len(text) + 1)
    for escaped in _ESCAPED:
        read: list[str] = []
        at: list[int] = []
        end = 0
        for found in escaped.finditer(text):
            code, itself = found.groups()
            read += [text[end : found.start()], chr(int(code, 16)) if code else itself]
            at += range(end, found.start() + 1)
            end = found.end()
        if at:
            yield small("".join(read) + text[end:]), [*at, *range(end, len(text) + 1)]


def _places(read: str, at: Sequence[int], forms: Iterable[str]) -> Iterator[tuple[int, int]]:
    for form in forms:
        start = read.find(form)
        while start >= 0:
            stop = start + len(form)
            yield at[start], at[stop]
            start = read.find(form, stop)
