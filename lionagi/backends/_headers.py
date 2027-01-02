"""The headers a program gives to go with every request to a server: an MCP server's (lionagi ADR-0157
D12) or a model's (ADR-0158 D6)."""

from __future__ import annotations

import json
import re
from collections.abc import Collection, Iterable, Mapping

_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")  # a header's name (RFC 9110)
_NAMED = re.compile(r'=\s*"?([^\s";,]+)')  # the value in `token=<value>; scope=read`
# the headers every request has from the client or from the connection
WRITTEN = frozenset({
    "accept-encoding", "connection", "content-length", "content-type", "host", "transfer-encoding",
})  # fmt: skip


def checked(given: object, written: Collection[str]) -> dict[str, str]:
    """The headers given, none of them one of `written`, by its name in small letters. No error shows a
    value: it may be a credential."""
    if not isinstance(given, Mapping):
        raise TypeError(f"headers are a mapping of names to values, not {type(given).__name__}")
    for name, value in given.items():
        if not isinstance(name, str) or not _NAME.fullmatch(name):
            raise ValueError("a header's name is not one HTTP takes")
        if name.lower() in written:
            raise ValueError(f"the client writes the header {name!r} itself")
        if not (isinstance(value, str) and sendable(value)):
            raise ValueError(
                f"the value of header {name!r} is not printable ASCII with no space at either end"
            )
    return dict(given)


def sendable(value: str) -> bool:
    """Whether a header may hold `value`: printable ASCII, with no space at either end."""
    return bool(value) and value.isascii() and value.isprintable() and value == value.strip()


def merged(under: Mapping[str, str], over: Mapping[str, str]) -> dict[str, str]:
    """The headers of both, those of `over` in place of any of `under` with the same name in any case."""
    names = {name.lower() for name in over}
    return {k: v for k, v in under.items() if k.lower() not in names} | dict(over)


def secrets(values: Iterable[str]) -> list[str]:
    """What of these values may be a credential: each of eight characters or more, which is the least a key
    has, as JSON writes it too, without its scheme (the word of `Bearer <word>`), and each value it names
    (`token=<value>; scope=read`). A shorter one may be a number or a word of the provider's own."""
    parts = {part for v in values for part in (v, v.rpartition(" ")[2], *_NAMED.findall(v))}
    return sorted({f for p in parts if len(p) >= 8 for f in (p, json.dumps(p)[1:-1])})
