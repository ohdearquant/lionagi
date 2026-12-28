# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""The YAML a model reads: tool results, instructions and their context.

It is written here and read by no program, so the writer knows only what such a text holds: text, numbers, `true`, `false`,
`null`, lists, and mappings with text or whole numbers as keys. For these it writes what PyYAML wrote in lionagi 1.x, byte
for byte, and the tests compare the two. Anything else is written in its place as JSON text, bytes as base64.
"""

from __future__ import annotations

import re
from base64 import b64encode
from typing import Any

from lionagi.ln import get_orjson_default, json_dumps, json_loads

__all__ = ("minimal_yaml",)

_BREAKS = "\n\x85\u2028\u2029"
_BREAK = re.compile(f"[{_BREAKS}]")
_LINE = re.compile(f"[^{_BREAKS}]+")
# What a text cannot hold outside double quotes.
_SPECIAL = re.compile(
    "[^\n\x20-\x7e\x85\xa0-\ud7ff\ue000-\ufefe\uff00-\ufffd\U00010000-\U0010fffe]"
)
# What makes a reader take a text for something else than plain text: an indicator at the beginning, or `: ` or ` #` inside.
_INDICATOR = re.compile(
    r"""\A(?:---|\.\.\.|[#,\[\]{}&*!|>'"%@`]|[?-](?:[ \t]|\Z))|:(?:[ \t]|\Z)|(?<=[ \t])\#"""
)
# A text that a reader takes for a boolean, a number, null, a date, `<<` or `=`.
_NOT_TEXT = re.compile(
    r"""(?:yes|Yes|YES|no|No|NO|true|True|TRUE|false|False|FALSE|on|On|ON|off|Off|OFF
    |[-+]?[0-9][0-9_]*\.[0-9_]*(?:[eE][-+][0-9]+)?
    |\.[0-9][0-9_]*(?:[eE][-+][0-9]+)?
    |[-+]?[0-9][0-9_]*(?::[0-5]?[0-9])+\.[0-9_]*
    |[-+]?\.(?:inf|Inf|INF)|\.(?:nan|NaN|NAN)
    |[-+]?0b[0-1_]+|[-+]?0[0-7_]+|[-+]?(?:0|[1-9][0-9_]*)|[-+]?0x[0-9a-fA-F_]+
    |[-+]?[1-9][0-9_]*(?::[0-5]?[0-9])+
    |<<|=|~|null|Null|NULL
    |[0-9]{4}-[0-9]{2}-[0-9]{2}
    |[0-9]{4}-[0-9]{1,2}-[0-9]{1,2}(?:[Tt]|[ \t]+)[0-9]{1,2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]*)?
     (?:[ \t]*(?:Z|[-+][0-9]{1,2}(?::[0-9]{2})?))?)""",
    re.VERBOSE,
)
# What a literal block cannot hold as it is: control characters other than tab and line feed, the carriage return, which
# ends a line for a reader, and the next-line character, which a reader turns into a line feed.
_NOT_IN_A_BLOCK = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\ud800-\udfff\ufeff\ufffe\uffff]")
# Whitespace at the end, other than line feeds. The callers strip the document, and a block at its end would lose it.
_ENDS_IN_SPACE = re.compile(r"[^\S\n]\n*\Z")
_ESCAPED = re.compile(
    r"[^\x20\x21\x23-\x5b\x5d-\x7e\xa0-\u2027\u202a-\ud7ff\ue000-\ufefe\uff00-\ufffd]"
)
_ESCAPES = {
    "\0": "\\0",
    "\x07": "\\a",
    "\x08": "\\b",
    "\t": "\\t",
    "\n": "\\n",
    "\x0b": "\\v",
    "\x0c": "\\f",
    "\r": "\\r",
    "\x1b": "\\e",
    '"': '\\"',
    "\\": "\\\\",
    "\x85": "\\N",
    "\u2028": "\\L",
    "\u2029": "\\P",
}
_LONGEST_KEY = 122  # a longer one is written after a `?`, on a line of its own
# A block that keeps the empty lines at its end. When it ends the document, `...` has to say so.
_KEEPS_ITS_END = re.compile(r" ?\|2?\+\n")
_as_json = get_orjson_default(
    order=[bytes],
    additional={bytes: lambda data: b64encode(data).decode()},
    deterministic_sets=True,
)


def minimal_yaml(value: Any, *, drop_empties: bool = True) -> str:
    """`value` as YAML in block style. A text is read as JSON first.

    `drop_empties` leaves out what is None, blank or an empty collection, at every depth.
    """
    if isinstance(value, str):
        value = json_loads(value)
    if drop_empties:
        value = _prune(value)
    out: list[str] = []
    if _is_mapping(value) and value:
        _mapping(value, 0, out)
    elif isinstance(value, list | tuple) and value:
        _sequence(value, 0, out)
    else:
        out.append(_scalar(value, 2))
        if out[0][0] not in "|'\"[{":
            out.append("...\n")
    if _KEEPS_ITS_END.match(out[-1]):
        out.append("...\n")
    return "".join(out)


