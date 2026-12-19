# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Report the message class names a state store holds that lionagi 2.0.0 no longer loads.

``li state report-old-names`` reads the configured store read-only and names each stored message
class the published 2.0.0 mapping rewrites, where it is stored, the name it becomes and how many
messages carry it there. It changes nothing: files exported from the store are converted with
``python -m lionagi.migration convert``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from lionagi.migration.convert import Mapping
    from lionhub.state.db import StateDB

__all__ = ("OldName", "find_old_names")

TYPE_COLUMN = "message_types.lion_class"
METADATA_COLUMN = "messages.node_metadata.lion_class"

# A message names its class twice: the message_types row its lion_class column points at, and
# the lion_class key of its node_metadata JSON, which the row is created from on insert. Each
# place is counted on its own, so a store where the two disagree shows both. Every
# message_types row is listed, one no message points at with a count of 0, since the column
# still holds the name.
_TYPE_QUERY = (
    "SELECT mt.lion_class, COUNT(m.id) FROM message_types mt "
    "LEFT JOIN messages m ON m.lion_class = mt.type_id GROUP BY mt.lion_class"
)
# SQLite stores node_metadata as text and raises on JSON functions over malformed text, so the
# key is read only when the value is valid JSON. PostgreSQL's json column refuses malformed text
# at insert. A value that is not an object, or has no such key, yields NULL in both dialects.
_METADATA_QUERY = {
    "sqlite": (
        "SELECT name, COUNT(*) FROM (SELECT CASE WHEN json_valid(node_metadata) "
        "THEN json_extract(node_metadata, '$.lion_class') END AS name FROM messages) "
        "WHERE name IS NOT NULL GROUP BY name"
    ),
    "postgresql": (
        "SELECT node_metadata::jsonb->>'lion_class' AS name, COUNT(*) FROM messages "
        "WHERE node_metadata::jsonb->>'lion_class' IS NOT NULL GROUP BY name"
    ),
}


@dataclass(frozen=True)
class OldName:
    """A stored class name the mapping rewrites, where it is stored, its 2.0.0 name and how
    many messages carry it there."""

    column: str
    old: str
    new: str
    messages: int


async def find_old_names(db: StateDB, mapping: Mapping) -> list[OldName] | None:
    """The stored class names ``mapping`` rewrites, sorted by column and name.

    Returns None when the store does not exist or has no schema yet. A SQLite store is opened
    read-only; a PostgreSQL store is read in a read-only transaction. Nothing is written either
    way, and the store's schema is not migrated.
    """
    from lionagi.ln.concurrency import CancelScope
    from lionhub.state.engine import make_engine, make_readonly_engine

    inspected = await db._inspect_schema_version()
    if inspected["status"] in ("missing", "uninitialized"):
        return None
    engine = make_readonly_engine(db.url) if db.dialect == "sqlite" else make_engine(db.url)
    try:
        async with engine.begin() as conn:
            if db.dialect == "sqlite":
                await conn.exec_driver_sql("BEGIN")
            else:
                await conn.exec_driver_sql(
                    "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
                )
            counted = {
                TYPE_COLUMN: (await conn.exec_driver_sql(_TYPE_QUERY)).all(),
                METADATA_COLUMN: (await conn.exec_driver_sql(_METADATA_QUERY[db.dialect])).all(),
            }
    finally:
        with CancelScope(shield=True):
            await engine.dispose()
    found = []
    for column, rows in counted.items():
        for name, count in rows:
            new = mapping.rewrite(name) if isinstance(name, str) else None
            if new is not None:
                found.append(OldName(column=column, old=name, new=new, messages=int(count)))
    return sorted(found, key=lambda row: (row.column, row.old))
