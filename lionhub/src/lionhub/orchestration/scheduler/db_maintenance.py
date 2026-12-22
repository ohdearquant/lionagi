# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""DB maintenance helpers — checkpoint, prune, vacuum, size alert for Studio."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import bindparam, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

from lionagi._errors import LionError
from lionagi.ln.concurrency import run_sync
from lionhub.orchestration._prune_lineage import (
    _non_array_progression_sql,
    _progression_members,
    _prune_lineage_refs_sql,
    _prune_temp_table,
    _retained_message_ids_sql,
)
from lionhub.orchestration.scheduler.retention_archive import archive_chunk_id, write_archive_chunk
from lionhub.state.db import (
    _NO_UNCONFIRMED_CLI_WORKERS,
    StateDB,
    _locked_cli_worker_prune_candidates,
    state_db_file,
    state_db_known_absent,
)
from lionhub.state.lifecycle._retention import (
    _DeliveryReadError,
    _lock_delivery_writes,
    _lock_session_resolvers,
    _owed_retention_roots,
)

_log = logging.getLogger("lionagi.studio.services.db_maintenance")

_SQL_IN_CHUNK = 500  # placeholder bound for a single IN-list statement; not a transaction boundary


def _q(sql: str, params: Sequence[Any]) -> tuple[Any, dict[str, Any]]:
    """Translate qmark SQL + positional params to a bound ``text()`` + named dict."""
    s, p = StateDB._to_named(sql, tuple(params))
    return text(s), p


async def _exec_chunked(
    conn: AsyncConnection,
    sql_prefix: str,
    ids: Sequence[str],
    extra_params: Sequence[Any] = (),
    suffix: str = "",
    suffix_params: Sequence[Any] = (),
) -> int:
    """Execute *sql_prefix* + ' IN (?,?,...)' + *suffix* for *ids* in chunks.

    *sql_prefix* must end just before the IN clause. *suffix* is appended after
    it, for a condition that has to be part of the statement itself rather than
    checked beforehand. Returns total rowcount.
    """
    total = 0
    for i in range(0, len(ids), _SQL_IN_CHUNK):
        chunk = ids[i : i + _SQL_IN_CHUNK]
        ph = ", ".join("?" * len(chunk))
        result = await conn.execute(
            *_q(f"{sql_prefix} IN ({ph}){suffix}", (*extra_params, *chunk, *suffix_params))  # noqa: S608
        )
        total += result.rowcount
    return total


async def _fetch_chunked(
    conn: AsyncConnection,
    sql_prefix: str,
    ids: Sequence[str],
    extra_params: Sequence[Any] = (),
    *,
    fetch_mappings: bool = False,
    suffix: str = "",
) -> list[Any]:
    """SELECT *sql_prefix* + ' IN (?,?,...)' for *ids* in chunks; returns flat list.

    With *fetch_mappings*, rows come back as plain ``dict`` (via
    ``.mappings()``) instead of tuples — used when the caller needs full,
    column-named rows (e.g. to archive them) rather than a single column.
    """
    results: list[Any] = []
    for i in range(0, len(ids), _SQL_IN_CHUNK):
        chunk = ids[i : i + _SQL_IN_CHUNK]
        ph = ", ".join("?" * len(chunk))
        result = await conn.execute(
            *_q(f"{sql_prefix} IN ({ph}){suffix}", (*extra_params, *chunk))  # noqa: S608
        )
        if fetch_mappings:
            results.extend(dict(r) for r in result.mappings().all())
        else:
            results.extend(result.fetchall())
    return results


class PruneRaceError(LionError):
    """A session stopped being terminal partway through pruning its history.

    The prune holds every candidate row locked for the length of its
    transaction, so this cannot happen through the lock; it is raised as a
    post-condition, and raising it abandons the transaction rather than
    committing a session that kept its row and lost its associations.
    """


# Statuses that are safe to prune (process is definitively done).
_TERMINAL_SESSION_STATUSES = (
    "completed",
    "completed_empty",
    "failed",
    "timed_out",
    "aborted",
    "cancelled",
)
# Not db.TERMINAL_RUN_STATUSES: that set answers whether a fire consumed
# budget, so it excludes "skipped". A skipped run never fired and is still
# finished, so it is still prunable.
_TERMINAL_RUN_STATUSES = ("completed", "failed", "skipped", "cancelled", "timed_out")


def _run_retention_predicate(cutoff: float) -> tuple[str, tuple[Any, ...]]:
    """What makes a schedule_run prunable, mirroring the session predicate shape."""
    placeholders = ", ".join("?" * len(_TERMINAL_RUN_STATUSES))
    return (
        f"status IN ({placeholders}) AND fired_at <= ?",
        (*_TERMINAL_RUN_STATUSES, cutoff),
    )


_DISPATCH_SUCCESS_STATUSES = ("delivered", "acked")
_DISPATCH_DEAD_LETTER_STATUSES = ("dead_letter", "expired")


def _dispatch_retention_predicate(
    success_cutoff: float, dead_letter_cutoff: float
) -> tuple[str, tuple[Any, ...]]:
    """What makes a dispatch_outbox row prunable: two disjoint status/window classes.

    pending/delivering never qualify because neither status appears in either
    branch of this OR.
    """
    success_ph = ", ".join("?" * len(_DISPATCH_SUCCESS_STATUSES))
    dl_ph = ", ".join("?" * len(_DISPATCH_DEAD_LETTER_STATUSES))
    return (
        f"((status IN ({success_ph}) AND updated_at <= ?)"
        f" OR (status IN ({dl_ph}) AND updated_at <= ?))",
        (
            *_DISPATCH_SUCCESS_STATUSES,
            success_cutoff,
            *_DISPATCH_DEAD_LETTER_STATUSES,
            dead_letter_cutoff,
        ),
    )


def _session_retention_predicate(cutoff: float) -> tuple[str, tuple[Any, ...]]:
    """What makes a session prunable (terminal status AND no activity since
    *cutoff*), as a reusable SQL fragment + params -- the prune selects
    candidates with it, then rechecks under lock with an id restriction
    using the exact same fragment, so a drifted second spelling can't widen
    the set past what selection already decided to spare."""
    placeholders = ", ".join("?" * len(_TERMINAL_SESSION_STATUSES))
    return (
        f"status IN ({placeholders}) AND updated_at <= ?",
        (*_TERMINAL_SESSION_STATUSES, cutoff),
    )


def _wal_bytes_now() -> int | None:
    """Size of the store's WAL sidecar at this moment, or None if unmeasurable.

    ``None`` means the question does not apply or could not be answered: a
    server-backed or in-memory store has no sidecar, and a file we are not
    allowed to stat gives no size. A missing sidecar beside a real store file
    is 0 rather than None, because that is a genuine answer: SQLite removes
    the WAL on a clean close and on a successful TRUNCATE checkpoint, and both
    mean there is nothing there to drain.
    """
    path = state_db_file()
    if path is None:
        return None
    try:
        return path.with_name(path.name + "-wal").stat().st_size
    except FileNotFoundError:
        return 0
    except OSError:
        return None