def _is_mapping(value: Any) -> bool:
    return isinstance(value, dict) and all(type(key) in (str, int) for key in value)


def _mapping(value: dict[str | int, Any], column: int, out: list[str], begun: bool = False) -> None:
    """One entry on each line from `column`. `begun`: the first one follows an indicator on the same line."""
    pad = " " * column
    for key, held in value.items():
        if not begun:
            out.append(pad)
        begun = False
        if type(key) is int:
            out.append(f"{key}:")
            _held(held, column, out, own_line=True)
        elif key and len(key) <= _LONGEST_KEY and not _BREAK.search(key):
            out.append(_line(key) + ":")
            _held(held, column, out, own_line=True)
        else:
            out.append("? " + _text(key, column + 2) + pad + ":")
            _held(held, column, out)


def _sequence(value: list | tuple, column: int, out: list[str], begun: bool = False) -> None:
    pad = " " * column + "-"
    for held in value:
        out.append("-" if begun else pad)
        begun = False
        _held(held, column, out)


def _held(value: Any, column: int, out: list[str], own_line: bool = False) -> None:
    """What an indicator at `column` holds. `own_line`: a collection begins on the next line, and a list in the same column."""
    if value and isinstance(value, list | tuple):
        out.append("\n" if own_line else " ")
        _sequence(value, column if own_line else column + 2, out, not own_line)
    elif value and _is_mapping(value):
        out.append("\n" if own_line else " ")
        _mapping(value, column + 2, out, not own_line)
    else:
        out.append(" " + _scalar(value, column + 2))


def _scalar(value: Any, column: int) -> str:
    """`value` with the end of its line. `column` is where the lines of a block begin."""
    kind = type(value)
    if kind is str:
        return _text(value, column)
    if value is None:
        return "null\n"
    if kind is bool:
        return "true\n" if value else "false\n"
    if kind is int:
        return f"{value}\n"
    if kind is float:
        return _number(value) + "\n"
    return json_dumps(value, default=_as_json, allow_non_str_keys=True) + "\n"


def _number(value: float) -> str:
    if value != value:
        return ".nan"
    if value in (float("inf"), float("-inf")):
        return ".inf" if value > 0 else "-.inf"
    text = repr(value)
    # YAML 1.1 reads 1e+16 as a text, and 1.0e+16 as a number.
    return text if "." in text else text.replace("e", ".0e", 1)


def _text(text: str, column: int) -> str:
    if not _BREAK.search(text):
        return _line(text) + "\n"
    if "\n" not in text or _NOT_IN_A_BLOCK.search(text) or _ENDS_IN_SPACE.search(text):
        return _quoted(text) + "\n"
    begins = "2" if text[0] in " " + _BREAKS else ""
    if text[-1] not in _BREAKS:
        ends, last = "-", "\n"
    else:
        ends, last = "+" if len(text) == 1 or text[-2] in _BREAKS else "", ""
    return f"|{begins}{ends}\n" + _LINE.sub(" " * column + r"\g<0>", text) + last


def _line(text: str) -> str:
    """A text without a line break: as it is, or in the quotes it needs."""
    if _SPECIAL.search(text):
        return _quoted(text)
    if (
        not text
        or text[0] == " "
        or text[-1] == " "
        or _INDICATOR.search(text)
        or _NOT_TEXT.fullmatch(text)
    ):
        return "'" + text.replace("'", "''") + "'"
    return text


def _quoted(text: str) -> str:
    return '"' + _ESCAPED.sub(_escape, text) + '"'


def _escape(match: re.Match[str]) -> str:
    char = match[0]
    if char in _ESCAPES:
        return _ESCAPES[char]
    code = ord(char)
    return (
        f"\\x{code:02X}"
        if code <= 0xFF
        else f"\\u{code:04X}"
        if code <= 0xFFFF
        else f"\\U{code:08X}"
    )


def _is_empty(x: Any) -> bool:
    """True for None, blank strings, and empty containers; keeps 0 and False."""
    if x is None:
        return True
    if isinstance(x, str):
        return x.strip() == ""
    if isinstance(x, dict):
        return len(x) == 0
    if isinstance(x, (list, tuple, set)):
        return len(x) == 0
    # Keep numbers (including 0) and booleans (including False)
    return False


def _prune(x: Any) -> Any:
    """Recursively remove empty leaves and empty containers produced thereby."""
    if isinstance(x, dict):
        pruned = {k: _prune(v) for k, v in x.items() if not _is_empty(v)}
        # Remove keys that became empty after recursion
        return {k: v for k, v in pruned.items() if not _is_empty(v)}
    if isinstance(x, list):
        pruned_list = [_prune(v) for v in x if not _is_empty(v)]
        return [v for v in pruned_list if not _is_empty(v)]
    if isinstance(x, tuple):
        pruned_list = [_prune(v) for v in x if not _is_empty(v)]
        return tuple(v for v in pruned_list if not _is_empty(v))
    if isinstance(x, set):
        pruned_set = {_prune(v) for v in x if not _is_empty(v)}
        return {v for v in pruned_set if not _is_empty(v)}
    return x
