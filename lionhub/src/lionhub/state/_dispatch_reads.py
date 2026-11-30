# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Read the native dispatch outbox and the lifecycle history for its rows."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import AsyncConnection

from lionagi.ln.concurrency import CancelScope
from lionhub.state.db import StateDB, state_db_known_absent
from lionhub.state.engine import make_engine


@asynccontextmanager
async def dispatch_snapshot():
    """Read the configured store without creating it or applying a schema."""
    db = StateDB(readonly=True)
    if state_db_known_absent() or db.path == Path(":memory:"):
        yield None
        return
    if db.dialect == "sqlite":
        async with db, db.read_snapshot() as connection:
            has_outbox = await connection.run_sync(
                lambda conn: inspect(conn).has_table("dispatch_outbox")
            )
            yield connection if has_outbox else None
        return
    # The native PostgreSQL engine handles DSN/SSL options. An ordinary StateDB
    # open also runs schema setup; this read needs only a repeatable snapshot.
    engine = make_engine(db.url)
    try:
        async with engine.begin() as connection:
            await connection.exec_driver_sql(
                "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
            )
            yield connection
    finally:
        with CancelScope(shield=True):
            await engine.dispose()


async def dispatch_rows(
    connection: AsyncConnection,
    *,
    dispatch_id: str | None = None,
    status: str | None = None,
    reason: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    predicates = []
    params: dict[str, Any] = {"lim": limit}
    if dispatch_id is not None:
        predicates.append("d.id = :id")
        params["id"] = dispatch_id
    if status:
        predicates.append("d.status = :status")
        params["status"] = status
    if reason is not None:
        predicates.append("current_transition.reason_code = :reason")
        params["reason"] = reason
    where = " WHERE " + " AND ".join(predicates) if predicates else ""
    query = (
        "SELECT d.*, current_transition.reason_code AS current_reason FROM dispatch_outbox d "  # noqa: S608 -- fixed predicates, bound values
        "LEFT JOIN status_transitions current_transition ON current_transition.id = ("
        "SELECT t.id FROM status_transitions t WHERE t.entity_type = 'dispatch' "
        "AND t.entity_id = d.id ORDER BY t.created_at DESC, t.id DESC LIMIT 1)"
        + where
        + " ORDER BY d.created_at DESC LIMIT :lim"
    )
    rows = [dict(row) for row in (await connection.execute(text(query), params)).mappings()]
    for row in rows:
        if isinstance(row["payload"], str):
            row["payload"] = json.loads(row["payload"])
    return rows


async def dispatch_history(connection: AsyncConnection, dispatch_id: str) -> list[dict[str, Any]]:
    query = text(
        "SELECT * FROM status_transitions WHERE entity_type = 'dispatch' AND entity_id = :id "
        "ORDER BY created_at DESC, id DESC"
    )
    history = [
        dict(row) for row in (await connection.execute(query, {"id": dispatch_id})).mappings()
    ]
    for transition in history:
        for field in ("metadata", "evidence_refs"):
            if isinstance(transition[field], str):
                transition[field] = json.loads(transition[field])
    return history