async def checkpoint_state_db(
    mode: str = "TRUNCATE",
    *,
    actor: str = "studio_db_maintenance",
) -> dict[str, Any]:
    """Run ``PRAGMA wal_checkpoint(<mode>)`` and write an audit event.
    Returns the PRAGMA result (busy, log_pages, checkpointed) plus
    ``wal_bytes_before`` (read before the connection opens) and
    ``elapsed_ms`` (covers opening the connection too). For TRUNCATE, all
    three PRAGMA counters read zero on success regardless of how much was
    drained -- that is the success signature, not evidence of nothing to do.
    Written only after the checkpoint returns, so a hung checkpoint leaves no
    row at all rather than a slow one. See studio.md."""
    if state_db_known_absent():
        return {
            "mode": mode,
            "busy": None,
            "log_pages": None,
            "checkpointed": None,
            "wal_bytes_before": None,
            "elapsed_ms": None,
        }

    wal_before = _wal_bytes_now()
    started = time.perf_counter()
    async with StateDB() as db:
        row = await db.checkpoint(mode)
        details: dict[str, Any] = {
            "mode": mode,
            "busy": int(row[0]) if row else None,
            "log_pages": int(row[1]) if row else None,
            "checkpointed": int(row[2]) if row else None,
            "wal_bytes_before": wal_before,
            "elapsed_ms": round((time.perf_counter() - started) * 1000, 3),
        }
        await db.insert_admin_event(action="checkpoint", details=details, actor=actor)

    _log.info("WAL checkpoint (%s): %s", mode, details)
    return details


async def get_last_checkpoint_at() -> float | None:
    """Return the ``created_at`` timestamp of the most recent checkpoint event."""
    if state_db_known_absent():
        return None
    try:
        async with StateDB() as db:
            events = await db.list_admin_events(action="checkpoint", limit=1)
        if events:
            return events[0].get("created_at")
    except Exception:
        _log.exception("get_last_checkpoint_at error")
    return None


async def get_last_prune_at() -> float | None:
    """Return the ``created_at`` of the most recent prune event, or None if a
    prune has never been recorded.

    Unlike ``get_last_checkpoint_at`` this does not swallow read failures. Its
    caller uses the answer to decide when the next automatic prune is due, and
    a failed read reported as None is indistinguishable from "never pruned",
    which would anchor the schedule to the failure instead of retrying.
    """
    if state_db_known_absent():
        return None
    async with StateDB() as db:
        events = await db.list_admin_events(action="prune", limit=1)
    return events[0].get("created_at") if events else None


def get_db_size_alert(size_bytes: int) -> tuple[bool, int]:
    """Return ``(size_alert, threshold_bytes)`` given the current DB size."""
    from lionhub.orchestration.scheduler.settings import DB_SIZE_ALERT_BYTES

    threshold = DB_SIZE_ALERT_BYTES
    return size_bytes >= threshold, threshold


async def _candidate_chunks(
    db: StateDB,
    *,
    table: str,
    where_sql: str,
    params: Sequence[Any],
    size: int,
) -> AsyncIterator[list[str]]:
    """Yield ids eligible under *where_sql* in bounded, ascending-id chunks.

    The scan reads one chunk at a time instead of every eligible id at once,
    so a pass holds at most *size* ids however far the aged backlog has grown.
    Each chunk is read in its own short transaction, which keeps the selection
    off the write lock the chunk deletes then take.

    The cursor advances by id rather than by "what is still eligible", because
    a chunk can legitimately delete nothing: `_prune_session_chunk` re-checks
    each row under the write lock and skips one that stopped being terminal.
    Re-asking the same question would hand that row back forever.

    The primary key index is named explicitly because leaving the choice to the
    planner makes this loop quadratic. Left alone, and with no collected
    statistics -- which is the permanent state here, since nothing runs ANALYZE
    -- SQLite prefers the narrower status/time index and then sorts for the
    ORDER BY, so every page re-reads and re-sorts the whole remaining eligible
    backlog instead of seeking past the ids it already returned. Measured on a
    240k-row store, walking the backlog took 43.8s that way against 0.12s
    seeking the primary key. Naming the index turns each page back into a
    forward seek, and asking for one that does not exist is a prepare-time
    error, so a schema change that removes it fails loudly rather than
    silently restoring the quadratic plan.

    The hint is SQLite's syntax and SQLite's problem, so it is only emitted for
    that dialect. PostgreSQL keeps its own table statistics and plans this as a
    forward seek without being told, and it has no `INDEXED BY` clause at all --
    emitting one unconditionally would turn every prune pass on a Postgres-backed
    store into a syntax error at prepare time.
    """
    # Built once rather than per page: `table` and the dialect are both fixed
    # for the life of the scan.
    indexed_by = f" INDEXED BY sqlite_autoindex_{table}_1" if db.dialect == "sqlite" else ""
    after = ""
    while True:
        sql = (
            f"SELECT id FROM {table}{indexed_by} "  # noqa: S608
            f"WHERE ({where_sql}) AND id > ? ORDER BY id LIMIT ?"
        )
        async with db.transaction() as conn:
            rows = (await conn.execute(*_q(sql, (*params, after, size)))).fetchall()
        ids = sorted({r[0] for r in rows})
        if not ids:
            return
        yield ids
        after = ids[-1]


async def _after_prune_chunk_committed(*, chunk_index: int, chunk_ids: list[str]) -> None:
    """No-op extension point run after each prune chunk's transaction commits.

    Exists so tests can simulate a crash between chunks (the write lock has
    already been released and the chunk's deletes are already durable at
    this point) without special-casing the production code path.
    """
    return None


def _log_delivery_lock_timing(
    candidates: int, grants: list[tuple[str, float, float]], *, runs: bool
) -> None:
    finished = time.monotonic()
    for table, requested, granted in grants:
        metrics = (candidates, (granted - requested) * 1000, (finished - granted) * 1000)
        if runs:
            _log.info(
                "PostgreSQL run prune lock: table=%s candidates=%d wait_ms=%.3f hold_ms=%.3f",
                table,
                *metrics,
            )
        else:
            _log.info(
                "PostgreSQL prune delivery locks: candidates=%d wait_ms=%.3f hold_ms=%.3f",
                *metrics,
            )


class PruneArchiveRetryExhaustedError(PruneRaceError):
    """No archive attempt obtained a stable, locked preimage for the session chunk."""


class _ArchiveChangedError(Exception):
    """The staged archive cannot authorize this delete."""


_ARCHIVE_ATTEMPTS = 3
# Seconds a run chunk, or a session chunk with no archive, waits before its second and third
# attempt after a lock conflict. The failed attempt has rolled back by then, so nothing is
# locked while it waits. One chunk waits
# at most their sum, and one pass at most _ARCHIVE_RETRY_PASS_WAIT_SECONDS in all; once that is
# spent, a chunk retries without waiting.
_ARCHIVE_RETRY_WAITS = (0.25, 1.0)
_ARCHIVE_RETRY_PASS_WAIT_SECONDS = 10.0
# PostgreSQL row locks on runs and on their child rows, taken in one order by every prune, so two
# prunes locking overlapping chunks never wait on each other in a cycle. The order does not cover
# a writer that holds a link to one run of a chunk and waits on another: that cycle is broken by
# PostgreSQL's deadlock detector, and the chunk retries when the prune is the one it cancels.
_LOCK_BY_ID = ' ORDER BY id COLLATE "C" FOR UPDATE'
# SQLSTATEs that certify a rolled-back transaction a chunk may retry: lock not available,
# deadlock detected, serialization failure.
_RETRYABLE_SQLSTATES = frozenset({"55P03", "40P01", "40001"})


