# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""TOML text of a settings document, which ``tomllib`` reads back as the same values.

The standard library reads TOML and does not write it. ``lionagi.migration.convert`` holds the same
writer, word for word, because it runs as a file by itself; a test keeps the two the same.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from datetime import date, datetime, time
from typing import Any

__all__ = ("toml_text",)

_BARE_KEY = re.compile(r"[A-Za-z0-9_-]+")


def _quoted(text: str) -> str:
    # A JSON string is a TOML string but for one character that TOML wants escaped.
    return json.dumps(text, ensure_ascii=False).replace("\x7f", "\\u007f")


def _key(path: tuple[str, ...]) -> str:
    return ".".join(part if _BARE_KEY.fullmatch(part) else _quoted(part) for part in path)


def _inline(value: Any, path: tuple[str, ...]) -> str:
    match value:
        case bool():
            return "true" if value else "false"
        case str():
            return _quoted(value)
        case int():
            if not -(2**63) <= value < 2**63:
                raise ValueError(f"{_key(path)}: {value} is beyond the 64 bits of a TOML integer")
            return repr(value)
        case float():
            return repr(value)
        case datetime() | date() | time():
            return value.isoformat()
        case list():
            return f"[{', '.join(_inline(item, path) for item in value)}]"
        case dict():
            _check_keys(value, path)
            rows = [f"{_key((k,))} = {_inline(item, (*path, k))}" for k, item in value.items()]
            return f"{{ {', '.join(rows)} }}" if rows else "{}"
    raise ValueError(f"{_key(path)}: TOML has no form for {type(value).__name__}")


def _check_keys(table: dict[Any, Any], path: tuple[str, ...]) -> None:
    for key in table:
        if not isinstance(key, str):
            raise ValueError(f"{_key(path) or 'the file'}: the key {key!r} is not text")


def _table_lines(table: dict[str, Any], path: tuple[str, ...]) -> Iterator[str]:
    """The lines of one table: its plain values first, as TOML asks, and then the tables in it."""
    _check_keys(table, path)
    inner = []
    for key, value in table.items():
        here = (*path, key)
        if isinstance(value, dict):
            inner.append((here, value, "[{}]"))
        elif isinstance(value, list) and value and all(isinstance(v, dict) for v in value):
            inner.extend((here, item, "[[{}]]") for item in value)
        else:
            yield f"{_key((key,))} = {_inline(value, here)}"
    for here, value, header in inner:
        yield ""
        yield header.format(_key(here))
        yield from _table_lines(value, here)


def toml_text(document: dict[str, Any]) -> str:
    """``document`` as TOML text that ``tomllib`` reads back as an equal document.

    Raises ``ValueError``, naming the key, for a value TOML has no form for, such as ``None``.
    """
    return "\n".join(_table_lines(document, ())).lstrip("\n") + ("\n" if document else "")
