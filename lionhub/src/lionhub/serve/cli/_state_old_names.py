# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Report the message class names a state store holds that lionagi 2.0.0 no longer loads.

``li state report-old-names`` reads the configured store read-only and names each stored message
class the published 2.0.0 mapping rewrites, the name it becomes and how many messages carry it.
It changes nothing: files exported from the store are converted with
``python -m lionagi.migration convert``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from lionagi.migration.convert import Mapping
    from lionhub.state.db import StateDB

__all__ = ("OldName", "find_old_names")

# A message stores its class as a row of message_types, written from the lion_class of its
# metadata, so this one join counts every stored class name.
_QUERY = (
    "SELECT mt.lion_class, COUNT(m.id) FROM message_types mt "
    "JOIN messages m ON m.lion_class = mt.type_id GROUP BY mt.lion_class"
)


@dataclass(frozen=True)
class OldName:
    """A stored class name the mapping rewrites, its 2.0.0 name and its message count."""

    old: str
    new: str
    messages: int


async def find_old_names(db: StateDB, mapping: Mapping) -> list[OldName] | None:
    """The stored class names ``mapping`` rewrites, sorted by name.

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
            rows = (await conn.exec_driver_sql(_QUERY)).all()
    finally:
        with CancelScope(shield=True):
            await engine.dispose()
    found = []
    for name, count in rows:
        new = mapping.rewrite(name)
        if new is not None:
            found.append(OldName(old=name, new=new, messages=int(count)))
    return sorted(found, key=lambda row: row.old)
