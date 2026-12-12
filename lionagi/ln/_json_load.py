# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Strict JSON decoding for text this process did not write.

``json_loads`` parses with the standard library's ``json`` module, not orjson,
whose ``loads`` carries advisories with no fixed release. It keeps the contract callers had while it was orjson's: one UTF-8 JSON document;
``NaN``, ``Infinity`` and a number that overflows a double are refused; an
integer outside the signed and unsigned 64-bit range reads as a float; an
unpaired surrogate is refused; and every refusal is a ``JSONDecodeError``, the
same orjson class as before, which subclasses the standard one. The messages
differ from orjson's. A document nested deeper than ``_MAX_DEPTH`` arrays and
objects is refused on every interpreter, where orjson refused past 1024.
"""

from __future__ import annotations

import json
import math
import re
from typing import Any, NoReturn

import orjson

__all__ = ("JSONDecodeError", "json_loads")

JSONDecodeError = orjson.JSONDecodeError

# orjson reads an integer outside these bounds as a float, where the standard
# parser returns an int of any size.
_INT_MIN = -(2**63)
_UINT_MAX = 2**64 - 1
# The most digits an integer inside those bounds can have. A longer one is read
# as a float without building the int, which also keeps clear of the
# interpreter's limit on converting long digit strings.
_MAX_INT_DIGITS = 20
# Characters that continue a JSON number, so a refused token is only found where
# no number continues into it from the left.
_NUMBER_CHARS = frozenset("0123456789.+-eE")
# A \uD800-\uDFFF escape. Text decoded from valid UTF-8 can only reach a
# surrogate through one, so a document without one skips the surrogate check.
_SURROGATE_ESCAPE = re.compile(r"\\u[dD][89a-fA-F]")
# A high surrogate escape with no low one after it, or a low one with no high
# one before it: where an unpaired surrogate is reported.
_LONE_SURROGATE_ESCAPE = re.compile(
    r"\\u[dD][89abAB][0-9a-fA-F]{2}(?!\\u[dD][c-fC-F][0-9a-fA-F]{2})"
    r"|(?<!\\u[dD][89abAB][0-9a-fA-F]{2})\\u[dD][c-fC-F][0-9a-fA-F]{2}"
)
# The deepest nesting of arrays and objects a document may have. orjson 3.11.8 loads 1024
# levels and refuses 1025. The standard parser on Python 3.11 stops near 1000 levels, the
# interpreter's recursion limit less the caller's own frames, and on 3.14 it has no fixed stop,
# so the bound is the loader's own and sits well below every interpreter's.
_MAX_DEPTH = 512
# What the depth scan reads: brackets, and the quotes and escapes that tell whether one is inside
# a string.
_DEPTH_TOKENS = re.compile(r'[\[\]{}"\\]')
# A run of 19 digits, or an exponent of 3 digits. Without either, every integer in the document
# has at most 18 digits, so it lies inside the 64-bit bounds, and every number is below 1e117,
# so it is finite: the parser's own conversions then keep the contract, and the document is
# parsed without a Python call per number. The search runs over the UTF-8 bytes with every digit
# made "0", both exponent marks "e" and both signs "+", so it is a substring search. A match
# inside a string only sends the document down the checked path.
_NUMBER_MASK = bytes.maketrans(b"0123456789eE+-", b"0000000000ee++")
_LONG_DIGIT_RUN = b"0" * 19


class _RefusedTokenError(Exception):
    """A token the parser accepts and this loader does not."""

    def __init__(self, msg: str, token: str) -> None:
        super().__init__(msg)
        self.msg = msg
        self.token = token


def _refuse_constant(name: str) -> NoReturn:
    raise _RefusedTokenError(f"{name} is not valid JSON", name)


def _finite_float(text: str) -> float:
    value = float(text)
    if math.isinf(value):
        raise _RefusedTokenError("number is infinity when parsed as double", text)
    return value


def _bounded_int(text: str) -> int | float:
    if len(text) - text.startswith("-") <= _MAX_INT_DIGITS:
        value = int(text)
        if _INT_MIN <= value <= _UINT_MAX:
            return value
    return _finite_float(text)


def _token_position(doc: str, token: str) -> int:
    """Index of the first ``token`` outside a string that no number runs into, or 0."""
    in_string = False
    i = 0
    while i < len(doc):
        ch = doc[i]
        if in_string:
            if ch == "\\":
                i += 2
                continue
            if ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif doc.startswith(token, i) and (i == 0 or doc[i - 1] not in _NUMBER_CHARS):
            return i
        i += 1
    return 0


def _too_deep_at(doc: str) -> int | None:
    """Index of the bracket outside a string that opens level ``_MAX_DEPTH + 1``, or None."""
    if doc.count("[") + doc.count("{") <= _MAX_DEPTH:
        return None
    depth = 0
    in_string = False
    escaped_until = -1
    for match in _DEPTH_TOKENS.finditer(doc):
        i = match.start()
        if i < escaped_until:
            continue
        ch = doc[i]
        if in_string:
            if ch == "\\":
                escaped_until = i + 2
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch in "[{":
            depth += 1
            if depth > _MAX_DEPTH:
                return i
        elif ch in "]}":
            depth -= 1
    return None


# Built once: ``json.loads`` given any of these arguments builds a new decoder on every call.
_PLAIN_DECODER = json.JSONDecoder(parse_constant=_refuse_constant)
_CHECKED_DECODER = json.JSONDecoder(
    parse_constant=_refuse_constant,
    parse_float=_finite_float,
    parse_int=_bounded_int,
)


def _holds_surrogate(value: Any) -> bool:
    """Whether any string in the decoded ``value``, key or value, holds a surrogate."""
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            try:
                item.encode("utf-8")
            except UnicodeEncodeError:
                return True
        elif isinstance(item, dict):
            stack.extend(item)
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
    return False


def json_loads(data: str | bytes | bytearray, /) -> Any:
    """Decode one UTF-8 JSON document without repair or fallback conversion.

    Accept ``str``, ``bytes`` or ``bytearray``; any other type, ``memoryview``
    included, raises ``TypeError``. Bytes must be UTF-8 without a byte order
    mark. Every refusal of the document is a ``JSONDecodeError``. Use the
    separate fuzzy helpers when repaired model output is intended.
    """
    if isinstance(data, bytes | bytearray):
        # One immutable copy (none for bytes), so the text and the number check below read the
        # same content even if a bytearray changes meanwhile.
        raw = bytes(data)
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            doc = raw.decode("utf-8", "replace")
            pos = len(raw[: exc.start].decode("utf-8", "replace"))
            raise JSONDecodeError(f"input is not valid UTF-8 ({exc.reason})", doc, pos) from None
    elif isinstance(data, str):
        text = data
        try:
            raw = text.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise JSONDecodeError(
                "str is not valid UTF-8: surrogates not allowed", text, exc.start
            ) from None
    else:
        raise TypeError(f"json_loads takes str, bytes or bytearray, not {type(data).__name__}")

    if text.startswith("\ufeff"):
        # The refusal ``json.loads`` makes before it reaches a decoder.
        raise JSONDecodeError("Unexpected UTF-8 BOM (decode using utf-8-sig)", text, 0)
    deep = _too_deep_at(text)
    if deep is not None:
        raise JSONDecodeError("array and object recursion depth exceeded", text, deep)
    masked = raw.translate(_NUMBER_MASK)
    if _LONG_DIGIT_RUN in masked or b"e000" in masked or b"e+000" in masked:
        decoder = _CHECKED_DECODER
    else:
        decoder = _PLAIN_DECODER
    try:
        result = decoder.decode(text)
    except _RefusedTokenError as exc:
        raise JSONDecodeError(exc.msg, text, _token_position(text, exc.token)) from None
    except json.JSONDecodeError as exc:
        raise JSONDecodeError(exc.msg, exc.doc, exc.pos) from None
    except RecursionError:
        # Below the bound only when the caller's own stack is already deep.
        raise JSONDecodeError("array and object recursion depth exceeded", text, 0) from None

    if _SURROGATE_ESCAPE.search(text) and _holds_surrogate(result):
        lone = _LONE_SURROGATE_ESCAPE.search(text)
        raise JSONDecodeError("unpaired surrogate in string", text, lone.start() if lone else 0)
    return result