@dataclass
class _RetryWaits:
    """The waits one pass takes between a chunk's attempts, within the pass's budget."""

    spent: float = 0.0

    async def take(self, attempt: int, *, kind: str, candidates: int) -> None:
        wait = min(_ARCHIVE_RETRY_WAITS[attempt - 1], _ARCHIVE_RETRY_PASS_WAIT_SECONDS - self.spent)
        _log.info(
            "PostgreSQL %s prune retry: candidates=%d attempt=%d wait=%.2fs",
            kind,
            candidates,
            attempt,
            max(wait, 0.0),
        )
        if wait > 0:
            self.spent += wait
            await asyncio.sleep(wait)


_SESSION_PREIMAGES = ("artifacts", "plays", "team_messages", "dispatch_outbox")


async def _eligible_sessions(
    conn: AsyncConnection,
    session_ids: Sequence[str],
    retention_sql: str,
    retention_params: tuple[Any, ...],
    *,
    snapshot: bool = False,
) -> list[str]:
    if snapshot:
        retention_sql += f" AND {_NO_UNCONFIRMED_CLI_WORKERS}"
    rows = await _fetch_chunked(
        conn,
        f"SELECT id FROM sessions WHERE {retention_sql} AND id",  # noqa: S608
        session_ids,
        retention_params,
    )
    return sorted({r[0] for r in rows})


async def _lock_delivery_tables(
    conn: AsyncConnection,
    candidates: int,
    after_transaction: AsyncExitStack | None,
    *,
    runs: bool = False,
) -> None:
    if after_transaction is None or conn.dialect.name != "postgresql":
        await _lock_delivery_writes(conn)
        return

    grants: list[tuple[str, float, float]] = []
    requested = time.monotonic()

    def mark_granted() -> None:
        nonlocal requested
        grants.append(("terminal_consumers", requested, time.monotonic()))
        # A failure acquiring the second lock still leaves the first held until rollback.
        after_transaction.callback(_log_delivery_lock_timing, candidates, grants, runs=runs)
        if runs:
            requested = time.monotonic()

    await _lock_delivery_writes(conn, on_consumer_lock=mark_granted)
    if runs:
        grants.append(("terminal_deliveries", requested, time.monotonic()))


async def _unowed_sessions(conn: AsyncConnection, session_ids: list[str]) -> tuple[list[str], int]:
    retained = await _owed_retention_roots(conn, "session", session_ids)
    return [sid for sid in session_ids if sid not in retained], len(retained)


@dataclass
class _SessionLineage:
    progression_ids: list[str]
    message_ids: list[str]
    non_array_ids: set[str]
    deferred_messages: set[str]
    deferred_progressions: set[str]
    non_array_count: int | None


async def _session_lineage(
    conn: AsyncConnection,
    session_ids: list[str],
    deferred_direct_ids: set[str] | None,
    deferred_progression_ids: set[str] | None,
) -> _SessionLineage:
    dialect = conn.dialect.name
    members = _progression_members(dialect)
    non_array = _non_array_progression_sql(dialect)
    # Capture lineage references before the session cascade. Keep bind counts
    # bounded even if an operator configures a larger transaction chunk.
    lineage = text(
        _prune_lineage_refs_sql(dialect, "SELECT id FROM sessions WHERE id IN :session_ids")
    ).bindparams(bindparam("session_ids", expanding=True))
    refs = []
    for start in range(0, len(session_ids), _SQL_IN_CHUNK):
        result = await conn.execute(
            lineage, {"session_ids": session_ids[start : start + _SQL_IN_CHUNK]}
        )
        refs.extend(result.fetchall())
    progression_ids = {row.id for row in refs if row.kind == "progression"}
    non_array_ids = {row.id for row in refs if row.non_array}
    deferred_progressions = {row.id for row in refs if row.kind == "progression" and row.deferred}
    candidate_prog_ids = sorted(
        progression_ids - deferred_progressions - (deferred_progression_ids or set())
    )
    current_deferred_ids = {row.id for row in refs if row.kind == "message" and row.deferred}

    coll_msg_ids: list[str] = []
    if candidate_prog_ids:
        rows = await _fetch_chunked(
            conn,
            f"SELECT CAST(members.value AS TEXT) FROM progressions p CROSS JOIN {members}"  # noqa: S608
            " WHERE members.value IS NOT NULL AND p.id",
            candidate_prog_ids,
        )
        coll_msg_ids = [r[0] for r in rows]

    candidate_msg_ids = sorted(
        (set(coll_msg_ids) | {row.id for row in refs if row.kind == "message" and not row.deferred})
        - current_deferred_ids
        - (deferred_direct_ids or set())
    )

    # The message DELETE below parses every surviving collection in the store,
    # and it runs only when this chunk has candidate messages. Those are the
    # chunks that read every collection here first, before any archive is
    # written, so malformed JSON fails the chunk while nothing has been
    # published. A chunk with no candidate messages parses no collection
    # outside its own lineage and pays for no store-wide read. Only arrays can
    # be removed below, so the store-wide non-array count stays the same.
    non_array_count: int | None = None
    if candidate_msg_ids:
        non_array_count = (
            await conn.execute(
                text(f"SELECT COUNT(*) FROM progressions p WHERE {non_array}")  # noqa: S608
            )
        ).scalar_one()

    return _SessionLineage(
        candidate_prog_ids,
        candidate_msg_ids,
        non_array_ids,
        current_deferred_ids,
        deferred_progressions,
        non_array_count,
    )


@dataclass
class _SessionArchive:
    tables: dict[str, list[dict[str, Any]]]
    preimages: dict[str, list[dict[str, Any]]]
    versions: dict[str, list[tuple[str, str, bytes]]]


async def _session_archive(
    conn: AsyncConnection,
    sessions: list[str],
    lineage: _SessionLineage,
    *,
    versioned: bool = False,
    lock: bool = False,
) -> _SessionArchive:
    """Read v1 archive members and optional PostgreSQL tuple identities in the same query."""
    tables, preimages, versions = {}, {}, {}
    columns = "t.id" if lock else "t.*"
    if versioned:
        # Compare PostgreSQL's exact row encoding, including values such as NaN.
        # The tuple version also distinguishes a replacement with identical data.
        columns += ", t.xmin::text AS _prune_xmin, pg_catalog.record_send(t) AS _prune_image"
    suffix = ' ORDER BY id COLLATE "C" FOR UPDATE' if lock else ""
    for table, key, ids, group in (
        ("sessions", "id", sessions, tables),
        ("branches", "session_id", sessions, tables),
        ("progressions", "id", lineage.progression_ids, tables),
        ("messages", "id", lineage.message_ids, tables),
        *((table, "session_id", sessions, preimages) for table in _SESSION_PREIMAGES),
    ):
        rows = await _fetch_chunked(
            conn,
            f"SELECT {columns} FROM {table} t WHERE t.{key}",  # noqa: S608
            ids,
            fetch_mappings=True,
            suffix=suffix,
        )
        if versioned:
            rows.sort(key=lambda row: row["id"])
            versions[table] = [
                (row["id"], row.pop("_prune_xmin"), row.pop("_prune_image")) for row in rows
            ]
        group[table] = rows
    return _SessionArchive(tables, preimages, versions)


