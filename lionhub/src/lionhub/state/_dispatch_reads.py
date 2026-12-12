# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Read the native dispatch outbox and the lifecycle history for its rows."""

from __future__ import annotations

import json
from collections.abc import Callable
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext
from functools import cache
from pathlib import Path
from typing import Any

from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from lionagi.ln.concurrency import CancelScope
from lionhub.state.db import StateDB, state_db_known_absent
from lionhub.state.engine import make_engine


@asynccontextmanager
async def _dispatch_read_engines():
    """Keep one PostgreSQL engine per configured store for this daemon lifespan."""
    close = AsyncExitStack()

    @cache
    def engine_for(url: str) -> AsyncEngine:
        engine = make_engine(url)
        close.push_async_callback(engine.dispose)
        return engine

    try:
        yield engine_for
    finally:
        with CancelScope(shield=True):
            await close.aclose()


async def _outbox_connection(connection: AsyncConnection) -> AsyncConnection | None:
    present = await connection.run_sync(lambda conn: inspect(conn).has_table("dispatch_outbox"))
    return connection if present else None


@asynccontextmanager
async def dispatch_snapshot(engine_for: Callable[[str], AsyncEngine] | None = None):
    """Read the configured store without creating it or applying a schema."""
    async with _configured_snapshot(engine_for) as connection:
        yield await _outbox_connection(connection) if connection is not None else None


@asynccontextmanager
async def _configured_snapshot(engine_for: Callable[[str], AsyncEngine] | None = None):
    """Open a read-only snapshot independently of which tables the caller needs."""
    db = StateDB(readonly=True)
    if state_db_known_absent() or db.path == Path(":memory:"):
        yield None
        return
    if db.dialect == "sqlite":
        async with db, db.read_snapshot() as connection:
            yield connection
        return
    # A writable StateDB open initializes schema. Borrow only the native engine
    # and acquire a new read-only snapshot for this request.
    pool = _dispatch_read_engines() if engine_for is None else nullcontext(engine_for)
    async with pool as get_engine, get_engine(db.url).begin() as connection:
        await connection.exec_driver_sql(
            "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
        )
        yield connection


async def dispatch_rows(
    connection: AsyncConnection,
    *,
    dispatch_id: str | None = None,
    status: str | None = None,
    reason: str | None = None,
    limit: int = 50,
    summary_only: bool = False,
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
    columns = (
        "d.id, d.kind, d.deliver_to, d.status, d.attempt, d.max_attempts, d.next_attempt_at, "
        "d.ack_required, d.dedup_key, d.session_id, d.schedule_run_id, d.last_error, "
        "d.created_at, d.expires_at, d.updated_at"
        if summary_only
        else "d.*"
    )
    order = "d.created_at DESC, d.id" if summary_only else "d.created_at DESC"
    query = (
        f"SELECT {columns}, current_transition.reason_code AS current_reason FROM dispatch_outbox d "  # noqa: S608 -- fixed predicates, bound values
        "LEFT JOIN status_transitions current_transition ON current_transition.id = ("
        "SELECT t.id FROM status_transitions t WHERE t.entity_type = 'dispatch' "
        "AND t.entity_id = d.id ORDER BY t.created_at DESC, t.id DESC LIMIT 1)"
        + where
        + f" ORDER BY {order} LIMIT :lim"
    )
    rows = [dict(row) for row in (await connection.execute(text(query), params)).mappings()]
    if not summary_only:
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
