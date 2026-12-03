# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Write keys inside a JSON column in the UPDATE itself, on SQLite and PostgreSQL.

A JSON column with more than one writer loses a write when each writer reads the whole
value, changes its key and writes the whole value back: the second write puts back what the
first replaced. These expressions set or append one key in the statement that writes the row,
so two writers that touch different keys both keep theirs.

A path is a tuple of object keys and array indexes. Keys are checked against a plain
identifier pattern before they are spelled into a path, and every value is bound as JSON text.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

__all__ = ("append_sql", "set_paths_sql")

_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")

Path = Sequence["str | int"]


def _checked(path: Path) -> tuple[str | int, ...]:
    parts = tuple(path)
    if not parts:
        raise ValueError("a JSON path needs at least one key")
    for part in parts:
        if isinstance(part, bool) or not isinstance(part, (str, int)):
            raise ValueError(f"JSON path part {part!r} is neither a key nor an index")
        if isinstance(part, int) and part < 0:
            raise ValueError(f"JSON path index {part} is negative")
        if isinstance(part, str) and not _KEY.match(part):
            raise ValueError(f"JSON path key {part!r} is not a plain identifier")
    if not isinstance(parts[0], str):
        raise ValueError("a JSON path starts with an object key")
    return parts


def _sqlite_path(parts: tuple[str | int, ...]) -> str:
    text = "$"
    for part in parts:
        text += f"[{part}]" if isinstance(part, int) else f".{part}"
    return text


def _pg_path(parts: tuple[str | int, ...], name: str, params: dict[str, Any]) -> str:
    elements = []
    for depth, part in enumerate(parts):
        key = f"{name}_{depth}"
        params[key] = str(part)
        elements.append(f"CAST(:{key} AS text)")
    return "ARRAY[{}]".format(", ".join(elements))


def set_paths_sql(
    dialect: str, column: str, values: Mapping[tuple[str | int, ...], Any], *, prefix: str
) -> tuple[str, dict[str, Any]]:
    """*column* with each path in *values* set to its value, and the parameters to bind.

    The parent of each path must already exist; the last key is created when absent.
    """
    if not values:
        raise ValueError("set_paths_sql needs at least one path")
    params: dict[str, Any] = {}
    if dialect == "postgresql":
        expr = f"CAST({column} AS jsonb)"
        for index, (path, value) in enumerate(values.items()):
            at = _pg_path(_checked(path), f"{prefix}_k{index}", params)
            params[f"{prefix}_v{index}"] = json.dumps(value)
            expr = f"jsonb_set({expr}, {at}, CAST(:{prefix}_v{index} AS jsonb), true)"
        return f"CAST({expr} AS json)", params
    pieces = []
    for index, (path, value) in enumerate(values.items()):
        params[f"{prefix}_p{index}"] = _sqlite_path(_checked(path))
        params[f"{prefix}_v{index}"] = json.dumps(value)
        pieces.append(f":{prefix}_p{index}, json(:{prefix}_v{index})")
    return f"json_set({column}, {', '.join(pieces)})", params


def append_sql(
    dialect: str, column: str, path: Path, value: Any, *, prefix: str
) -> tuple[str, dict[str, Any]]:
    """*column* with *value* appended to the array at *path*, created empty when absent."""
    parts = _checked(path)
    params: dict[str, Any] = {f"{prefix}_v": json.dumps(value)}
    if dialect == "postgresql":
        at = _pg_path(parts, f"{prefix}_k", params)
        doc = f"CAST({column} AS jsonb)"
        expr = (
            f"jsonb_set({doc}, {at}, COALESCE({doc} #> {at}, '[]'::jsonb)"
            f" || jsonb_build_array(CAST(:{prefix}_v AS jsonb)), true)"
        )
        return f"CAST({expr} AS json)", params
    params[f"{prefix}_p"] = _sqlite_path(parts)
    current = f"COALESCE(json_extract({column}, :{prefix}_p), json_array())"
    expr = (
        f"json_set({column}, :{prefix}_p, "
        f"json(json_insert(json({current}), '$[#]', json(:{prefix}_v))))"
    )
    return expr, params