async def _verify_session_archive(
    conn: AsyncConnection,
    sessions: list[str],
    lineage: _SessionLineage,
    archive: _SessionArchive,
) -> None:
    if archive.tables["messages"]:
        # JSON collection members have no FK. Their final survivor scan must see all
        # committed writers and keep a new reference from racing the message DELETE.
        await conn.execute(text("LOCK TABLE progressions IN SHARE ROW EXCLUSIVE MODE"))
    # The caller holds each session FOR UPDATE, fencing new FK attachments. Lock and
    # compare its branches, affected dependencies and soft-FK preimages through deletion.
    current = await _session_archive(conn, sessions, lineage, versioned=True, lock=True)
    if current.versions != archive.versions:
        raise _ArchiveChangedError
    # Excluded progressions have no ZIP member. Their shape determines whether
    # references are deferred. The roots and branches naming them are already locked.
    excluded = {
        row["progression_id"] for table in ("sessions", "branches") for row in archive.tables[table]
    } - set(lineage.progression_ids)
    if excluded:
        shape = _non_array_progression_sql("postgresql")
        rows = await _fetch_chunked(
            conn,
            f"SELECT p.id, {shape} FROM progressions p WHERE p.id",  # noqa: S608
            sorted(excluded),
            suffix=' ORDER BY id COLLATE "C" FOR UPDATE',
        )
        if {row[0] for row in rows if row[1]} != (excluded & lineage.non_array_ids):
            raise _ArchiveChangedError


async def _archive_orphans(
    conn: AsyncConnection,
    sessions: list[str],
    archive: _SessionArchive,
    lineage: _SessionLineage,
) -> list[str]:
    """Resolve shared owners before the delivery fence, with the verified rows still locked."""
    messages = [row["id"] for row in archive.tables["messages"]]
    if not lineage.message_ids:
        return []
    remaining = _retained_message_ids_sql(
        "postgresql",
        excluded_progressions_sql="SELECT id FROM orphans",
        excluded_sessions_sql="SELECT id FROM victims",
        count_non_arrays=True,
    )
    result = await conn.execute(
        text(
            "WITH victims(id) AS (SELECT unnest(CAST(:sessions AS text[]))), "  # noqa: S608
            "orphans(id) AS (SELECT p.id FROM progressions p WHERE p.id = ANY(CAST(:progs AS text[]))"
            " AND NOT EXISTS (SELECT 1 FROM sessions s WHERE s.progression_id = p.id"
            " AND s.id NOT IN (SELECT id FROM victims))"
            " AND NOT EXISTS (SELECT 1 FROM branches b WHERE b.progression_id = p.id"
            " AND b.session_id NOT IN (SELECT id FROM victims))), "
            "candidates(id) AS (SELECT unnest(CAST(:messages AS text[]))), "
            f"retained_messages(id, n) AS (SELECT id, count(*) FROM ({remaining}) refs(id) "
            "WHERE id IS NULL OR id IN (SELECT id FROM candidates) GROUP BY id) "
            "SELECT 'progression', id FROM orphans UNION ALL SELECT 'message', id FROM ("
            "SELECT id FROM candidates EXCEPT SELECT id FROM retained_messages) AS orphan_messages"
            " UNION ALL SELECT 'non-array-count', "
            "COALESCE((SELECT n FROM retained_messages WHERE id IS NULL), 0)::text"
        ),
        {"sessions": sessions, "progs": lineage.progression_ids, "messages": messages},
    )
    rows = result.fetchall()
    lineage.non_array_count = int(next(value for kind, value in rows if kind == "non-array-count"))
    # Only remove progressions that were unowned when determining the surviving messages.
    lineage.progression_ids = sorted(row[1] for row in rows if row[0] == "progression")
    return sorted(row[1] for row in rows if row[0] == "message")


async def _delete_session_lineage(
    conn: AsyncConnection,
    session_ids: list[str],
    sess_ph: str,
    lineage: _SessionLineage,
    *,
    orphan_messages: list[str] | None = None,
) -> int:
    dialect = conn.dialect.name
    message_table = _prune_temp_table(dialect, "prune_candidate_messages")
    candidate_prog_ids = lineage.progression_ids
    candidate_msg_ids = lineage.message_ids
    non_array_ids = lineage.non_array_ids
    non_array_count = lineage.non_array_count

    # Every destructive statement carries the terminal condition itself, for the
    # same race (see `_session_retention_predicate` in docs/internals/studio.md).
    # The condition is a correlated EXISTS that looks each referenced session up
    # by id. An `IN (SELECT id FROM sessions WHERE status IN (...))` form lists
    # every terminal session in the store for every statement, so its cost grows
    # with the whole store rather than with the chunk.
    def still_terminal(column: str) -> str:
        return (
            f" AND EXISTS (SELECT 1 FROM sessions terminal_session"  # noqa: S608
            f" WHERE terminal_session.id = {column}"
            f" AND terminal_session.status IN ({sess_ph}))"
        )

    for table in _SESSION_PREIMAGES:
        await _exec_chunked(
            conn,
            f"UPDATE {table} SET session_id = NULL WHERE session_id",  # noqa: S608
            session_ids,
            suffix=still_terminal(f"{table}.session_id"),
            suffix_params=_TERMINAL_SESSION_STATUSES,
        )
    await _exec_chunked(
        conn,
        "DELETE FROM terminal_deliveries WHERE transition_id IN ("
        "SELECT id FROM status_transitions WHERE entity_type = 'session' AND entity_id",
        session_ids,
        suffix=still_terminal("status_transitions.entity_id") + ")",
        suffix_params=_TERMINAL_SESSION_STATUSES,
    )
    await _exec_chunked(
        conn,
        "DELETE FROM status_transitions WHERE entity_type = 'session' AND entity_id",
        session_ids,
        suffix=still_terminal("status_transitions.entity_id"),
        suffix_params=_TERMINAL_SESSION_STATUSES,
    )
    # branches cascade automatically via FK ON DELETE CASCADE
    sessions_pruned = await _exec_chunked(
        conn,
        f"DELETE FROM sessions WHERE status IN ({sess_ph}) AND id",  # noqa: S608
        session_ids,
        _TERMINAL_SESSION_STATUSES,
    )

    survivors = await _fetch_chunked(conn, "SELECT id FROM sessions WHERE id", session_ids)
    if survivors:
        raise PruneRaceError(
            "session(s) "
            + ", ".join(sorted(str(r[0]) for r in survivors))
            + " stopped being terminal while their history was being removed; "
            "nothing was pruned"
        )

    # Targeted orphan cleanup scoped to this chunk's lineage only.
    if candidate_prog_ids:
        for i in range(0, len(candidate_prog_ids), _SQL_IN_CHUNK):
            chunk = candidate_prog_ids[i : i + _SQL_IN_CHUNK]
            ph = ", ".join("?" * len(chunk))
            # Check each owner relation with an anti join. This avoids the
            # unhashable NOT IN subquery that PostgreSQL can rescan for each ID.
            sql = (
                f"DELETE FROM progressions WHERE id IN ({ph})"  # noqa: S608
                " AND NOT EXISTS ("
                "  SELECT 1 FROM sessions WHERE sessions.progression_id = progressions.id"
                ")"
                " AND NOT EXISTS ("
                "  SELECT 1 FROM branches WHERE branches.progression_id = progressions.id"
                ")"
            )
            await conn.execute(*_q(sql, chunk))

    deferred_count = len(
        await _fetch_chunked(
            conn,
            "SELECT p.id FROM progressions p WHERE NOT EXISTS ("
            " SELECT 1 FROM sessions s WHERE s.progression_id = p.id"
            ") AND NOT EXISTS ("
            " SELECT 1 FROM branches b WHERE b.progression_id = p.id"
            ") AND p.id",
            sorted(non_array_ids),
        )
    )
    if orphan_messages is not None:
        await _exec_chunked(conn, "DELETE FROM messages WHERE id", orphan_messages)
    elif candidate_msg_ids:
        # One DELETE for the whole chunk. Its survivor check reads every progression's collection
        # in the store, and a DELETE per batch of ids repeated that read inside the write
        # transaction; the candidates go into a scratch table so the check runs once.
        await conn.execute(text(f"DROP TABLE IF EXISTS {message_table}"))
        await conn.execute(text(f"CREATE TEMPORARY TABLE {message_table} (id TEXT PRIMARY KEY)"))
        for i in range(0, len(candidate_msg_ids), _SQL_IN_CHUNK):
            chunk = candidate_msg_ids[i : i + _SQL_IN_CHUNK]
            ph = ", ".join("(?)" for _ in chunk)
            await conn.execute(
                *_q(f"INSERT INTO {message_table} (id) VALUES {ph}", chunk)  # noqa: S608
            )
        # Set subtraction visits the surviving collections as a set and keeps
        # the reference check in the DELETE's statement snapshot.
        await conn.execute(
            text(
                "DELETE FROM messages WHERE id IN ("  # noqa: S608 -- fixed dialect fragment
                f"WITH retained_messages(id) AS ({_retained_message_ids_sql(dialect)})"
                f" SELECT id FROM {message_table} EXCEPT SELECT id FROM retained_messages"
                ")"
            )
        )
        await conn.execute(text(f"DROP TABLE {message_table}"))

    if non_array_count is None:
        # Survivors were not counted, so the line names only what was.
        if deferred_count:
            _log.warning("Session prune: deferred_victim_progressions=%d", deferred_count)
    elif deferred_count or non_array_count - deferred_count:
        _log.warning(
            "Session prune: deferred_victim_progressions=%d non_array_survivor_progressions=%d",
            deferred_count,
            non_array_count - deferred_count,
        )

    return sessions_pruned


