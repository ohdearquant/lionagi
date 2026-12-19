# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""The live entities and links a registered consumer's owed terminal facts require."""

import logging
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from typing import Literal

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection


class _DeliveryReadError(RuntimeError):
    """Roll back this prune unit and keep every candidate whose debt is unknown."""

    def __init__(self, count: int):
        super().__init__("terminal delivery state could not be read")
        self.count = count


@contextmanager
def _checking_delivery(kind: str, count: int) -> Iterator[None]:
    """Handle only the debt read. Other failures retain their own transaction semantics."""
    try:
        yield
    except SQLAlchemyError as exc:
        logging.getLogger(__name__).warning(
            "Retaining %d %s candidates because terminal delivery state could not be read (%s)",
            count,
            kind,
            type(exc).__name__,
        )
        raise _DeliveryReadError(count) from exc


def _id_batches(ids: Sequence[str]) -> Iterator[tuple[str, dict[str, str]]]:
    for start in range(0, len(ids), 500):
        params = {f"id{i}": value for i, value in enumerate(ids[start : start + 500])}
        yield ", ".join(f":{key}" for key in params), params


async def _lock_rows(
    conn: AsyncConnection, table: str, key: str, binds: str, values: dict[str, str]
) -> None:
    # Only the fixed relations below and generated bind names enter the SQL text.
    # Return one scalar even if a root has many linked rows.
    sql = (
        f"SELECT COUNT(*) FROM (SELECT id FROM {table} WHERE {key} IN ({binds})"  # noqa: S608
        ' ORDER BY id COLLATE "C" FOR UPDATE) AS locked'
    )
    await conn.execute(text(sql), values)


async def _lock_session_resolvers(conn: AsyncConnection, session_ids: Sequence[str]) -> None:
    """Stabilize linked PostgreSQL transition producers before taking the delivery locks.

    Caller holds the session rows FOR UPDATE, which fences new play attachments.
    Locking the invocation in turn fences new schedule-run attachments. SQLite already
    owns its writer reservation. All locks end with the caller's prune transaction.
    """
    if conn.dialect.name != "postgresql":
        return
    invocation_ids = set()
    for binds, values in _id_batches(session_ids):
        await _lock_rows(conn, "plays", "session_id", binds, values)
        sql = (
            f"SELECT DISTINCT invocation_id FROM sessions WHERE id IN ({binds})"  # noqa: S608
            " AND invocation_id IS NOT NULL"
        )
        rows = await conn.execute(text(sql), values)
        invocation_ids.update(r[0] for r in rows.fetchall())
    # Different sets of sessions can share invocations. Acquire the parents in one
    # global order before their children, including across bind batches.
    invocations = sorted(invocation_ids)
    for relation, key in (("invocations", "id"), ("schedule_runs", "invocation_id")):
        for binds, values in _id_batches(invocations):
            await _lock_rows(conn, relation, key, binds, values)


async def _lock_delivery_writes(
    conn: AsyncConnection, *, on_consumer_lock: Callable[[], None] | None = None
) -> None:
    if conn.dialect.name == "postgresql":
        await conn.execute(text("LOCK TABLE terminal_consumers IN SHARE MODE"))
        if on_consumer_lock is not None:
            on_consumer_lock()
        await conn.execute(text("LOCK TABLE terminal_deliveries IN SHARE ROW EXCLUSIVE MODE"))


def _owed_retention_sql(kind: Literal["session", "schedule_run"], candidate_ids: str) -> str:
    """Return owed root IDs for an internal bounded bind list or a staged ID query."""
    if kind == "session":
        roots = "SELECT id, invocation_id FROM sessions"
        owners = (
            "SELECT id, 'session', id FROM roots"
            " UNION ALL SELECT r.id, 'play', p.id FROM roots r JOIN plays p ON p.session_id = r.id"
            " UNION ALL SELECT id, 'invocation', invocation_id FROM roots WHERE invocation_id IS NOT NULL"
            " UNION ALL SELECT r.id, 'schedule_run', sr.id FROM roots r"
            " JOIN schedule_runs sr ON sr.invocation_id = r.invocation_id"
        )
    elif kind == "schedule_run":
        roots = "SELECT id FROM schedule_runs"
        owners = "SELECT id, 'schedule_run', id FROM roots"
    else:
        raise ValueError(f"Unsupported terminal delivery retention root {kind!r}")
    return (
        f"WITH roots AS ({roots} WHERE id IN ({candidate_ids})"  # noqa: S608
        " AND EXISTS (SELECT 1 FROM terminal_consumers WHERE retired_at IS NULL)),"
        f" required(root_id, kind, entity_id) AS ({owners})"
        " SELECT DISTINCT r.root_id FROM required r WHERE EXISTS ("
        " SELECT 1 FROM status_transitions st WHERE st.entity_type = r.kind"
        " AND st.entity_id = r.entity_id AND st.delivery_eligible IS TRUE"
        " AND EXISTS (SELECT 1 FROM terminal_consumers tc WHERE tc.retired_at IS NULL"
        " AND NOT EXISTS (SELECT 1 FROM terminal_deliveries td"
        " WHERE td.transition_id = st.id AND td.consumer = tc.name)))"
    )


async def _owed_retention_roots(
    conn: AsyncConnection, kind: Literal["session", "schedule_run"], ids: Sequence[str]
) -> set[str]:
    held = set()
    with _checking_delivery(kind, len(ids)):
        for binds, values in _id_batches(ids):
            rows = await conn.execute(text(_owed_retention_sql(kind, binds)), values)
            held.update(r[0] for r in rows.fetchall())
    return held