async def _prune_session_chunk(
    conn: AsyncConnection,
    session_ids: list[str],
    *,
    sess_ph: str,
    retention_sql: str,
    retention_params: tuple[Any, ...],
    archive_destination: Path | None,
    archive_id: str,
    deferred_direct_ids: set[str] | None = None,
    deferred_progression_ids: set[str] | None = None,
    after_transaction: AsyncExitStack | None = None,
) -> tuple[int, int]:
    """Prune within the existing SQLite writer or PostgreSQL delivery transaction."""
    dialect = conn.dialect.name
    _prune_temp_table(dialect, "prune_candidate_messages")
    session_ids = sorted(set(session_ids))
    if not session_ids:
        return 0, 0
    await _exec_chunked(conn, "UPDATE sessions SET updated_at = updated_at WHERE id", session_ids)
    locked = await _locked_cli_worker_prune_candidates(conn, session_ids, dialect=dialect)
    eligible = await _eligible_sessions(conn, locked, retention_sql, retention_params)
    if not eligible:
        return 0, 0
    await _lock_session_resolvers(conn, eligible)
    await _lock_delivery_tables(conn, len(eligible), after_transaction)
    session_ids, retained = await _unowed_sessions(conn, eligible)
    if not session_ids:
        return 0, retained
    lineage = await _session_lineage(
        conn, session_ids, deferred_direct_ids, deferred_progression_ids
    )
    if archive_destination is not None:
        archive = await _session_archive(conn, session_ids, lineage)
        write_archive_chunk(
            archive_destination, archive_id, archive.tables, preimages=archive.preimages
        )
    deleted = await _delete_session_lineage(conn, session_ids, sess_ph, lineage)
    if deferred_direct_ids is not None:
        deferred_direct_ids.update(lineage.deferred_messages)
    if deferred_progression_ids is not None:
        deferred_progression_ids.update(lineage.deferred_progressions)
    return deleted, retained


async def _commit_session_chunk(
    db: StateDB,
    session_ids: list[str],
    *,
    sess_ph: str,
    retention_sql: str,
    retention_params: tuple[Any, ...],
    archive_destination: Path | None,
    cutoff: float,
    chunk_index: int,
    kind: str = "prune",
    deferred_direct_ids: set[str],
    deferred_progression_ids: set[str],
    retry_waits: _RetryWaits,
) -> tuple[int, int, str]:
    archive_id = archive_chunk_id(cutoff=cutoff, chunk_index=chunk_index, kind=kind)
    if db.dialect != "postgresql" or archive_destination is None:
        for attempt in range(1, _ARCHIVE_ATTEMPTS + 1):
            try:
                async with AsyncExitStack() as after_transaction, db.transaction() as conn:
                    deleted, retained = await _prune_session_chunk(
                        conn,
                        session_ids,
                        sess_ph=sess_ph,
                        retention_sql=retention_sql,
                        retention_params=retention_params,
                        archive_destination=archive_destination,
                        archive_id=archive_id,
                        deferred_direct_ids=deferred_direct_ids,
                        deferred_progression_ids=deferred_progression_ids,
                        after_transaction=after_transaction,
                    )
                return deleted, retained, archive_id
            except DBAPIError as exc:
                # Only PostgreSQL gives these states, and with it there is no archive here: the
                # chunk rolled back whole and left nothing behind.
                if getattr(exc.orig, "sqlstate", None) not in _RETRYABLE_SQLSTATES:
                    raise
                if attempt == _ARCHIVE_ATTEMPTS:
                    raise PruneArchiveRetryExhaustedError(
                        f"Could not lock session chunk {chunk_index} after {attempt} attempts"
                    ) from exc
            await retry_waits.take(attempt, kind="session", candidates=len(session_ids))

    for attempt in range(1, _ARCHIVE_ATTEMPTS + 1):
        async with db.read_snapshot() as conn:
            eligible = await _eligible_sessions(
                conn, session_ids, retention_sql, retention_params, snapshot=True
            )
            staged, _ = await _unowed_sessions(conn, eligible)
            lineage = await _session_lineage(
                conn, staged, deferred_direct_ids, deferred_progression_ids
            )
            archive = await _session_archive(conn, staged, lineage, versioned=True)
        published = None
        if staged:
            published = await run_sync(
                write_archive_chunk,
                archive_destination,
                archive_id,
                archive.tables,
                preimages=archive.preimages,
            )
        checking_archive = True
        try:
            async with AsyncExitStack() as after_transaction, db.transaction() as conn:
                locked = await _locked_cli_worker_prune_candidates(
                    conn, session_ids, dialect="postgresql"
                )
                eligible = await _eligible_sessions(conn, locked, retention_sql, retention_params)
                if not set(staged).issubset(eligible):
                    raise _ArchiveChangedError
                await _lock_session_resolvers(conn, eligible)
                if staged:
                    await _verify_session_archive(conn, staged, lineage, archive)
                    orphan_messages = await _archive_orphans(conn, staged, archive, lineage)
                checking_archive = False
                if eligible:
                    await _lock_delivery_tables(conn, len(eligible), after_transaction)
                unowed, retained = await _unowed_sessions(conn, eligible)
                if unowed != staged:
                    raise _ArchiveChangedError
                if not staged:
                    return 0, retained, archive_id
                deleted = await _delete_session_lineage(
                    conn, staged, sess_ph, lineage, orphan_messages=orphan_messages
                )
            deferred_direct_ids.update(lineage.deferred_messages)
            deferred_progression_ids.update(lineage.deferred_progressions)
            return deleted, retained, archive_id
        except _DeliveryReadError:
            # No deletion started. A debt check that failed after publication
            # cannot certify the staged rows, even if a later read would work.
            if published is not None:
                await run_sync(published.unlink)
            raise
        except (_ArchiveChangedError, DBAPIError) as exc:
            # These backend states certify a failed transaction. An interrupted commit
            # can have an unknown outcome and must keep its ZIP and propagate immediately.
            retryable = True
            if isinstance(exc, DBAPIError):
                sqlstate = getattr(exc.orig, "sqlstate", None) or ""
                retryable = sqlstate in _RETRYABLE_SQLSTATES
                # A pre-delete data exception rejects this ZIP but retains its diagnostic.
                if not retryable and not (checking_archive and sqlstate.startswith("22")):
                    raise
            if published is not None:
                await run_sync(published.unlink)
            if not retryable:
                raise
            _log.info(
                "PostgreSQL prune archive retry: candidates=%d attempt=%d",
                len(session_ids),
                attempt,
            )
            if attempt == _ARCHIVE_ATTEMPTS:
                raise PruneArchiveRetryExhaustedError(
                    f"Could not verify session archive {archive_id} after {attempt} attempts"
                ) from exc
            archive_id = archive_chunk_id(cutoff=cutoff, chunk_index=chunk_index, kind=kind)


async def _prune_run_chunk(
    conn: AsyncConnection,
    run_ids: list[str],
    *,
    run_ph: str,
    retention_sql: str,
    retention_params: tuple[Any, ...],
    archive_destination: Path | None,
    archive_id: str,
    after_transaction: AsyncExitStack | None = None,
) -> tuple[int, int]:
    """Archive-then-delete one chunk of candidate schedule_run ids in the caller's transaction.

    Same shape as :func:`_prune_session_chunk`: lock, recheck under lock,
    archive the rechecked rows (if configured), nullify children that
    reference this chunk's ids, then delete only the rechecked ids. A failed
    archive write raises and the caller's transaction rolls back, so nothing
    in this chunk is deleted.
    """
    if not run_ids:
        return 0, 0

    run_ids = sorted(set(run_ids))
    # On PostgreSQL the archive must hold exactly the child links the NULL updates below clear.
    # Read committed lets each statement see rows committed after the previous one, so the
    # runs take a key-level lock, which waits for and then fences every new chain or dispatch
    # link (each takes FOR KEY SHARE on its run through the foreign key), and the child rows
    # are locked when their preimages are read.
    archive_links = archive_destination is not None and conn.dialect.name == "postgresql"

    if archive_links:
        # The key-level lock is the first lock this chunk takes on the runs. A weaker lock
        # taken before it would let a writer link a child to a run in between and then wait
        # on this prune while the prune waits on that link, a cycle on one run.
        locked = await _fetch_chunked(
            conn, "SELECT id FROM schedule_runs WHERE id", run_ids, suffix=_LOCK_BY_ID
        )
        # Only the runs the lock returned belong to this chunk. A run absent when the lock was
        # taken can be created after it, unlocked, so it cannot become a candidate by
        # appearing in a later statement.
        run_ids = sorted({r[0] for r in locked})
        if not run_ids:
            return 0, 0
    else:
        await _exec_chunked(conn, "UPDATE schedule_runs SET fired_at = fired_at WHERE id", run_ids)

    rows = await _fetch_chunked(
        conn,
        f"SELECT id FROM schedule_runs WHERE {retention_sql} AND id",  # noqa: S608
        run_ids,
        retention_params,
    )
    run_ids = sorted({r[0] for r in rows})
    if not run_ids:
        return 0, 0

    await _lock_delivery_tables(conn, len(run_ids), after_transaction, runs=True)
    retained = await _owed_retention_roots(conn, "schedule_run", run_ids)
    run_ids = [rid for rid in run_ids if rid not in retained]
    if not run_ids:
        return 0, len(retained)

    if archive_destination is not None:
        run_rows = await _fetch_chunked(
            conn, "SELECT * FROM schedule_runs WHERE id", run_ids, fetch_mappings=True
        )
        # Preimages of soft-FK rows this chunk is about to NULLIFY below. On PostgreSQL each
        # row stays locked until commit; a row another transaction holds fails the chunk at
        # once rather than waiting behind the delivery locks, and the caller retries it.
        child_lock = _LOCK_BY_ID + " NOWAIT" if archive_links else ""
        chain_child_rows = await _fetch_chunked(
            conn,
            "SELECT * FROM schedule_runs WHERE chain_parent_id",
            run_ids,
            fetch_mappings=True,
            suffix=child_lock,
        )
        dispatch_child_rows = await _fetch_chunked(
            conn,
            "SELECT * FROM dispatch_outbox WHERE schedule_run_id",
            run_ids,
            fetch_mappings=True,
            suffix=child_lock,
        )
        write_archive_chunk(
            archive_destination,
            archive_id,
            {"schedule_runs": run_rows},
            preimages={
                "schedule_runs": chain_child_rows,
                "dispatch_outbox": dispatch_child_rows,
            },
        )

    await _exec_chunked(
        conn, "UPDATE schedule_runs SET chain_parent_id = NULL WHERE chain_parent_id", run_ids
    )
    await _exec_chunked(
        conn, "UPDATE dispatch_outbox SET schedule_run_id = NULL WHERE schedule_run_id", run_ids
    )

    deleted = await _exec_chunked(
        conn,
        f"DELETE FROM schedule_runs WHERE status IN ({run_ph}) AND id",  # noqa: S608
        run_ids,
        _TERMINAL_RUN_STATUSES,
    )
    return deleted, len(retained)


async def _prune_dispatch_chunk(
    conn: AsyncConnection,
    dispatch_ids: list[str],
    *,
    retention_sql: str,
    retention_params: tuple[Any, ...],
    archive_destination: Path | None,
    archive_id: str,
) -> int:
    """Archive-then-delete one chunk of candidate dispatch_outbox ids in the caller's transaction.

    Same archive-before-delete contract as the session and run chunk
    helpers. pending/delivering rows never enter *dispatch_ids* because they
    never satisfy *retention_sql*.
    """
    if not dispatch_ids:
        return 0

    dispatch_ids = sorted(set(dispatch_ids))

    await _exec_chunked(
        conn, "UPDATE dispatch_outbox SET updated_at = updated_at WHERE id", dispatch_ids
    )

    rows = await _fetch_chunked(
        conn,
        f"SELECT id FROM dispatch_outbox WHERE {retention_sql} AND id",  # noqa: S608
        dispatch_ids,
        retention_params,
    )
    dispatch_ids = sorted({r[0] for r in rows})
    if not dispatch_ids:
        return 0

    if archive_destination is not None:
        dispatch_rows = await _fetch_chunked(
            conn, "SELECT * FROM dispatch_outbox WHERE id", dispatch_ids, fetch_mappings=True
        )
        write_archive_chunk(archive_destination, archive_id, {"dispatch_outbox": dispatch_rows})

    return await _exec_chunked(
        conn,
        f"DELETE FROM dispatch_outbox WHERE {retention_sql} AND id",  # noqa: S608
        dispatch_ids,
        retention_params,
    )


async def prune_terminal_sessions_by_id(session_ids: Sequence[str]) -> int:
    """Safely prune only terminal sessions from an explicit ID selection.

    Uses the same row-lock/recheck and lineage-scoped cleanup as retention
    pruning. Running or otherwise non-terminal rows are refused even when an
    administrator names them explicitly, and unrelated orphan rows elsewhere
    in the database are never swept as a side effect.
    """
    from lionhub.orchestration.scheduler.settings import PRUNE_ARCHIVE_DIR, PRUNE_CHUNK_ROWS

    ids = sorted(set(session_ids))
    if not ids or state_db_known_absent():
        return 0

    sess_ph = ", ".join("?" * len(_TERMINAL_SESSION_STATUSES))
    retention_sql = f"status IN ({sess_ph})"
    retention_params: tuple[Any, ...] = _TERMINAL_SESSION_STATUSES
    prune_started_at = time.time()
    pruned = 0
    retained_for_delivery = 0
    deferred_direct_ids: set[str] = set()
    deferred_progression_ids: set[str] = set()
    retry_waits = _RetryWaits()

    chunks = [ids[i : i + PRUNE_CHUNK_ROWS] for i in range(0, len(ids), PRUNE_CHUNK_ROWS)]

    async with StateDB() as db:
        for chunk_index, chunk_ids in enumerate(chunks):
            try:
                deleted, retained, _ = await _commit_session_chunk(
                    db,
                    chunk_ids,
                    sess_ph=sess_ph,
                    retention_sql=retention_sql,
                    retention_params=retention_params,
                    archive_destination=PRUNE_ARCHIVE_DIR,
                    cutoff=prune_started_at,
                    chunk_index=chunk_index,
                    kind="session-explicit",
                    deferred_direct_ids=deferred_direct_ids,
                    deferred_progression_ids=deferred_progression_ids,
                    retry_waits=retry_waits,
                )
            except _DeliveryReadError:
                # The failed chunk rolled back. Its warning distinguishes
                # unverified deliveries from confirmed obligations.
                continue
            pruned += deleted
            retained_for_delivery += retained

    if retained_for_delivery:
        _log.info("Retained %d terminal sessions with owed deliveries", retained_for_delivery)

    return pruned


async def prune_old_data(
    *,
    keep_days: int | None = None,
    dispatch_success_keep_days: int | None = None,
    dispatch_dead_letter_keep_days: int | None = None,
    actor: str = "studio_db_maintenance",
) -> dict[str, int]:
    """Archive-then-prune terminal sessions/runs/dispatches older than their
    keep windows. All three root kinds are pruned in chunks of at most
    ``PRUNE_CHUNK_ROWS`` ids. Each chunk is archived (when configured) before
    deletion, which commits in its own transaction, so an interrupted run keeps
    every chunk that already committed; a failed archive write aborts the
    remainder of the pass. Soft-FK children are nullified before DELETE
    since they lack CASCADE. After each committed chunk the pass waits
    ``PRUNE_CHUNK_PAUSE_SECONDS`` (0 disables) with no transaction open, so
    other writers can take the write lock between chunks. See studio.md.

    Candidate ids are read one chunk at a time as well, so the pass holds
    ``PRUNE_CHUNK_ROWS`` session ids at a time plus progression and direct
    message ids from sessions deferred earlier in the pass."""
    from lionhub.orchestration.schedule.validation import RESULT_WITHIN_MAX_SECONDS
    from lionhub.orchestration.scheduler.settings import (
        DISPATCH_RETENTION_DEAD_LETTER_DAYS,
        DISPATCH_RETENTION_SUCCESS_DAYS,
        PRUNE_ARCHIVE_DIR,
        PRUNE_CHUNK_PAUSE_SECONDS,
        PRUNE_CHUNK_ROWS,
        PRUNE_KEEP_DAYS,
    )

    if keep_days is None:
        keep_days = PRUNE_KEEP_DAYS
    if dispatch_success_keep_days is None:
        dispatch_success_keep_days = DISPATCH_RETENTION_SUCCESS_DAYS
    if dispatch_dead_letter_keep_days is None:
        dispatch_dead_letter_keep_days = DISPATCH_RETENTION_DEAD_LETTER_DAYS

    if state_db_known_absent():
        return {"sessions_pruned": 0, "runs_pruned": 0, "dispatch_purged": 0}

    cutoff = time.time() - keep_days * 86400.0
    sess_ph = ", ".join("?" * len(_TERMINAL_SESSION_STATUSES))
    run_ph = ", ".join("?" * len(_TERMINAL_RUN_STATUSES))
    retention_sql, retention_params = _session_retention_predicate(cutoff)

    sessions_pruned = 0
    sessions_retained_for_delivery = 0
    deferred_direct_ids: set[str] = set()
    deferred_progression_ids: set[str] = set()
    retry_waits = _RetryWaits()
    runs_pruned = 0
    runs_retained_for_delivery = 0
    sessions_unverified = runs_unverified = 0
    session_archive_ids: list[str] = []
    run_archive_ids: list[str] = []
    dispatch_archive_ids: list[str] = []

    async with StateDB() as db:
        # ── archive-then-delete in bounded, independently committed chunks ─
        # Candidate ids arrive one chunk at a time; see _candidate_chunks.
        chunk_index = -1
        async for chunk_ids in _candidate_chunks(
            db,
            table="sessions",
            where_sql=retention_sql,
            params=retention_params,
            size=PRUNE_CHUNK_ROWS,
        ):
            chunk_index += 1
            try:
                chunk_pruned, retained, archive_id = await _commit_session_chunk(
                    db,
                    chunk_ids,
                    sess_ph=sess_ph,
                    retention_sql=retention_sql,
                    retention_params=retention_params,
                    archive_destination=PRUNE_ARCHIVE_DIR,
                    cutoff=cutoff,
                    chunk_index=chunk_index,
                    deferred_direct_ids=deferred_direct_ids,
                    deferred_progression_ids=deferred_progression_ids,
                    retry_waits=retry_waits,
                )
            except _DeliveryReadError as exc:
                sessions_unverified += exc.count
            else:
                # Count only committed chunks and their successfully verified archives.
                sessions_pruned += chunk_pruned
                sessions_retained_for_delivery += retained
                if PRUNE_ARCHIVE_DIR is not None and chunk_pruned:
                    session_archive_ids.append(archive_id)
                await _after_prune_chunk_committed(chunk_index=chunk_index, chunk_ids=chunk_ids)
            # No transaction is open. A writer waiting on
            # the write lock retries on the busy handler's backoff, which sleeps up to
            # 100 ms per retry, so it cannot win a gap shorter than that sleep. Waiting
            # here leaves the lock free long enough for it to take a turn. Every chunk
            # runs in its own write transaction, which on SQLite holds the store's single
            # writer slot from its first statement, so a chunk that deleted nothing (all
            # of its sessions kept) still held the lock, and the wait follows it too.
            if PRUNE_CHUNK_PAUSE_SECONDS > 0:
                await asyncio.sleep(PRUNE_CHUNK_PAUSE_SECONDS)

        # ── schedule_run retention: archive-then-delete in bounded, ────────
        # independently committed chunks (ADR-R3 shape, applied to runs).
        run_retention_sql, run_retention_params = _run_retention_predicate(cutoff)
        chunk_index = -1
        async for chunk_ids in _candidate_chunks(
            db,
            table="schedule_runs",
            where_sql=run_retention_sql,
            params=run_retention_params,
            size=PRUNE_CHUNK_ROWS,
        ):
            chunk_index += 1
            for attempt in range(1, _ARCHIVE_ATTEMPTS + 1):
                archive_id = archive_chunk_id(cutoff=cutoff, chunk_index=chunk_index, kind="run")
                try:
                    async with AsyncExitStack() as after_transaction, db.transaction() as conn:
                        chunk_pruned, retained = await _prune_run_chunk(
                            conn,
                            chunk_ids,
                            run_ph=run_ph,
                            retention_sql=run_retention_sql,
                            retention_params=run_retention_params,
                            archive_destination=PRUNE_ARCHIVE_DIR,
                            archive_id=archive_id,
                            after_transaction=after_transaction,
                        )
                except _DeliveryReadError as exc:
                    runs_unverified += exc.count
                except DBAPIError as exc:
                    # These states certify that the chunk's transaction rolled back, so an
                    # archive it wrote names rows that were not deleted.
                    if getattr(exc.orig, "sqlstate", None) not in _RETRYABLE_SQLSTATES:
                        raise
                    if PRUNE_ARCHIVE_DIR is not None:
                        (PRUNE_ARCHIVE_DIR / f"{archive_id}.zip").unlink(missing_ok=True)
                    if attempt == _ARCHIVE_ATTEMPTS:
                        raise PruneArchiveRetryExhaustedError(
                            f"Could not lock run chunk {chunk_index} after {attempt} attempts"
                        ) from exc
                    await retry_waits.take(attempt, kind="run", candidates=len(chunk_ids))
                    continue
                else:
                    runs_pruned += chunk_pruned
                    runs_retained_for_delivery += retained
                    if PRUNE_ARCHIVE_DIR is not None and chunk_pruned:
                        run_archive_ids.append(archive_id)
                    await _after_prune_chunk_committed(chunk_index=chunk_index, chunk_ids=chunk_ids)
                break
            # Same wait as in the session loop: let queued writers in between chunks.
            if PRUNE_CHUNK_PAUSE_SECONDS > 0:
                await asyncio.sleep(PRUNE_CHUNK_PAUSE_SECONDS)

        # ── schedule_result_heads retention: an alerted head goes once its alert is older ──
        # than the cutoff. A head never alerted goes only once it is older than the cutoff by
        # the longest result_within as well, so retention never takes a row before its own
        # deadline has passed. A head listed again after its row went starts a new clock.
        result_heads_pruned = await db.prune_github_result_heads(
            alerted_before=cutoff, seen_before=cutoff - RESULT_WITHIN_MAX_SECONDS
        )

        # ── dispatch_outbox retention (ADR-0059 delta 3): two separate ─────
        # windows for success vs dead-lettered, same chunked archive-then-
        # delete shape; pending/delivering are never in either window.
        dispatch_success_cutoff = time.time() - dispatch_success_keep_days * 86400.0
        dispatch_dead_letter_cutoff = time.time() - dispatch_dead_letter_keep_days * 86400.0
        dispatch_retention_sql, dispatch_retention_params = _dispatch_retention_predicate(
            dispatch_success_cutoff, dispatch_dead_letter_cutoff
        )
        dispatch_purged = 0
        chunk_index = -1
        async for chunk_ids in _candidate_chunks(
            db,
            table="dispatch_outbox",
            where_sql=dispatch_retention_sql,
            params=dispatch_retention_params,
            size=PRUNE_CHUNK_ROWS,
        ):
            chunk_index += 1
            archive_id = archive_chunk_id(
                cutoff=dispatch_success_cutoff, chunk_index=chunk_index, kind="dispatch"
            )
            async with db.transaction() as conn:
                chunk_purged = await _prune_dispatch_chunk(
                    conn,
                    chunk_ids,
                    retention_sql=dispatch_retention_sql,
                    retention_params=dispatch_retention_params,
                    archive_destination=PRUNE_ARCHIVE_DIR,
                    archive_id=archive_id,
                )
            dispatch_purged += chunk_purged
            if PRUNE_ARCHIVE_DIR is not None and chunk_purged:
                dispatch_archive_ids.append(archive_id)
            await _after_prune_chunk_committed(chunk_index=chunk_index, chunk_ids=chunk_ids)
            # Same wait as in the session loop: let queued writers in between chunks.
            if PRUNE_CHUNK_PAUSE_SECONDS > 0:
                await asyncio.sleep(PRUNE_CHUNK_PAUSE_SECONDS)

        # Runs after the prune transactions commit — insert_admin_event opens its own
        # write transaction; nesting would self-deadlock on the sqlite write lock.
        await db.insert_admin_event(
            action="prune",
            details={
                "keep_days": keep_days,
                "cutoff": cutoff,
                "sessions_pruned": sessions_pruned,
                "sessions_retained_for_delivery": sessions_retained_for_delivery,
                "runs_pruned": runs_pruned,
                "runs_retained_for_delivery": runs_retained_for_delivery,
                "sessions_with_unverified_delivery": sessions_unverified,
                "runs_with_unverified_delivery": runs_unverified,
                "result_heads_pruned": result_heads_pruned,
                "dispatch_success_keep_days": dispatch_success_keep_days,
                "dispatch_dead_letter_keep_days": dispatch_dead_letter_keep_days,
                "dispatch_purged": dispatch_purged,
                "archived": PRUNE_ARCHIVE_DIR is not None,
                "archive_ids": {
                    "sessions": session_archive_ids,
                    "runs": run_archive_ids,
                    "dispatch": dispatch_archive_ids,
                },
            },
            actor=actor,
        )

    _log.info(
        "Prune old data (keep_days=%d, cutoff=%.0f): sessions=%d retained_for_delivery=%d "
        "runs=%d runs_retained_for_delivery=%d dispatch=%d",
        keep_days,
        cutoff,
        sessions_pruned,
        sessions_retained_for_delivery,
        runs_pruned,
        runs_retained_for_delivery,
        dispatch_purged,
    )
    return {
        "sessions_pruned": sessions_pruned,
        "runs_pruned": runs_pruned,
        "dispatch_purged": dispatch_purged,
    }


async def vacuum_state_db(
    *,
    actor: str = "studio_db_maintenance",
) -> dict[str, str]:
    """Run ``VACUUM`` (exclusive lock) and write an audit event; call after ``prune_old_data()``."""
    if state_db_known_absent():
        return {"status": "skipped"}

    async with StateDB() as db:
        await db.vacuum()
        await db.insert_admin_event(action="vacuum", details={}, actor=actor)

    _log.info("VACUUM complete")
    return {"status": "ok"}
