# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import base64
import heapq
import json
import math
import re
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from functools import partial as _partial
from typing import Any, Literal
from urllib.parse import quote

import aiosqlite
from fastapi import HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, field_validator

from lionagi._errors import NotFoundError
from lionagi.ln.concurrency import sleep
from lionhub.orchestration.state_store import (  # noqa: F401 -- preserve the compatibility import
    _user_label_selection,
    require_file_store,
    store_exists,
    store_path,
    table_columns,
)
from lionhub.orchestration.state_store import open_db as _open_db
from lionhub.serve.daemon.routes import studio_route
from lionhub.serve.daemon.services._io import parse_json_col as _parse_json_col
from lionhub.serve.daemon.services.artifact_verification import resolve_artifact_verification
from lionhub.serve.daemon.services.control_consumers import session_has_control_consumer
from lionhub.state.claude_mirror import _observed_mirror_identifier, session_db_id
from lionhub.state.db import SESSION_TERMINAL_STATUSES, StateDB
from lionhub.state.session_naming import normalize_session_user_label, resolve_display_name

from ._session_tail import (
    SessionTailRegistry,
    StreamResyncError,
    _Frontier,
    capture_frontiers,
)

SESSION_DONE_STABLE_SECS = 60.0


def _reusable_collection_json(raw: Any, ids: Any) -> str | None:
    """Return captured JSON only when json_each preserves decoded string IDs exactly.

    ASCII strings avoid SQLite JSON escape decoding differences, no backslash ensures
    the raw values need no escape processing, and the size bound prevents whitespace
    from making the reused SQL bind larger than default json.dumps output.
    """
    if (
        not isinstance(ids, list)
        or not ids
        or not all(isinstance(mid, str) and mid.isascii() for mid in ids)
        or not isinstance(raw, str)
        or "\\" in raw
        or len(raw) > sum(len(mid) + 4 for mid in ids)
    ):
        return None
    return raw


def _session_tail_registry(request: Request | None) -> SessionTailRegistry:
    if request is None:
        raise HTTPException(status_code=503, detail="Live streams require an application context")
    registry = getattr(request.app.state, "session_tail_registry", None)
    if registry is None:
        registry = SessionTailRegistry(store_path())
        request.app.state.session_tail_registry = registry
    if registry.path != store_path():
        raise HTTPException(
            status_code=409, detail=StreamResyncError("frontier_unavailable").detail
        )
    return registry


def _live_tail_response(subscriber: Any) -> Any:
    from starlette.responses import StreamingResponse

    from lionagi.ln.concurrency import CancelScope
    from lionhub.serve.daemon.services._sse import SSE_HEADERS

    class LiveTailResponse(StreamingResponse):
        async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
            try:
                await super().__call__(scope, receive, send)
            finally:
                # This lease exists before body iteration; even a failed header
                # send or an unstarted generator must release it.
                with CancelScope(shield=True):
                    await subscriber.owner.registry.unsubscribe(subscriber)

    return LiveTailResponse(
        subscriber.frames(), media_type="text/event-stream", headers=SSE_HEADERS
    )


class SessionLabelBody(BaseModel):
    """An omitted label preserves it; null or a blank string clears it."""

    model_config = ConfigDict(extra="forbid")

    user_label: str | None = None

    @field_validator("user_label")
    @classmethod
    def _normalize_label(cls, value: str | None) -> str | None:
        return normalize_session_user_label(value)


def display_model(value: Any) -> Any:
    """A model column fit to show: the provider CLIs stamp ``<synthetic>`` on
    their internal bookkeeping turns and the mirror copies it verbatim — it is
    not a model name, so every projection drops it rather than rendering the
    literal angle brackets in a model chip."""
    return None if value == "<synthetic>" else value


def display_cost(value: Any, provider: Any) -> Any:
    """A cost column fit to show. Codex runs' spend is not actually tracked
    yet: the stored figure is derived from a pricing table known to be wrong,
    and a plausible-wrong dollar amount is worse than an honest unknown. The
    cost-visibility contract already reserves NULL for "never reported", so
    codex rows project as NULL until real tracking lands."""
    return None if provider == "codex" else value


def _parse_metadata(raw: str | None) -> dict[str, Any] | None:
    if not raw:
        return None
    meta = _parse_json_col(raw)
    return meta if isinstance(meta, dict) else None


def _graph_from_metadata(raw: str | None) -> dict[str, Any] | None:
    """Build a DAG graph from session node_metadata (agents + operations)."""
    if not raw:
        return None
    try:
        meta = json.loads(raw) if isinstance(raw, str) else raw
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(meta, dict):
        return None
    early_graph = meta.get("early_graph")
    if isinstance(early_graph, dict) and early_graph.get("nodes"):
        # Compiled workflow-exec graph already carries authored node ids +
        # edges in this shape — pass through, no re-derivation.
        return early_graph
    agents = meta.get("agents") or []
    operations = meta.get("operations") or []
    if not operations:
        return None
    agent_map = {a["id"]: a for a in agents if isinstance(a, dict) and "id" in a}
    nodes = []
    edges = []
    for op in operations:
        if not isinstance(op, dict) or "id" not in op:
            continue
        agent = agent_map.get(op.get("agent_id", ""), {})
        depends_on = op.get("depends_on", [])
        if not isinstance(depends_on, list):
            depends_on = []
        nodes.append(
            {
                "id": op["id"],
                "label": op["id"],
                "role": agent.get("name", ""),
                "assignment": agent.get("model", ""),
                "prompt": "",
                "capacity": 1,
                "timeout": None,
                "inputs": depends_on,
                "outputs": [],
            }
        )
        for dep in depends_on:
            edges.append(
                {
                    "id": f"e-{dep}-{op['id']}",
                    "source": dep,
                    "target": op["id"],
                    "mode": "simple",
                }
            )
    return {"nodes": nodes, "edges": edges} if nodes else None


# What one session read is allowed to decode: three independent ceilings (rows, per-row size,
# total decoded), since none of them bounds the others.

# What one message payload may decode to, enforced in SQL before a parser runs. An oversized
# row is withheld (not dropped), and the read reports itself as bounded.
MAX_ACTION_CONTENT_CHARS = 1_048_576

# What one session read may decode in total, across every row it holds.
MAX_HYDRATED_CONTENT_CHARS = 64 * 1_048_576

# How many rows one session read may hold, across every reader. A withheld row decodes nothing,
# so without this a stream of withheld rows would cost nothing and run unbounded.
MAX_HYDRATED_ROWS = 50_000

# What one session read may put through a JSON parser to recover withheld rows' link ids. The
# decode ceiling does not cover this: a withheld row decodes nothing, so a run of withheld rows
# costs no characters and would leave the parsing work unbounded.
MAX_SCANNED_CONTENT_CHARS = 64 * 1_048_576

# How many action rows one session detail pulls, newest first, across all branches; every
# aggregate derived from action messages reads this same set and reports when it binds.
MAX_HYDRATED_ACTION_MESSAGES = 20_000

# How many distinct file paths one session detail will collect, over the whole run. Generous
# enough that an ordinary session never meets it; reported when it does.
MAX_ACTION_FILE_PATHS = 5_000

# What the file-path union may weigh in bytes, since a row count alone says nothing about path
# length. Both ceilings report through the same cut flag.
MAX_ACTION_FILE_PATH_BYTES = 1_048_576

# How many action rows the file-path union will scan before stopping -- bounds the work of
# reaching an answer, not the answer itself.
MAX_ACTION_FILE_ROWS_SCANNED = 200_000

# Max length for an extracted action_request_id/action_response_id link, cut well below any real
# id so a writer cannot route a payload out through those keys.
MAX_ACTION_ID_CHARS = 256

# How much text SQLite may scan to recover a withheld row's link id -- separate from the decode
# ceiling because finding a short id still means parsing the whole document.
MAX_ACTION_ID_SCAN_CHARS = 16 * MAX_ACTION_CONTENT_CHARS

# Only a withheld row needs its ids extracted this way; a kept payload already carries them.
# json_valid guards non-JSON content, since json_extract would otherwise abort the whole query.
# The length guard is in the WHERE rather than the column, so a row past the scan ceiling is
# filtered before the parser sees it instead of parsed and then discarded.
_ACTION_ID = (
    "substr(json_extract(CASE WHEN json_valid(m.content) THEN m.content END, '$.{key}'), "
    f"1, {MAX_ACTION_ID_CHARS})"
)

# Select only the versioned model marker from bounded metadata. Message usage and
# producer IDs stay out of history and both tail transports.
_MIRROR_ATTRIBUTION_PATH = "$.mirror_attribution"
_SERVED_MODEL = (
    "CASE WHEN m.role = 'assistant' AND length(m.node_metadata) <= 4096 THEN "
    "CASE WHEN json_valid(m.node_metadata) THEN "
    f"CASE WHEN json_type(m.node_metadata, '{_MIRROR_ATTRIBUTION_PATH}.version') = 'integer' "
    f"AND json_extract(m.node_metadata, '{_MIRROR_ATTRIBUTION_PATH}.version') = 1 "
    f"AND json_extract(m.node_metadata, '{_MIRROR_ATTRIBUTION_PATH}.source') = 'claude_jsonl' "
    f"AND json_type(m.node_metadata, '{_MIRROR_ATTRIBUTION_PATH}.served_model') = 'text' "
    f"THEN json_extract(m.node_metadata, '{_MIRROR_ATTRIBUTION_PATH}.served_model') "
    "END END END"
)

_BOUNDED_CONTENT_COLUMNS = (
    "CASE WHEN length(m.content) > ? THEN NULL ELSE m.content END AS content, "
    "CASE WHEN length(m.content) > ? THEN 1 ELSE 0 END AS content_oversized, "
    "CASE WHEN length(m.content) > ? THEN 0 ELSE length(m.content) END AS content_length, "
    # The charged length is 0 for a withheld row, so its true size is carried separately to
    # bound what the link-id pass may parse.
    "length(m.content) AS content_bytes, "
    f"{_SERVED_MODEL} AS mirrored_served_model"
)


class _HydrationBudget:
    """Decode budget for one session read, shared across every reader instead of per-call."""

    __slots__ = ("exhausted", "remaining", "rows_remaining", "scan_remaining")

    def __init__(
        self, total: int | None = None, rows: int | None = None, scan: int | None = None
    ) -> None:
        # Read here, not as a default argument, so it reflects the current module constant
        # rather than freezing whatever it was when this file was imported.
        self.remaining = MAX_HYDRATED_CONTENT_CHARS if total is None else total
        self.rows_remaining = MAX_HYDRATED_ROWS if rows is None else rows
        # One request reads many branches and aggregates; the parse allowance is spent
        # across all of them, or each call would get the whole ceiling again.
        self.scan_remaining = MAX_SCANNED_CONTENT_CHARS if scan is None else scan
        self.exhausted = False

    def admits_scan(self, chars: int) -> bool:
        """Charge one withheld row's payload against the request-wide parse allowance."""
        if chars > self.scan_remaining:
            return False
        self.scan_remaining -= chars
        return True

    def admits(self, chars: int) -> bool:
        """Charge one row against both the character and row allowances, or refuse it."""
        if chars > self.remaining or self.rows_remaining <= 0:
            self.exhausted = True
            return False
        self.remaining -= chars
        self.rows_remaining -= 1
        return True


def _format_message(row: aiosqlite.Row | dict[str, Any]) -> dict[str, Any]:
    """Shape one hydrated message row; requires `_BOUNDED_CONTENT_COLUMNS` in the query."""
    withheld = bool(row["content_oversized"])
    formatted = {
        "id": row["id"],
        "role": row["role"],
        "content": _parse_json_col(row["content"]),
        # The row is still listed with identity/timing intact; a reader must be able to tell
        # a withheld payload apart from a message that carried no content.
        "content_withheld": withheld,
        "sender": row["sender"],
        "timestamp": row["created_at"],
        "lion_class": row["lion_class_str"] or "",
    }
    model = _observed_mirror_identifier(row["mirrored_served_model"])
    if model is not None:
        formatted["model_attribution"] = {
            "version": 1,
            "source": "claude_jsonl",
            "served_model": model,
        }
    return formatted


async def _fetch_action_link_ids(
    db: aiosqlite.Connection, sized: list[tuple[str, int]], budget: _HydrationBudget
) -> dict[str, dict[str, str]]:
    """Recover action link ids for withheld rows, under the request-wide parse ceiling.

    `sized` is (message id, true content length) for withheld rows only; a kept payload already
    carries its ids. Rows are taken in order until the shared allowance is spent, so the work
    this costs is bounded by bytes across the whole request rather than per call or per row.
    """
    budgeted: list[str] = []
    for msg_id, content_bytes in sized:
        if content_bytes > MAX_ACTION_ID_SCAN_CHARS or not budget.admits_scan(content_bytes):
            continue
        budgeted.append(msg_id)

    links: dict[str, dict[str, str]] = {}
    for start in range(0, len(budgeted), 500):
        chunk = budgeted[start : start + 500]
        placeholders = ",".join("?" for _ in chunk)
        cur = await db.execute(
            f"""
            SELECT m.id,
                   {_ACTION_ID.format(key="action_request_id")} AS action_request_id,
                   {_ACTION_ID.format(key="action_response_id")} AS action_response_id
            FROM messages m
            WHERE m.id IN ({placeholders}) AND length(m.content) <= ?
            """,  # noqa: S608
            [*chunk, MAX_ACTION_ID_SCAN_CHARS],
        )
        rows = await cur.fetchall()
        await cur.close()
        for row in rows:
            found = {
                key: str(row[key])
                for key in ("action_request_id", "action_response_id")
                if row[key]
            }
            if found:
                links[row["id"]] = found
    return links


def _withheld_sizes(messages: list[dict[str, Any]], sizes: dict[str, int]) -> list[tuple[str, int]]:
    """(id, true length) per withheld row, in the order taken, once each.

    A message reachable from several branches appears once per branch; charging its size per
    appearance would spend the scan ceiling on a payload read a single time.
    """
    seen: set[str] = set()
    out: list[tuple[str, int]] = []
    for msg in messages:
        msg_id = msg["id"]
        if msg.get("content_withheld") and msg_id not in seen:
            seen.add(msg_id)
            out.append((msg_id, sizes.get(msg_id, 0)))
    return out


# A listing whose SQL carries no LIMIT examines every session, every branch and
# every progression regardless of how few rows the caller asked for -- appending
# LIMIT to that statement does not help, because a limit bounds rows returned
# and not rows examined. So the page is chosen first, from an indexed scan of
# `sessions` alone, and only that page is joined against branches/progressions.
# Callers that want a whole-store answer must ask for it a page at a time.
MAX_SESSION_PAGE = 500


# SQLite LIKE's own wildcards, '%' and '_', are otherwise live inside a
# contains-filter value: a search for "50%" would match every row instead of
# rows containing the literal substring "50%". Escaping is applied to every
# LIKE operand this module builds, not just search — a stray '%'/'_' in a
# playbook-name filter has the same bug.
_LIKE_ESCAPE_CHAR = "\\"


def _escape_like(value: str) -> str:
    return (
        value.replace(_LIKE_ESCAPE_CHAR, _LIKE_ESCAPE_CHAR * 2)
        .replace("%", f"{_LIKE_ESCAPE_CHAR}%")
        .replace("_", f"{_LIKE_ESCAPE_CHAR}_")
    )


class SessionFilter:
    """Filters the runs/sessions listings share, pushed into SQL so they select
    the page rather than discard rows after the whole store has been read."""

    def __init__(
        self,
        *,
        playbook: str | None = None,
        statuses: set[str] | None = None,
        project: str | None = None,
        project_null: bool = False,
        tags: list[str] | None = None,
        search: str | None = None,
        kinds: set[str] | None = None,
    ) -> None:
        self.playbook = playbook
        self.statuses = statuses
        self.project = project
        self.project_null = project_null
        self.tags = list(dict.fromkeys(tags)) if tags else None
        self.search = search
        self.kinds = kinds

    def where(self, *, user_label_available: bool = True) -> tuple[str, list[Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        # A mirrored CLI transcript attributed to the run that spawned it as
        # its engine (see claude_mirror.link_engine_child_session) duplicates
        # that canonical run in every listing; the pair collapses here. The
        # row itself stays readable by id.
        clauses.append("json_extract(s.node_metadata, '$.engine_parent_run_id') IS NULL")
        if self.playbook:
            clauses.append(
                "LOWER(COALESCE(s.playbook_name, '')) LIKE '%' || LOWER(?) || '%' "
                f"ESCAPE '{_LIKE_ESCAPE_CHAR}'"
            )
            params.append(_escape_like(self.playbook))
        if self.search:
            escaped = _escape_like(self.search)
            name_columns = ["s.name", "s.agent_name"]
            if user_label_available:
                name_columns.append("s.user_label")
            clauses.append(
                "("
                + " OR ".join(
                    f"LOWER(COALESCE({column}, '')) LIKE '%' || LOWER(?) || '%' "
                    f"ESCAPE '{_LIKE_ESCAPE_CHAR}'"
                    for column in name_columns
                )
                + ")"
            )
            params.extend([escaped] * len(name_columns))
        if self.statuses:
            ordered = sorted(self.statuses)
            placeholders = ",".join("?" for _ in ordered)
            # Legacy rows carry NULL status and read as "completed" everywhere else.
            null_clause = " OR s.status IS NULL" if "completed" in self.statuses else ""
            clauses.append(f"(s.status IN ({placeholders}){null_clause})")
            params.extend(ordered)
        if self.kinds:
            # Facet vocabulary: "show" covers both spellings the writers have
            # used for a show-driven play root. Legacy rows carry NULL
            # invocation_kind and read as plain agent runs everywhere else,
            # so the agent facet admits them too.
            expanded_set: set[str] = set()
            for kind in self.kinds:
                expanded_set.update({"show", "show-play"} if kind == "show" else {kind})
            expanded = sorted(expanded_set)
            placeholders = ",".join("?" for _ in expanded)
            null_clause = " OR s.invocation_kind IS NULL" if "agent" in self.kinds else ""
            clauses.append(f"(s.invocation_kind IN ({placeholders}){null_clause})")
            params.extend(expanded)
        if self.project_null:
            clauses.append("s.project IS NULL")
        elif self.project:
            clauses.append("s.project = ?")
            params.append(self.project)
        if self.tags:
            placeholders = ",".join("?" for _ in self.tags)
            clauses.append(
                f"s.id IN (SELECT session_id FROM run_tags WHERE tag IN ({placeholders})"  # noqa: S608
                " GROUP BY session_id HAVING COUNT(DISTINCT tag) = ?)"
            )
            params.extend([*self.tags, len(self.tags)])
        return "WHERE " + " AND ".join(clauses), params


async def count_sessions(where: SessionFilter | None = None) -> int:
    """Total matching sessions, without reading a single branch or progression."""
    require_file_store()
    if not store_exists():
        return 0
    async with _open_db(store_path()) as db:
        user_label = await _user_label_selection(db, alias="s")
        clause, params = (where or SessionFilter()).where(
            user_label_available=user_label != "NULL AS user_label"
        )
        cur = await db.execute(
            f"SELECT COUNT(*) AS n FROM sessions s {clause}",  # noqa: S608
            params,
        )
        row = await cur.fetchone()
    return int(row["n"]) if row else 0


# "cost" sorts unreported (NULL total_cost_usd) after every reported value,
# including a genuine $0.00 — `total_cost_usd IS NULL` evaluates to 0/1 and
# sorts ascending first, so reported rows (0) always precede unreported (1).
_SESSION_SORTS: dict[str, str] = {
    "recent": "s.updated_at DESC",
    "cost": "s.total_cost_usd IS NULL, s.total_cost_usd DESC, s.updated_at DESC",
}

_VISIBLE_INDEX = "idx_sessions_recent_visible"
_VISIBLE_PREDICATE = (
    "node_metadata IS NULL OR NOT json_valid(node_metadata) "
    "OR json_extract(node_metadata, '$.engine_parent_run_id') IS NULL"
)


def _sql_tokens(sql: str) -> list[str]:
    """Compare an index definition without changing quoted SQL literals."""
    tokens = re.findall(r"'(?:''|[^'])*'|[A-Za-z_][A-Za-z_0-9]*|[^\s]", sql)
    return [token if token.startswith("'") else token.lower() for token in tokens]


async def _has_compatible_visible_index(db: Any) -> bool:
    """Use the optional index only when its definition and tie order are known."""
    cursor = await db.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = ? AND tbl_name = 'sessions'",
        (_VISIBLE_INDEX,),
    )
    row = await cursor.fetchone()
    await cursor.close()
    if row is None or row["sql"] is None:
        return False
    definitions = {
        tuple(
            _sql_tokens(
                f"CREATE INDEX {_VISIBLE_INDEX} ON sessions(updated_at {direction}) "
                f"WHERE {_VISIBLE_PREDICATE}"
            )
        )
        for direction in ("ASC", "DESC")
    }
    if tuple(_sql_tokens(row["sql"])) not in definitions:
        return False

    keys = []
    for index in (_VISIBLE_INDEX, "idx_sessions_updated"):
        cursor = await db.execute(f"PRAGMA index_xinfo('{index}')")  # noqa: S608 -- fixed names
        rows = await cursor.fetchall()
        await cursor.close()
        keys.append([(item["name"], item["desc"], item["coll"]) for item in rows if item["key"]])
    # Backward scans of ascending and forward scans of descending indexes order
    # equal timestamps differently; keep the existing path if they differ.
    return keys[0] == keys[1] and keys[0] in (
        [("updated_at", 0, "BINARY")],
        [("updated_at", 1, "BINARY")],
    )


async def _approximate_end_selection(db: Any, *, alias: str = "") -> str:
    """How to read the approximate-end flag from the store in front of us.

    A store written before this column existed has no approximate ends
    recorded, so a constant zero is the honest answer for it rather than a
    degraded one: it is exactly what the version that wrote the store reported
    for every row. Naming the column unconditionally would instead fail the
    whole read, and these connections cannot migrate the store to avoid that.
    """
    prefix = f"{alias}." if alias else ""
    if "ended_at_is_approximate" in await table_columns(db, "sessions"):
        return f"{prefix}ended_at_is_approximate"
    return "0 AS ended_at_is_approximate"


async def list_sessions(
    *,
    limit: int = MAX_SESSION_PAGE,
    offset: int = 0,
    where: SessionFilter | None = None,
    sort: str = "recent",
    by_created: bool = False,
    before: tuple[float, str] | None = None,
) -> list[dict[str, Any]]:
    """One page of sessions, newest first (or highest-cost first).

    Branch and progression aggregates read only selected sessions. Filtering,
    cost sorting, and OFFSET pagination may require work beyond the page.

    ``by_created`` orders by creation time and id instead of ``sort``. Neither
    changes once a session is written, so ``before`` (the ``(created_at, id)``
    of the previous page's last row) continues that order where it left off
    even while the rows already read are updated or finish.
    """
    if before is not None and not by_created:
        raise ValueError("A keyset position continues only the creation-ordered listing")
    require_file_store()
    if not store_exists():
        return []

    limit = max(1, min(int(limit), MAX_SESSION_PAGE))
    offset = max(0, int(offset))
    order_by = (
        "s.created_at DESC, s.id DESC"
        if by_created
        else _SESSION_SORTS.get(sort, _SESSION_SORTS["recent"])
    )

    async with _open_db(store_path()) as db:
        # run_tags is created lazily on first tag write, so a tag filter would
        # fail on a store that has never been tagged.
        if (where or SessionFilter()).tags:
            from lionhub.serve.daemon.services.run_tags_store import _ensure_table

            await _ensure_table(db)
        approximate_end = await _approximate_end_selection(db, alias="s")
        user_label = await _user_label_selection(db, alias="s")
        clause, params = (where or SessionFilter()).where(
            user_label_available=user_label != "NULL AS user_label"
        )
        if before is not None:
            clause += " AND (s.created_at, s.id) < (?, ?)"
            params = [*params, *before]
        recent_unfiltered = sort == "recent" and (
            where is None
            or (
                type(where) is SessionFilter
                and not any(
                    (
                        where.playbook,
                        where.statuses,
                        where.project,
                        where.project_null,
                        where.tags,
                        where.search,
                        where.kinds,
                    )
                )
            )
        )
        if by_created:
            # That path reads the update-time index, which is not this order.
            recent_unfiltered = False
        page_cte = f"""
            WITH page AS (
                SELECT s.id AS page_id
                FROM sessions s
                {clause}
                ORDER BY {order_by}
                LIMIT ? OFFSET ?
            )
        """  # noqa: S608 -- fixed filter/sort SQL; values remain bound
        page_source = "page CROSS JOIN sessions s ON s.id = page.page_id"
        page_where = ""
        page_limit = ""
        if recent_unfiltered:
            # Pin schema and data while deciding whether the direct projection
            # can use this index without evaluating aggregates before a sort.
            await db.execute("BEGIN")
            cursor = await db.execute("PRAGMA index_list(sessions)")
            indexes = await cursor.fetchall()
            await cursor.close()
            recent_unfiltered = any(
                row["name"] == "idx_sessions_updated" and not row["partial"] for row in indexes
            )
        fallback = (page_cte, page_source, page_where, page_limit)
        visible_index = False
        if recent_unfiltered:
            page_cte = ""
            page_source = "sessions s INDEXED BY idx_sessions_updated"
            page_where = clause
            page_limit = "LIMIT ? OFFSET ?"
            if await _has_compatible_visible_index(db):
                visible_index = True
                page_source = f"sessions s INDEXED BY {_VISIBLE_INDEX}"
                # Keep the original predicate as well: malformed metadata must
                # still fail when the listing reaches it.
                predicate = _VISIBLE_PREDICATE.replace("node_metadata", "s.node_metadata")
                page_where = f"WHERE ({predicate}) AND " + clause.removeprefix("WHERE ")

        def listing_sql() -> str:
            return f"""
            {page_cte}
            SELECT
                s.id,
                s.run_id,
                s.name,
                {user_label},
                s.created_at,
                s.updated_at,
                s.playbook_name,
                s.agent_name,
                s.invocation_kind,
                s.show_topic,
                s.show_play_name,
                s.artifacts_path,
                s.artifact_contract_json,
                s.artifact_verification_json,
                s.source_kind,
                s.status,
                s.started_at,
                s.ended_at,
                {approximate_end},
                s.last_message_at,
                s.invocation_id,
                s.model,
                s.provider,
                s.effort,
                s.agent_hash,
                s.project,
                s.project_source,
                s.status_reason_code,
                s.status_reason_summary,
                s.node_metadata,
                s.total_cost_usd,
                s.input_tokens,
                s.output_tokens,
                (
                    SELECT COUNT(*)
                    FROM branches b
                    WHERE b.session_id = s.id
                ) AS branch_count,
                COALESCE((
                    SELECT SUM(json_array_length(p.collection))
                    FROM branches b
                    JOIN progressions p ON p.id = b.progression_id
                    WHERE b.session_id = s.id
                ), 0) AS message_count
            FROM {page_source}
            {page_where}
            ORDER BY {order_by}
            {page_limit}
            """  # noqa: S608 -- SQL fragments are fixed and filter values are bound

        query_params = [*params, limit, offset]
        sql = listing_sql()
        if recent_unfiltered:
            cursor = await db.cursor()
            try:
                try:
                    await cursor.execute("EXPLAIN QUERY PLAN " + sql, query_params)
                except aiosqlite.OperationalError as exc:
                    if not visible_index or str(exc).lower() != "no query solution":
                        raise
                    # A stale or unusable optional index must not break old
                    # stores. Return to the same ordered path as before.
                    page_source = "sessions s INDEXED BY idx_sessions_updated"
                    page_where = clause
                    sql = listing_sql()
                    await cursor.execute("EXPLAIN QUERY PLAN " + sql, query_params)
                plan = await cursor.fetchall()
            finally:
                await cursor.close()
            if any(
                "TEMP B-TREE" in row[3].upper() and "ORDER BY" in row[3].upper() for row in plan
            ):
                page_cte, page_source, page_where, page_limit = fallback
                sql = listing_sql()
        cur = await db.execute(sql, query_params)
        rows = await cur.fetchall()

    return [
        {
            "id": row["id"],
            # Nullable CLI-run provenance. This is not the Session identity
            # used by Studio routes and can be shared by several Sessions.
            "run_id": row["run_id"],
            # An explicit label wins over structured identity and the raw,
            # possibly prompt-derived name — see resolve_display_name().
            "name": resolve_display_name(dict(row)),
            "user_label": row["user_label"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"] or 0.0,
            "node_metadata": row["node_metadata"],
            "branch_count": row["branch_count"],
            "message_count": row["message_count"],
            # ADR-0057: read status directly from column;
            # fall back to "completed" only for legacy rows where status is NULL.
            "status": row["status"] or "completed",
            "started_at": row["started_at"],
            "ended_at": row["ended_at"],
            "ended_at_is_approximate": bool(row["ended_at_is_approximate"]),
            # Caller (runs service) feeds this to staleness_check (ADR-0057 D6).
            "last_message_at": row["last_message_at"],
            # Optional parent skill orchestration.
            "invocation_id": row["invocation_id"],
            # Provenance disclosure — resolved values.
            "model": display_model(row["model"]),
            "provider": row["provider"],
            "effort": row["effort"],
            "agent_hash": row["agent_hash"],
            "playbook_name": row["playbook_name"],
            "agent_name": row["agent_name"],
            "invocation_kind": row["invocation_kind"],
            "show_topic": row["show_topic"],
            "show_play_name": row["show_play_name"],
            "artifacts_path": row["artifacts_path"],
            "source_kind": row["source_kind"] or "live",
            "artifact_contract_json": _parse_json_col(row["artifact_contract_json"]),
            # Resolved, not passed through: a terminal session that was contracted
            # and holds no verdict reports that absence here exactly as the detail
            # route does. Returning the raw column instead would give the two
            # routes different answers for the same session, which is the
            # conflation this state exists to remove.
            #
            # artifacts_path is withheld deliberately, and the row does carry one.
            # Supplying it would enable the live-progress arm, which reads the
            # artifacts directory per row -- a filesystem walk for every running
            # session on a paginated list that Studio polls. Withholding it leaves
            # the two cheap arms intact (a stored verdict still wins, terminal
            # absence is still named) and declines only the live read, which
            # belongs to a single-session view.
            "artifact_verification_json": resolve_artifact_verification(
                _parse_json_col(row["artifact_verification_json"]),
                status=row["status"] or "completed",
                contract=_parse_json_col(row["artifact_contract_json"]),
                artifacts_path=None,
            ),
            # ADR-0063: project detection.
            "project": row["project"],
            "project_source": row["project_source"],
            # ADR-0057: denormalized status reason for the hot read path.
            "status_reason_code": row["status_reason_code"],
            "status_reason_summary": row["status_reason_summary"],
            # Cost-visibility contract: NULL means the provider never reported
            # a cost for this session (unknown), never coerced to 0.0 (free).
            "total_cost_usd": display_cost(row["total_cost_usd"], row["provider"]),
            "input_tokens": row["input_tokens"],
            "output_tokens": row["output_tokens"],
        }
        for row in rows
    ]


async def list_project_counts() -> list[dict[str, Any]]:
    """Per-project run counts via a cheap GROUP BY (no branch/message join)."""
    require_file_store()
    if not store_exists():
        return []
    async with _open_db(store_path()) as db:
        cur = await db.execute(
            """
            SELECT project,
                   COUNT(*) AS count,
                   MAX(updated_at) AS last_activity
            FROM sessions
            WHERE json_extract(node_metadata, '$.engine_parent_run_id') IS NULL
            GROUP BY project
            """
        )
        rows = await cur.fetchall()
    return [
        {
            "project": row["project"],
            "count": row["count"],
            "last_activity": row["last_activity"],
        }
        for row in rows
    ]


# Long-lived sessions accumulate tens of thousands of messages; detail
# responses window from the tail to avoid freezing the client.
DEFAULT_MESSAGE_LIMIT = 200
MAX_MESSAGE_LIMIT = 1000


class MessageCursorError(ValueError):
    """A message_cursor is malformed, session-mismatched, or references a stale anchor."""


_MessageAnchor = str | tuple[int, str]


def _encode_message_cursor(
    session_id: str, limit: int, branch_anchors: dict[str, _MessageAnchor]
) -> str:
    version = 2 if any(isinstance(anchor, tuple) for anchor in branch_anchors.values()) else 1
    payload = {
        "v": version,
        "session_id": session_id,
        "limit": limit,
        "branch_anchors": branch_anchors,
    }
    raw = json.dumps(payload, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode_message_cursor(token: str, *, session_id: str, limit: int) -> dict[str, _MessageAnchor]:
    try:
        padded = token + "=" * (-len(token) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode()))
    except Exception as exc:
        raise MessageCursorError(f"Malformed message_cursor: {token!r}") from exc
    if not isinstance(payload, dict) or payload.get("v") not in (1, 2):
        raise MessageCursorError(f"Unsupported message_cursor: {token!r}")
    if payload.get("session_id") != session_id:
        raise MessageCursorError("message_cursor belongs to a different session")
    if payload.get("limit") != limit:
        raise MessageCursorError("message_cursor does not match message_limit")
    anchors = payload.get("branch_anchors")
    if not isinstance(anchors, dict):
        raise MessageCursorError("message_cursor is missing branch_anchors")
    parsed = {}
    for branch, anchor in anchors.items():
        if isinstance(anchor, str):
            parsed[branch] = anchor
        elif (
            payload["v"] == 2
            and isinstance(anchor, list)
            and len(anchor) == 2
            and type(anchor[0]) is int
            and 0 <= anchor[0] < 2**63
            and isinstance(anchor[1], str)
        ):
            parsed[branch] = (anchor[0], anchor[1])
        else:
            raise MessageCursorError("Invalid branch anchor in message_cursor")
    return parsed


class SessionStreamCursorError(ValueError):
    """A session-message stream cursor is malformed or belongs to another session."""


def _encode_session_stream_cursor(
    session_id: str, created_at: float, message_id: str, branch_id: str
) -> str:
    """Name the exact row a reconnecting client already has.

    Carries the same three parts the in-connection cursor sorts on, so a resumed
    stream lands where the dropped one stopped rather than at the head of a group
    sharing one timestamp.
    """
    raw = json.dumps(
        {
            "v": 1,
            "session_id": session_id,
            "created_at": created_at,
            "message_id": message_id,
            "branch_id": branch_id,
        },
        separators=(",", ":"),
    ).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode_session_stream_cursor(token: str, *, session_id: str) -> tuple[float, str, str]:
    if not token or len(token) > 4096:
        raise SessionStreamCursorError("Malformed session stream cursor")
    try:
        padded = token + "=" * (-len(token) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode()))
    except Exception as exc:
        raise SessionStreamCursorError("Malformed session stream cursor") from exc
    if not isinstance(payload, dict) or payload.get("v") != 1:
        raise SessionStreamCursorError("Unsupported session stream cursor")
    if payload.get("session_id") != session_id:
        raise SessionStreamCursorError("Session stream cursor belongs to a different session")
    created_at = payload.get("created_at")
    message_id = payload.get("message_id")
    branch_id = payload.get("branch_id")
    if (
        isinstance(created_at, bool)
        or not isinstance(created_at, (int, float))
        or not math.isfinite(created_at)
        or not isinstance(message_id, str)
        or not message_id
        or not isinstance(branch_id, str)
        or not branch_id
    ):
        raise SessionStreamCursorError("Malformed session stream cursor")
    return float(created_at), message_id, branch_id


# Names "the newest end", so a branch whose first page can't afford a single row still stays in
# the cursor instead of reading as exhausted and losing its messages. No UUID can collide with it.
_NEWEST_ANCHOR = "@newest"


def _window_message_ids(
    msg_ids: list[str],
    *,
    branch_id: str,
    limit: int,
    cursor_anchors: dict[str, _MessageAnchor] | None,
    legacy_offset: int,
) -> tuple[list[str], bool, str | None]:
    """Return (window_ids, has_older, next_anchor); cursor_anchors=None means no
    cursor was passed, an anchor-less branch entry means that branch is exhausted."""
    if cursor_anchors is not None:
        anchor = cursor_anchors.get(branch_id)
        if anchor is None:
            return [], False, None
        if anchor == _NEWEST_ANCHOR:
            end = len(msg_ids)
        elif isinstance(anchor, tuple):
            end, expected = anchor
            if end >= len(msg_ids) or msg_ids[end] != expected:
                raise MessageCursorError("message_cursor position no longer matches the branch")
        elif anchor not in msg_ids:
            raise MessageCursorError(
                f"message_cursor anchor not found in branch {branch_id!r} progression"
            )
        else:
            end = msg_ids.index(anchor)
    elif legacy_offset:
        total = len(msg_ids)
        end = max(0, total - legacy_offset)
    else:
        end = len(msg_ids)

    start = max(0, end - limit)
    window_ids = msg_ids[start:end]
    has_older = start > 0
    next_anchor = window_ids[0] if has_older and window_ids else None
    return window_ids, has_older, next_anchor


async def _collection_is_malformed(db: aiosqlite.Connection, progression_id: str | None) -> bool:
    """Whether this progression's stored collection is text SQLite cannot read as JSON."""
    try:
        async with db.execute(
            "SELECT json_valid(collection) FROM progressions WHERE id = ?", (progression_id,)
        ) as cursor:
            row = await cursor.fetchone()
    except aiosqlite.Error:
        return False
    return row is not None and row[0] == 0


async def _progression_window(
    db: aiosqlite.Connection,
    progression_id: str | None,
    *,
    limit: int,
    offset: int,
    anchor: _MessageAnchor | None,
    validate_frontier: bool,
) -> tuple[_Frontier, int, list[str]]:
    """Read a positional slice without transferring or decoding the full collection in Python."""
    tail_page = anchor == _NEWEST_ANCHOR and offset == 0 and limit > 0
    try:
        async with db.execute(
            """SELECT json_array_length(collection),
                      CASE WHEN NOT ? THEN json_extract(collection, '$[#-1]') END,
                      CASE WHEN ? THEN EXISTS (
                        SELECT 1 FROM json_each(collection) WHERE type <> 'text' OR value = ''
                      ) ELSE 0 END
               FROM progressions WHERE id = ?""",
            (tail_page, validate_frontier, progression_id),
        ) as cursor:
            row = await cursor.fetchone()
    except aiosqlite.OperationalError:
        # The inline reader treats malformed collection JSON as empty. SQLite is asked whether
        # the collection is valid JSON instead of matching its error text, which differs
        # between builds; any other storage error stays visible to the caller.
        if not await _collection_is_malformed(db, progression_id):
            raise
        row = None
    length, last, invalid = row if row else (0, None, False)
    if invalid:
        raise StreamResyncError("frontier_unavailable")
    frontier = _Frontier(progression_id, length, last)
    if anchor is None:
        return frontier, 0, []
    if anchor == _NEWEST_ANCHOR:
        end = max(0, length - offset)
    elif isinstance(anchor, tuple):
        end, expected = anchor
        async with db.execute(
            "SELECT json_extract(collection, ?) FROM progressions WHERE id = ? AND json_valid(collection)",
            (f"$[{end}]", progression_id),
        ) as cursor:
            at = await cursor.fetchone()
        if at is None or at[0] != expected:
            raise MessageCursorError("message_cursor position no longer matches the branch")
    else:
        # Cursors emitted by inline and older releases identify the first occurrence.
        async with db.execute(
            """SELECT j.key FROM progressions p, json_each(p.collection) j
                WHERE p.id = ? AND json_valid(p.collection) AND j.value = ? ORDER BY j.key LIMIT 1""",
            (progression_id, anchor),
        ) as cursor:
            at = await cursor.fetchone()
        if at is None:
            raise MessageCursorError("message_cursor anchor not found in branch progression")
        end = at[0]
    start = max(0, end - limit)
    if start == end:
        return frontier, start, []
    # SQLite's array iterator normally emits increasing keys. OFFSET discards
    # earlier rows without reading their keys or sorting them. Check every returned
    # ordinal before using it, so a different iterator plan has the same semantics.
    async with db.execute(
        """SELECT j.key, j.value FROM progressions p, json_each(p.collection) j
           WHERE p.id = ? LIMIT ? OFFSET ?""",
        (progression_id, end - start, start),
    ) as cursor:
        rows = await cursor.fetchall()
    if len(rows) == end - start and all(row[0] == index for index, row in enumerate(rows, start)):
        ids = [row[1] for row in rows]
    else:
        async with db.execute(
            """SELECT j.value FROM progressions p, json_each(p.collection) j
               WHERE p.id = ? AND j.key >= ? AND j.key < ? ORDER BY j.key""",
            (progression_id, start, end),
        ) as cursor:
            ids = [row[0] for row in await cursor.fetchall()]
    if tail_page and ids:
        frontier = _Frontier(progression_id, length, ids[-1])
    return frontier, start, ids


def _resume_anchor(
    window_ids: list[str],
    present_ids: list[str],
    *,
    has_older: bool,
    next_anchor: str | None,
    current_anchor: _MessageAnchor | None,
    budget_refused: bool,
) -> tuple[bool, _MessageAnchor | None]:
    """Where the next page resumes: the oldest row actually delivered, or the same window again if the budget refused it."""
    if len(present_ids) == len(window_ids):
        return has_older, next_anchor
    if present_ids:
        return True, present_ids[0]
    if not budget_refused:
        return has_older, next_anchor
    return True, current_anchor or _NEWEST_ANCHOR


def _short_lion_class(lion_class: str) -> str:
    """Strip a fully-qualified lion_class path to its bare class name, so legacy
    short-name rows and canonical dotted-path rows compare equal."""
    return lion_class.rsplit(".", 1)[-1] if lion_class else lion_class


_ACTION_LION_CLASSES = (
    "lionagi.protocols.messages.action_request.ActionRequest",
    "lionagi.protocols.messages.action_response.ActionResponse",
    "ActionRequest",
    "ActionResponse",
)

# A stored text SQLite and json.loads could read differently is decoded in Python, as
# before: raw control characters, which json.loads refuses, surrogate escapes, which
# SQLite cannot hand back as Python text, and a NUL byte, where SQLite's text functions
# stop reading while json.loads reads the whole value. Everything else is read by SQL;
# escaped key names read the same both ways, and the parity test covers them. Duplicate
# keys do not: SQL reads the first and json.loads the last. The store binds content
# through its JSON column type from a Python value, which cannot hold a duplicate key, so
# only a text written outside the store can differ that way.
_UNESCAPED_CONTROL_GLOB = "*[" + "".join(chr(code) for code in range(1, 32)) + "]*"


def _stored_json_shape(column: str, *, projected_when: str) -> str:
    """SQL naming how a stored JSON object leaves SQLite: 'empty', 'raw' or 'projected'.

    'empty' is a value _action_details reads as an empty object, 'raw' is text it must
    decode itself, and 'projected' means the fields it reads are selected one by one.
    """
    return f"""CASE
        WHEN {column} IS NULL THEN 'empty'
        WHEN instr(CAST({column} AS BLOB), x'00') > 0 OR {column} GLOB :unescaped_control
            OR {column} GLOB '*\\u[dD][89a-fA-F]*' OR NOT json_valid({column}) THEN 'raw'
        WHEN json_type({column}) <> 'object' THEN 'empty'
        {projected_when}
    END"""


# The request fields _action_details reads: function, and arguments.file_path or .path.
_REQUEST_FIELDS_WHEN = """
        WHEN coalesce(json_type(request, '$.function'), 'null') NOT IN ('text', 'null')
            THEN 'raw'
        WHEN coalesce(json_type(request, '$.arguments'), 'null') <> 'object' THEN 'projected'
        WHEN coalesce(json_type(request, '$.arguments.file_path'), 'null')
            NOT IN ('text', 'null') THEN 'raw'
        WHEN coalesce(json_type(request, '$.arguments.path'), 'null')
            NOT IN ('text', 'null') THEN 'raw'
        ELSE 'projected'"""

# The response field it reads: output. A response without one reads as empty.
_RESPONSE_FIELDS_WHEN = """
        WHEN json_type(response, '$.output') IS NULL THEN 'empty'
        WHEN json_type(response, '$.output') IN ('text', 'null') THEN 'projected'
        ELSE 'raw'"""

# Only the fields of an action request and its response that _action_details reads leave
# SQLite, one row per request in progression order, so the bounded samples do not depend
# on the query plan. A text field is selected when JSON null or text; any other type sends
# the whole object to Python.
_ACTION_SCAN_SQL = f"""
WITH members AS MATERIALIZED (
    SELECT j.key AS position, j.value AS member
    FROM progressions p, json_each(p.collection) j
    WHERE p.id = :progression
),
actions AS (
    SELECT i.position, q.sender, q.created_at, q.content AS request, r.content AS response
    FROM members i
    JOIN messages q ON q.id = i.member
    JOIN message_types qt
        ON qt.type_id = q.lion_class AND qt.lion_class IN (:request_class, :request_short)
    LEFT JOIN messages r ON r.id = CASE WHEN json_valid(q.content)
            THEN json_extract(q.content, '$.action_response_id') END
        AND r.id IN (SELECT member FROM members)
        AND r.lion_class IN (
            SELECT type_id FROM message_types
            WHERE lion_class IN (:response_class, :response_short)
        )
),
shaped AS (
    SELECT position, sender, created_at, request, response,
        length(request) AS request_chars,
        {_stored_json_shape("request", projected_when=_REQUEST_FIELDS_WHEN)} AS request_shape,
        {_stored_json_shape("response", projected_when=_RESPONSE_FIELDS_WHEN)} AS response_shape
    FROM actions
)
SELECT position, sender, created_at, request_chars, request_shape, response_shape,
    CASE WHEN request_shape = 'raw' THEN request END AS request_raw,
    CASE WHEN request_shape = 'projected' THEN json_extract(request, '$.function') END
        AS function,
    CASE WHEN request_shape = 'projected' THEN json_type(request, '$.arguments') = 'object' END
        AS arguments_is_object,
    CASE WHEN request_shape = 'projected' THEN json_extract(request, '$.arguments.file_path') END
        AS file_path,
    CASE WHEN request_shape = 'projected' THEN json_extract(request, '$.arguments.path') END
        AS path_argument,
    CASE WHEN response_shape = 'raw' THEN response END AS response_raw,
    CASE WHEN response_shape = 'projected' THEN json_extract(response, '$.output') END AS output
FROM shaped
ORDER BY position
"""  # noqa: S608 -- composed only from this module's fixed SQL


def _projected_action_inputs(row: Any) -> tuple[Any, Any]:
    """The request and response values _action_details reads, rebuilt from _ACTION_SCAN_SQL."""
    if row["request_shape"] == "raw":
        content = _parse_json_col(row["request_raw"])
    elif row["request_shape"] == "projected":
        arguments = (
            {"file_path": row["file_path"], "path": row["path_argument"]}
            if row["arguments_is_object"]
            else None
        )
        content = {"function": row["function"], "arguments": arguments}
    else:
        content = None
    if row["response_shape"] == "raw":
        response = _parse_json_col(row["response_raw"])
    elif row["response_shape"] == "projected":
        response = {"output": row["output"]}
    else:
        response = None
    return content, response


def _init_message_stats() -> dict[str, Any]:
    return {
        "message_count": 0,
        "roles": {},
        "branches": {},
        "tool_call_count": 0,
        "error_count": 0,
        "errors": [],
        "files": [],
        # True when the action pass stopped at its bound, so the four fields
        # above describe the most recent action messages, not all of them.
        "bounded": False,
    }


async def _fetch_messages_by_ids(
    db: aiosqlite.Connection,
    msg_ids: list[str],
    *,
    budget: _HydrationBudget,
) -> list[dict[str, Any]]:
    """Hydrate message rows for msg_ids, chunked under SQLite's bound-variable limit, spending from the shared request budget."""
    if not msg_ids:
        return []
    chunks = [msg_ids[start : start + 500] for start in range(0, len(msg_ids), 500)]

    # Pass one decides who is paid for, reading sizes only, walked from the newest end in the
    # caller's own order -- an IN(...) query returns rows in planner order, not request order.
    admitted: list[str] = []
    for chunk in reversed(chunks):
        if budget.exhausted:
            break
        placeholders = ",".join("?" for _ in chunk)
        cur = await db.execute(
            f"SELECT m.id, length(m.content) AS content_length "  # noqa: S608
            f"FROM messages m WHERE m.id IN ({placeholders})",
            chunk,
        )
        sizes = {row["id"]: int(row["content_length"] or 0) for row in await cur.fetchall()}
        for msg_id in reversed(chunk):
            if msg_id not in sizes:
                continue
            # Charge what pass two will actually hand back, not the row's raw size: an oversized
            # row is withheld (content NULL) and costs nothing in characters.
            charged = 0 if sizes[msg_id] > MAX_ACTION_CONTENT_CHARS else sizes[msg_id]
            if not budget.admits(charged):
                break
            admitted.append(msg_id)

    # Pass two hydrates exactly what pass one paid for, so no payload crosses
    # the boundary without a charge behind it.
    rows_by_id: dict[str, dict[str, Any]] = {}
    content_bytes: dict[str, int] = {}
    for start in range(0, len(admitted), 500):
        chunk = admitted[start : start + 500]
        placeholders = ",".join("?" for _ in chunk)
        cur = await db.execute(
            f"""
            SELECT m.id, m.created_at, m.sender, m.role,
                   {_BOUNDED_CONTENT_COLUMNS},
                   mt.lion_class AS lion_class_str
            FROM messages m
            LEFT JOIN message_types mt ON m.lion_class = mt.type_id
            WHERE m.id IN ({placeholders})
            """,  # noqa: S608
            [
                MAX_ACTION_CONTENT_CHARS,
                MAX_ACTION_CONTENT_CHARS,
                MAX_ACTION_CONTENT_CHARS,
                *chunk,
            ],
        )
        async for row in cur:
            data = dict(row)
            data.pop("content_length", None)
            content_bytes[data["id"]] = int(data.get("content_bytes") or 0)
            rows_by_id[data["id"]] = _format_message(data)

    ordered = [rows_by_id[mid] for mid in msg_ids if mid in rows_by_id]
    for msg_id, found in (
        await _fetch_action_link_ids(db, _withheld_sizes(ordered, content_bytes), budget)
    ).items():
        rows_by_id[msg_id].update(found)
    return ordered


async def _fetch_role_counts(
    db: aiosqlite.Connection, msg_ids: list[str], *, collection_json: str | None = None
) -> dict[str, int]:
    """Role histogram over msg_ids via SQL GROUP BY — no message content is hydrated."""
    counts: dict[str, int] = {}
    if not msg_ids:
        return counts
    # One statement over the whole progression rather than one per 500 ids.
    cur = await db.execute(
        """SELECT m.role, COUNT(*) AS n
           FROM json_each(?) AS ids
           JOIN messages m ON m.id = ids.value
           GROUP BY m.role""",
        (json.dumps(msg_ids) if collection_json is None else collection_json,),
    )
    for row in await cur.fetchall():
        role = row["role"] or ""
        if role:
            counts[role] = row["n"]
    return counts


async def _fetch_message_bounds(
    db: aiosqlite.Connection, msg_ids: list[str], *, collection_json: str | None = None
) -> tuple[float | None, float | None]:
    """Return persisted timestamp bounds without hydrating message content."""
    if not msg_ids:
        return None, None
    cur = await db.execute(
        """SELECT MIN(m.created_at) AS first_message_at,
                  MAX(m.created_at) AS last_message_at
           FROM json_each(?) AS ids
           JOIN messages m ON m.id = ids.value""",
        (json.dumps(msg_ids) if collection_json is None else collection_json,),
    )
    row = await cur.fetchone()
    if row is None:
        return None, None
    return row["first_message_at"], row["last_message_at"]


async def _fetch_action_messages(
    db: aiosqlite.Connection,
    ids_by_branch: dict[str, list[str]],
    *,
    limit: int,
    budget: _HydrationBudget,
) -> tuple[dict[str, list[dict[str, Any]]], bool]:
    """Hydrate at most *limit* action rows session-wide, newest first, in two passes so the cap applies before payloads are read."""
    empty: dict[str, list[dict[str, Any]]] = {branch_id: [] for branch_id in ids_by_branch}
    any_ids = any(ids_by_branch.values())
    if not any_ids or limit <= 0:
        return empty, any_ids
    if budget.exhausted:
        # The display windows already spent the total. Say so rather than
        # reading a first row for free.
        return empty, True
    class_placeholders = ",".join("?" for _ in _ACTION_LION_CLASSES)
    cur = await db.execute(
        f"SELECT type_id FROM message_types WHERE lion_class IN ({class_placeholders})",  # noqa: S608
        _ACTION_LION_CLASSES,
    )
    type_ids = [row["type_id"] for row in await cur.fetchall()]
    if not type_ids:
        return empty, False
    type_placeholders = ",".join("?" for _ in type_ids)

    # A heap of the newest `limit` seen so far, so what is held is the size of the answer,
    # not of the whole progression.
    newest: list[tuple[float, str]] = []
    candidates = 0
    for msg_ids in ids_by_branch.values():
        for chunk_start in range(0, len(msg_ids), 500):
            chunk = msg_ids[chunk_start : chunk_start + 500]
            placeholders = ",".join("?" for _ in chunk)
            # `+m.lion_class` disqualifies the lion_class index so the planner probes the id primary
            # key for the IN list instead of rescanning every action-class row per chunk.
            cur = await db.execute(
                f"""
                SELECT m.id, m.created_at
                FROM messages m
                WHERE m.id IN ({placeholders}) AND +m.lion_class IN ({type_placeholders})
                """,  # noqa: S608
                [*chunk, *type_ids],
            )
            async for row in cur:
                candidates += 1
                key = (row["created_at"] or 0.0, row["id"])
                if len(newest) < limit:
                    heapq.heappush(newest, key)
                elif key > newest[0]:
                    heapq.heapreplace(newest, key)

    # Oldest to newest, so the hydration budget -- which pays from the end of the list it is
    # handed -- pays for the newest of the selection first.
    ordered_ids = [message_id for _, message_id in sorted(newest)]
    messages = await _fetch_messages_by_ids(db, ordered_ids, budget=budget)
    hydrated = {message["id"]: message for message in messages}
    # Message ids are unique to one branch, so a selected row belongs to exactly one
    # progression and this splits the selection without duplicating it.
    by_branch = {
        branch_id: [hydrated[mid] for mid in msg_ids if mid in hydrated]
        for branch_id, msg_ids in ids_by_branch.items()
    }
    # Three ways this describes less than what is there: the cap dropped older rows, the budget
    # stopped hydration short, or a payload was withheld for its size.
    bounded = (
        candidates > limit
        or len(messages) < len(ordered_ids)
        or any(message["content_withheld"] for message in messages)
    )
    return by_branch, bounded


_FILE_TOOL_NAMES = frozenset(
    {
        "read",
        "read_file",
        "write",
        "write_file",
        "edit",
        "edit_file",
        "multiedit",
        "notebookedit",
    }
)


def _action_file_path(function: Any, arguments: Any) -> str | None:
    """The file an action request touched, or None; shared so per-branch stats and the run-wide union agree on what counts."""
    arguments = arguments if isinstance(arguments, dict) else {}
    tool_name = str(function or "").lower().replace("-", "_").rsplit("__", 1)[-1].rsplit(".", 1)[-1]
    if tool_name and tool_name not in _FILE_TOOL_NAMES:
        return None
    file_path = arguments.get("file_path") or arguments.get("path")
    return file_path if isinstance(file_path, str) and file_path else None


async def _fetch_action_file_paths(
    db: aiosqlite.Connection, ids_by_branch: dict[str, list[str]]
) -> tuple[list[str], bool]:
    """Every file this session's action requests touched, as a whole-run union rather than the hydrated slice, decoding nothing."""
    class_placeholders = ",".join("?" for _ in _ACTION_LION_CLASSES)
    cur = await db.execute(
        f"SELECT type_id, lion_class FROM message_types WHERE lion_class IN ({class_placeholders})",  # noqa: S608
        _ACTION_LION_CLASSES,
    )
    type_rows = await cur.fetchall()
    type_ids = [row["type_id"] for row in type_rows]
    if not type_ids:
        # No action rows to union, and nothing was cut reaching that answer.
        return [], False
    type_placeholders = ",".join("?" for _ in type_ids)
    # Only a request carries the fields a path is read from; an oversized response withheld
    # nothing the union wanted, so it must not count as a cut.
    request_type_ids = {
        row["type_id"]
        for row in type_rows
        if _short_lion_class(row["lion_class"]) == "ActionRequest"
    }

    paths: set[str] = set()
    path_bytes = 0
    rows_scanned = 0
    omitted_oversized = False

    def at_ceiling() -> bool:
        return (
            len(paths) >= MAX_ACTION_FILE_PATHS
            or path_bytes >= MAX_ACTION_FILE_PATH_BYTES
            or rows_scanned >= MAX_ACTION_FILE_ROWS_SCANNED
        )

    def union_was_cut() -> bool:
        # An omitted oversized row is a cut with no counter behind it, so it's checked separately.
        return at_ceiling() or omitted_oversized

    for msg_ids in ids_by_branch.values():
        if at_ceiling():
            break
        for chunk_start in range(0, len(msg_ids), 500):
            if at_ceiling():
                break
            chunk = msg_ids[chunk_start : chunk_start + 500]
            # Charged before the query, against the ids handed to it rather than the rows it
            # gives back, so a progression cannot pass through free by having its rows filtered.
            rows_scanned += len(chunk)
            placeholders = ",".join("?" for _ in chunk)
            cur = await db.execute(
                f"""
                -- json_valid beside the length check, for the reason given at
                -- _ACTION_ID: json_extract raises on malformed content and
                -- takes the whole read down with it, and a row that did not
                -- come from this application is a state the store is allowed
                -- to be in. Short-circuits, so the extraction still never runs
                -- on oversized payloads.
                SELECT CASE WHEN length(m.content) <= ? AND json_valid(m.content)
                            THEN json_extract(m.content, '$.function') END AS fn,
                       CASE WHEN length(m.content) <= ? AND json_valid(m.content)
                            THEN json_extract(m.content, '$.arguments.file_path') END AS file_path,
                       CASE WHEN length(m.content) <= ? AND json_valid(m.content)
                            THEN json_extract(m.content, '$.arguments.path') END AS path,
                       length(m.content) > ? AS oversized,
                       m.lion_class AS type_ref
                FROM messages m
                WHERE m.id IN ({placeholders}) AND +m.lion_class IN ({type_placeholders})
                """,  # noqa: S608
                [
                    MAX_ACTION_CONTENT_CHARS,
                    MAX_ACTION_CONTENT_CHARS,
                    MAX_ACTION_CONTENT_CHARS,
                    MAX_ACTION_CONTENT_CHARS,
                    *chunk,
                    *type_ids,
                ],
            )
            async for row in cur:
                # Selected rather than filtered, so the row still arrives and can be reported;
                # the CASE guards keep extraction off oversized content, only short fields cross.
                if row["oversized"]:
                    if row["type_ref"] in request_type_ids:
                        omitted_oversized = True
                    continue
                found = _action_file_path(
                    row["fn"], {"file_path": row["file_path"], "path": row["path"]}
                )
                if found and found not in paths:
                    paths.add(found)
                    path_bytes += len(found.encode())
                if at_ceiling():
                    break
    # Equality, not the count alone: a run sitting exactly on a ceiling reports bounded, which
    # is the safe direction for a set used to decide whether a name is a file.
    return sorted(paths), union_was_cut()


def _action_details(content, response, *, sender, timestamp):
    """Classify a request and its same-branch response for either statistics mode."""
    from .runs import _detect_status

    content = content if isinstance(content, dict) else {}
    response = response if isinstance(response, dict) else {}
    function = content.get("function") or ""
    path = _action_file_path(function, content.get("arguments"))
    output = str(response.get("output", ""))
    status, _ = _detect_status(output, function)
    error = (
        {"function": function, "sender": sender, "timestamp": timestamp, "output": output}
        if status == "error"
        else None
    )
    return path, error


def _branch_message_stats(
    message_count: int,
    roles: dict[str, int],
    action_messages: list[dict[str, Any]],
) -> dict[str, Any]:
    """Full-branch stats over the full progression, never a display window."""
    response_by_id: dict[str, dict[str, Any]] = {
        m["id"]: m
        for m in action_messages
        if _short_lion_class(m.get("lion_class", "")) == "ActionResponse"
    }

    tool_call_count = 0
    error_count = 0
    errors: list[dict[str, Any]] = []
    files: set[str] = set()
    for m in action_messages:
        if _short_lion_class(m.get("lion_class", "")) != "ActionRequest":
            continue

        content = m.get("content") if isinstance(m.get("content"), dict) else {}
        tool_call_count += 1
        response_id = content.get("action_response_id")
        response = response_by_id.get(response_id) if isinstance(response_id, str) else None
        path, error = _action_details(
            content,
            response.get("content") if response else None,
            sender=m.get("sender", ""),
            timestamp=m.get("timestamp"),
        )
        if path:
            files.add(path)
        if error:
            error_count += 1
            errors.append(error)

    return {
        "message_count": message_count,
        "roles": roles,
        "tool_call_count": tool_call_count,
        "error_count": error_count,
        "errors": errors,
        "files": sorted(files),
    }


async def _pause_is_held(db: Any, session_id: str) -> bool:
    """Whether this run's pause gate is held, or queued to be.

    Read from the control transport rather than remembered by whoever clicked.
    A client-local flag does not survive a reload, and what it leaves behind is
    the one combination an operator cannot recover from: a still-paused run
    offering Pause and refusing Resume as "not paused".

    The answer is the verb of the newest pause or resume row that still counts
    for anything -- one already applied, or one queued and waiting for the
    poller. A rejected row never held a gate, and a resume releases the pause
    before it, so ordering by when each was written and taking the first is the
    whole rule.
    """
    cur = await db.execute(
        """SELECT verb FROM session_controls
           WHERE session_id = ?
             AND verb IN ('pause', 'resume')
             AND (result IS NULL OR result = 'applied')
           ORDER BY created_at DESC, id DESC
           LIMIT 1""",
        (session_id,),
    )
    row = await cur.fetchone()
    return row is not None and row["verb"] == "pause"


@dataclass
class _BranchReads:
    """What one statistics mode read for every branch; get_session builds the response from it."""

    windows: dict[str, tuple[list[dict[str, Any]], bool]] = field(default_factory=dict)
    message_totals: dict[str, int] = field(default_factory=dict)
    branch_fields: dict[str, dict[str, Any]] = field(default_factory=dict)
    next_anchors: dict[str, _MessageAnchor] = field(default_factory=dict)
    # The top-level fields this mode adds: the inline statistics, or the deferred link.
    session_fields: dict[str, Any] = field(default_factory=dict)
    # Called only for a live snapshot: capturing inline frontiers walks every member and
    # refuses ones a stream cannot resume from, which a plain read must not do.
    snapshot_frontiers: Callable[[], dict[str, Any]] | None = None


async def _hydrate_window(
    db: aiosqlite.Connection,
    window_ids: list[str],
    *,
    has_older: bool,
    next_anchor: _MessageAnchor | None,
    resume_from: _MessageAnchor | None,
    budget: _HydrationBudget,
) -> tuple[list[dict[str, Any]], bool, _MessageAnchor | None]:
    """One branch window's rows, and where its next page resumes."""
    window_messages = await _fetch_messages_by_ids(db, window_ids, budget=budget)
    by_id = {m["id"]: m for m in window_messages}
    present = [by_id[mid] for mid in window_ids if mid in by_id]
    has_older, next_anchor = _resume_anchor(
        window_ids,
        [m["id"] for m in present],
        has_older=has_older,
        next_anchor=next_anchor,
        current_anchor=resume_from,
        # Request-wide rather than window-specific: erring toward asking again cannot
        # lose a row, but erring toward advancing can.
        budget_refused=budget.exhausted,
    )
    return present, has_older, next_anchor


async def _deferred_branch_reads(
    db: aiosqlite.Connection,
    session_id: str,
    branch_rows: list[Any],
    *,
    message_limit: int,
    message_offset: int,
    cursor_anchors: dict[str, _MessageAnchor] | None,
    validate_frontier: bool,
    budget: _HydrationBudget,
) -> _BranchReads:
    """Positional windows and read frontiers; lifetime statistics are left to the stats route."""
    reads = _BranchReads(
        session_fields={
            "stats": {
                "state": "deferred",
                "href": f"/api/sessions/{quote(session_id, safe='')}/stats",
            }
        }
    )
    frontiers = {}
    for br in branch_rows:
        branch_id = br["id"]
        # Window from the tail: offset/cursor 0 = the newest page,
        # each page further back prepends older history.
        frontier, start, window_ids = await _progression_window(
            db,
            br["progression_id"],
            limit=message_limit,
            offset=message_offset if cursor_anchors is None else 0,
            anchor=cursor_anchors.get(branch_id) if cursor_anchors is not None else _NEWEST_ANCHOR,
            validate_frontier=validate_frontier,
        )
        frontiers[branch_id] = frontier
        has_older = start > 0 and bool(window_ids)
        present, has_older, next_anchor = await _hydrate_window(
            db,
            window_ids,
            has_older=has_older,
            next_anchor=window_ids[0] if has_older else None,
            resume_from=cursor_anchors.get(branch_id) if cursor_anchors else None,
            budget=budget,
        )
        if next_anchor:
            if next_anchor in window_ids:
                next_anchor = (start + window_ids.index(next_anchor), next_anchor)
            reads.next_anchors[branch_id] = next_anchor
        reads.windows[branch_id] = (present, has_older)
        reads.message_totals[branch_id] = frontier.length
        reads.branch_fields[branch_id] = {"frontier": asdict(frontier)}
    reads.snapshot_frontiers = lambda: frontiers
    return reads


async def _inline_branch_reads(
    db: aiosqlite.Connection,
    branch_rows: list[Any],
    *,
    message_limit: int,
    message_offset: int,
    cursor_anchors: dict[str, _MessageAnchor] | None,
    last_message_at: float | None,
    budget: _HydrationBudget,
) -> _BranchReads:
    """Windows over each decoded progression, and every lifetime statistic beside them."""
    progression_ids: dict[str, list[str]] = {}
    stats_collection_json: str | None = None
    for br in branch_rows:
        ids: list[str] = []
        prog_id = br["progression_id"]
        if prog_id:
            prog_cur = await db.execute(
                "SELECT collection FROM progressions WHERE id = ?",
                (prog_id,),
            )
            prog_row = await prog_cur.fetchone()
            if prog_row and prog_row["collection"]:
                try:
                    ids = json.loads(prog_row["collection"])
                except (json.JSONDecodeError, TypeError):
                    ids = []
        progression_ids[br["id"]] = ids
        # The single row is already retained here. Reuse its captured JSON only when
        # decoding cannot change member values, and whitespace cannot inflate the bind.
        if len(branch_rows) == 1 and prog_id and prog_row:
            stats_collection_json = _reusable_collection_json(prog_row["collection"], ids)

    reads = _BranchReads()
    for br in branch_rows:
        branch_id = br["id"]
        # Window from the tail: offset/cursor 0 = the newest page,
        # each page further back prepends older history.
        window_ids, has_older, next_anchor = _window_message_ids(
            progression_ids[branch_id],
            branch_id=branch_id,
            limit=message_limit,
            cursor_anchors=cursor_anchors,
            legacy_offset=message_offset if cursor_anchors is None else 0,
        )
        present, has_older, next_anchor = await _hydrate_window(
            db,
            window_ids,
            has_older=has_older,
            next_anchor=next_anchor,
            resume_from=cursor_anchors.get(branch_id) if cursor_anchors else None,
            budget=budget,
        )
        if next_anchor:
            reads.next_anchors[branch_id] = next_anchor
        reads.windows[branch_id] = (present, has_older)

    # Row count gets its own ceiling too, spent over the session rather than per branch, so
    # which rows survive depends only on when they happened.
    action_by_branch, action_messages_bounded = await _fetch_action_messages(
        db,
        progression_ids,
        limit=MAX_HYDRATED_ACTION_MESSAGES,
        budget=budget,
    )
    full_stats = _init_message_stats()
    for br in branch_rows:
        branch_id = br["id"]
        full_msg_ids = progression_ids[branch_id]
        reads.message_totals[branch_id] = len(full_msg_ids)
        role_counts = await _fetch_role_counts(
            db, full_msg_ids, collection_json=stats_collection_json
        )
        first_message_at, branch_last_message_at = await _fetch_message_bounds(
            db, full_msg_ids, collection_json=stats_collection_json
        )
        # message_count is the DB role-aggregate, not message_total: a
        # progression can reference ids whose row was pruned, so the two can diverge.
        message_count = sum(role_counts.values())
        branch_stats = _branch_message_stats(
            message_count, role_counts, action_by_branch[branch_id]
        )

        full_stats["message_count"] += branch_stats["message_count"]
        for role, count in branch_stats["roles"].items():
            full_stats["roles"][role] = full_stats["roles"].get(role, 0) + count
        full_stats["branches"][branch_id] = {
            "message_count": branch_stats["message_count"],
            "roles": branch_stats["roles"],
        }
        full_stats["tool_call_count"] += branch_stats["tool_call_count"]
        full_stats["error_count"] += branch_stats["error_count"]
        full_stats["errors"].extend(branch_stats["errors"])
        reads.branch_fields[branch_id] = {
            "message_stats": full_stats["branches"][branch_id],
            "first_message_at": first_message_at,
            "last_message_at": branch_last_message_at,
        }

    full_stats["bounded"] = action_messages_bounded
    # Read over every action row, not the hydrated slice: a file union can't be an honest
    # floor the way the counts beside it are, since it decides whether a name is a file at all.
    full_stats["files"], files_bounded = await _fetch_action_file_paths(db, progression_ids)
    # Its own flag rather than folding into `bounded`, so a caller resolving a file
    # reference knows this union specifically was cut.
    full_stats["files_bounded"] = files_bounded
    reads.session_fields = {"last_message_at": last_message_at, "message_stats": full_stats}
    reads.snapshot_frontiers = _partial(capture_frontiers, branch_rows, progression_ids)
    return reads


async def get_session(
    session_id: str,
    *,
    message_limit: int = DEFAULT_MESSAGE_LIMIT,
    message_offset: int = 0,
    message_cursor: str | None = None,
    live_snapshot: bool = False,
    stats: Literal["inline", "deferred"] = "inline",
    tail_registry: SessionTailRegistry | None = None,
) -> dict[str, Any] | None:
    if stats not in ("inline", "deferred"):
        raise ValueError(f"stats must be 'inline' or 'deferred', not {stats!r}")
    require_file_store()
    if not store_exists():
        return None

    message_limit = max(1, min(message_limit, MAX_MESSAGE_LIMIT))
    message_offset = max(0, message_offset)
    cursor_anchors = (
        _decode_message_cursor(message_cursor, session_id=session_id, limit=message_limit)
        if message_cursor
        else None
    )

    stream_snapshot = None
    if live_snapshot and tail_registry is None:
        raise ValueError("live_snapshot requires an application tail registry")
    if live_snapshot and tail_registry.path != store_path():
        raise StreamResyncError("frontier_unavailable")
    async with _open_db(store_path()) as db:
        if live_snapshot or stats == "deferred":
            async with db.execute("BEGIN"):
                pass
        approximate_end = await _approximate_end_selection(db)
        user_label = await _user_label_selection(db)
        cur = await db.execute(
            # Include lifecycle and provenance columns (model/provider/effort/agent_hash).
            # Interpolated selections come from fixed column names and never
            # from a caller; old read-only stores need no migration.
            f"""SELECT id, name, {user_label}, created_at, updated_at,
                      playbook_name, agent_name, invocation_kind,
                      show_topic, show_play_name, artifacts_path,
                      artifact_contract_json, artifact_verification_json,
                      source_kind, status, started_at, ended_at,
                      {approximate_end}, last_message_at,
                      model, provider, effort, agent_hash, invocation_id, run_id,
                      node_metadata, project, project_source,
                      status_reason_code, status_reason_summary, status_evidence_refs,
                      total_cost_usd, input_tokens, output_tokens, duration_ms
               FROM sessions WHERE id = ?""",  # noqa: S608
            (session_id,),
        )
        session_row = await cur.fetchone()
        if not session_row:
            return None

        play_cur = await db.execute(
            """SELECT sh.topic AS show_topic, p.name AS play_name
               FROM plays p
               JOIN shows sh ON sh.id = p.show_id
               WHERE p.session_id = ?
               LIMIT 1""",
            (session_id,),
        )
        play_row = await play_cur.fetchone()
        source_show = (
            {"topic": play_row["show_topic"], "play_name": play_row["play_name"]}
            if play_row
            else None
        )
        pause_is_held = await _pause_is_held(db, session_id)

        try:
            branch_cur = await db.execute(
                "SELECT id, name, created_at, progression_id, model, provider, agent_name, status, started_at, ended_at FROM branches WHERE session_id = ? ORDER BY created_at",
                (session_id,),
            )
        except Exception:
            branch_cur = await db.execute(
                "SELECT id, name, created_at, progression_id, model, provider, agent_name FROM branches WHERE session_id = ? ORDER BY created_at",
                (session_id,),
            )
        branch_rows = await branch_cur.fetchall()

        # One budget for the whole read, so it isn't multiplied by branch count;
        # display windows spend first and the action aggregate takes what's left.
        content_budget = _HydrationBudget()
        if stats == "deferred":
            reads = await _deferred_branch_reads(
                db,
                session_id,
                branch_rows,
                message_limit=message_limit,
                message_offset=message_offset,
                cursor_anchors=cursor_anchors,
                validate_frontier=live_snapshot,
                budget=content_budget,
            )
        else:
            reads = await _inline_branch_reads(
                db,
                branch_rows,
                message_limit=message_limit,
                message_offset=message_offset,
                cursor_anchors=cursor_anchors,
                last_message_at=session_row["last_message_at"],
                budget=content_budget,
            )

        branches = []
        for br in branch_rows:
            branch_id = br["id"]
            messages, has_older = reads.windows[branch_id]
            message_total = reads.message_totals[branch_id]
            br_keys = br.keys()
            branches.append(
                {
                    "id": branch_id,
                    "name": br["name"],
                    "created_at": br["created_at"],
                    "messages": messages,
                    "message_total": message_total,
                    "message_offset": message_offset,
                    "message_limit": message_limit,
                    "message_window_count": len(messages),
                    "messages_truncated": message_total > len(messages),
                    "message_has_older": has_older,
                    **reads.branch_fields[branch_id],
                    "model": display_model(br["model"]),
                    "provider": br["provider"],
                    "agent_name": br["agent_name"],
                    "status": br["status"] if "status" in br_keys else None,
                    "started_at": (
                        br["started_at"]
                        if "started_at" in br_keys and br["started_at"] is not None
                        else br["created_at"]
                    ),
                    "ended_at": br["ended_at"] if "ended_at" in br_keys else None,
                }
            )

        message_next_cursor = (
            _encode_message_cursor(session_id, message_limit, reads.next_anchors)
            if reads.next_anchors
            else None
        )

        if live_snapshot:
            async with db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_signals'"
            ) as cursor:
                has_signals = await cursor.fetchone() is not None
            signal_seq = 0
            if has_signals:
                async with db.execute(
                    "SELECT COALESCE(MAX(seq),0) FROM session_signals WHERE session_id=?",
                    (session_id,),
                ) as cursor:
                    signal_seq = (await cursor.fetchone())[0]
            stream_snapshot = tail_registry.snapshot(
                session_id, reads.snapshot_frontiers(), signal_seq
            )
            await db.rollback()

    started_at = session_row["started_at"]
    ended_at = session_row["ended_at"]
    ended_at_is_approximate = bool(session_row["ended_at_is_approximate"])
    duration_ms = None if ended_at_is_approximate else session_row["duration_ms"]
    # Only reconstruct from a measured end. Deriving one from an approximate
    # ended_at hands back a number that reads as measured, which is the whole
    # thing the flag exists to prevent.
    if (
        duration_ms is None
        and not ended_at_is_approximate
        and started_at is not None
        and ended_at is not None
    ):
        duration_ms = (ended_at - started_at) * 1000
    status = session_row["status"] or "completed"
    artifact_contract = _parse_json_col(session_row["artifact_contract_json"])
    stored_verification = _parse_json_col(session_row["artifact_verification_json"])

    artifact_verification = resolve_artifact_verification(
        stored_verification,
        status=status,
        contract=artifact_contract,
        artifacts_path=session_row["artifacts_path"],
    )

    metadata = _parse_metadata(session_row["node_metadata"]) or {}
    workflow = {}
    if metadata.get("workflow_def_id"):
        keys = ("workflow_revision_id", "workflow_revision", "workflow_content_hash")
        pinned = all(metadata.get(key) for key in keys)
        workflow = {
            "workflow_provenance": "pinned" if pinned else "unpinned",
            "workflow_revision_id": metadata["workflow_revision_id"] if pinned else None,
            "workflow_def_id": metadata["workflow_def_id"],
            "workflow_def_name": metadata.get("workflow_def_name"),
        }
        if pinned:
            workflow.update({key: metadata[key] for key in keys})
        profiles = metadata.get("workflow_profiles")
        if isinstance(profiles, dict) and profiles:
            workflow["workflow_profiles"] = profiles

    return {
        **workflow,
        **({"stream_snapshot": stream_snapshot} if live_snapshot else {}),
        "id": session_row["id"],
        # Nullable CLI-run provenance; consumers must use ``id`` for this
        # Session projection's routes, controls, streams, and row identity.
        "run_id": session_row["run_id"],
        # Same resolution as list_sessions(), including the explicit label.
        "name": resolve_display_name(dict(session_row)),
        "user_label": session_row["user_label"],
        "created_at": session_row["created_at"],
        "updated_at": session_row["updated_at"],
        "playbook_name": session_row["playbook_name"],
        "agent_name": session_row["agent_name"],
        "invocation_kind": session_row["invocation_kind"],
        "show_topic": session_row["show_topic"],
        "show_play_name": session_row["show_play_name"],
        "artifacts_path": session_row["artifacts_path"],
        "artifact_contract_json": artifact_contract,
        "artifact_verification_json": artifact_verification,
        "source_kind": session_row["source_kind"] or "live",
        "status": status,
        "started_at": started_at,
        "ended_at": ended_at,
        "ended_at_is_approximate": ended_at_is_approximate,
        "duration_ms": duration_ms,
        # Inline: the full-session aggregate, never derived from the windowed page.
        # Deferred: the link to the statistics route instead.
        **reads.session_fields,
        "source_show": source_show,
        "branches": branches,
        "message_limit": message_limit,
        "message_cursor": message_cursor,
        "message_next_cursor": message_next_cursor,
        # Provenance disclosure — same fields exposed on list_sessions().
        "model": display_model(session_row["model"]),
        "provider": session_row["provider"],
        "effort": session_row["effort"],
        "agent_hash": session_row["agent_hash"],
        "invocation_id": session_row["invocation_id"],
        # Whether a queued run control would ever reach a runner. Computed by
        # the admission path's own predicate rather than restated here, so a
        # client cannot offer a control this session's admission would refuse.
        "has_control_consumer": session_has_control_consumer(dict(session_row)),
        # Whether a pause is currently held on this run. Server-derived so it
        # survives a reload; see _pause_is_held.
        "pause_is_held": pause_is_held,
        # ADR-0063: project detection.
        "project": session_row["project"],
        "project_source": session_row["project_source"],
        # ADR-0057: status reason surfaced on detail (drives the failure banner).
        "status_reason_code": session_row["status_reason_code"],
        "status_reason_summary": session_row["status_reason_summary"],
        "status_evidence_refs": _parse_json_col(session_row["status_evidence_refs"]),
        # Cost-visibility contract: NULL means unreported, never coerced to 0.0.
        "total_cost_usd": display_cost(session_row["total_cost_usd"], session_row["provider"]),
        "input_tokens": session_row["input_tokens"],
        "output_tokens": session_row["output_tokens"],
        "graph": _graph_from_metadata(session_row["node_metadata"]),
        "segments": metadata.get("segments"),
        # Raw node_metadata (carries pid/pid_create_time) so callers like
        # get_run()'s liveness check can find the recorded pid.
        "node_metadata": session_row["node_metadata"],
    }


async def get_session_stats(session_id: str) -> dict[str, Any] | None:
    """Exact lifetime scalars and bounded samples, all from one independent read transaction."""
    require_file_store()
    if not store_exists():
        return None
    async with _open_db(store_path()) as db:
        await db.execute("BEGIN")
        async with db.execute("SELECT 1 FROM sessions WHERE id = ?", (session_id,)) as cur:
            if await cur.fetchone() is None:
                return None
        result = _init_message_stats()
        result.update(
            message_total=0, first_message_at=None, last_message_at=None, files_bounded=False
        )
        async with db.execute(
            "SELECT id, progression_id FROM branches WHERE session_id = ? ORDER BY created_at",
            (session_id,),
        ) as cur:
            branches = await cur.fetchall()
        # Budgets apply across all branches. A per-branch allowance could multiply by the
        # number of branches and reintroduce an unbounded response.
        error_bytes = MAX_HYDRATED_CONTENT_CHARS
        file_bytes = 0
        files = set()
        members_seen = 0
        for br in branches:
            frontier, _, _ = await _progression_window(
                db,
                br["progression_id"],
                limit=0,
                offset=0,
                anchor=None,
                validate_frontier=False,
            )
            branch = {
                "message_total": frontier.length,
                "frontier": asdict(frontier),
                "message_count": 0,
                "roles": {},
                "first_message_at": None,
                "last_message_at": None,
                "tool_call_count": 0,
                "error_count": 0,
                "errors": [],
                "files": [],
                "bounded": False,
                "files_bounded": False,
            }
            result["branches"][br["id"]] = branch
            previous_members = members_seen
            members_seen += frontier.length
            result["message_total"] += frontier.length
            if not frontier.length:
                continue
            async with db.execute(
                """SELECT m.role, COUNT(*) AS n, MIN(m.created_at) AS first, MAX(m.created_at) AS last
                   FROM progressions p, json_each(p.collection) j
                   JOIN messages m ON m.id = j.value WHERE p.id = ? GROUP BY m.role""",
                (br["progression_id"],),
            ) as cur:
                async for row in cur:
                    for obj in (branch, result):
                        if row["role"]:
                            obj["roles"][row["role"]] = obj["roles"].get(row["role"], 0) + row["n"]
                            obj["message_count"] += row["n"]
                        for dest, source, select in (
                            ("first_message_at", "first", min),
                            ("last_message_at", "last", max),
                        ):
                            value = row[source]
                            if value is not None:
                                obj[dest] = value if obj[dest] is None else select(obj[dest], value)
            branch_files = set()
            # A linked response must itself belong to this progression. The membership lookup
            # is a set for the response join; the driving request scan preserves occurrences.
            async with db.execute(
                _ACTION_SCAN_SQL,
                {
                    "progression": br["progression_id"],
                    "request_class": _ACTION_LION_CLASSES[0],
                    "request_short": _ACTION_LION_CLASSES[2],
                    "response_class": _ACTION_LION_CLASSES[1],
                    "response_short": _ACTION_LION_CLASSES[3],
                    "unescaped_control": _UNESCAPED_CONTROL_GLOB,
                },
            ) as cur:
                # Release each row before fetching another, including oversized messages
                # whose status still contributes to the exact total.
                while (row := await cur.fetchone()) is not None:
                    content, response = _projected_action_inputs(row)
                    # SQL's length() stops at a NUL byte, which only a raw text can hold.
                    request_chars = (
                        len(row["request_raw"])
                        if row["request_raw"] is not None
                        else row["request_chars"] or 0
                    )
                    path, error = _action_details(
                        content, response, sender=row["sender"], timestamp=row["created_at"]
                    )
                    result["tool_call_count"] += 1
                    branch["tool_call_count"] += 1
                    if path and path not in branch_files:
                        size = len(path.encode("utf-8"))
                        if (
                            previous_members + row["position"] < MAX_ACTION_FILE_ROWS_SCANNED
                            and request_chars <= MAX_ACTION_CONTENT_CHARS
                            and (len(files) < MAX_ACTION_FILE_PATHS or path in files)
                            and file_bytes + size <= MAX_ACTION_FILE_PATH_BYTES
                        ):
                            branch_files.add(path)
                            files.add(path)
                            file_bytes += size
                        else:
                            branch["files_bounded"] = True
                            if path not in files:
                                result["files_bounded"] = True
                    if error is not None:
                        branch["error_count"] += 1
                        result["error_count"] += 1
                        size = len(json.dumps(error, ensure_ascii=False).encode("utf-8"))
                        if len(result["errors"]) < MAX_HYDRATED_ACTION_MESSAGES and size <= min(
                            error_bytes, MAX_ACTION_CONTENT_CHARS
                        ):
                            error_bytes -= size
                            result["errors"].append(error)
                            branch["errors"].append(error)
                        else:
                            branch["bounded"] = result["bounded"] = True
            branch["files"] = sorted(branch_files)
        result["files"] = sorted(files)
        return result


@studio_route(
    "/sessions/{session_id}/stats", method="GET", area="sessions", name="get_session_stats"
)
async def get_session_stats_route(session_id: str) -> dict[str, Any]:
    result = await get_session_stats(session_id)
    if result is None:
        raise NotFoundError(f"Session '{session_id}' not found")
    return result


async def get_session_by_cc_id(cc_uid: str) -> dict[str, Any] | None:
    """Return a mirrored Claude Code session, including legacy unbackfilled rows."""
    require_file_store()
    if not store_exists():
        return None

    async with _open_db(store_path()) as db:
        cur = await db.execute(
            "SELECT id FROM sessions WHERE cc_session_id = ? LIMIT 1",
            (cc_uid,),
        )
        row = await cur.fetchone()

    return await get_session(row["id"] if row else session_db_id(cc_uid))


async def get_session_messages_after(
    session_id: str,
    after_ts: float,
    after_id: str | None = None,
    after_branch: str | None = None,
) -> list[dict[str, Any]]:
    """Poll-friendly bounded tail read for the SSE endpoints; joins via json_each and cursors on the full sort key so it can resume mid-group."""
    if not store_exists():
        return []

    # A bare timestamp keeps the old exclusive read; a full cursor resumes at the row after the
    # one it names, letting a group sharing one timestamp be cut in the middle.
    if after_id is None or after_branch is None:
        cursor_sql = "m.created_at > ?"
        cursor_params: tuple[Any, ...] = (after_ts,)
    else:
        cursor_sql = (
            "(m.created_at > ?"
            " OR (m.created_at = ? AND m.id > ?)"
            " OR (m.created_at = ? AND m.id = ? AND b.id > ?))"
        )
        cursor_params = (after_ts, after_ts, after_id, after_ts, after_id, after_branch)

    async with _open_db(store_path()) as db:
        cur = await db.execute(
            f"""
            SELECT m.id, m.created_at, m.sender, m.role,
                   {_BOUNDED_CONTENT_COLUMNS},
                   mt.lion_class AS lion_class_str, b.id AS branch_id
            FROM branches b
            JOIN progressions p ON p.id = b.progression_id
            JOIN json_each(p.collection) je ON 1=1
            JOIN messages m ON m.id = je.value
            LEFT JOIN message_types mt ON m.lion_class = mt.type_id
            WHERE b.session_id = ? AND {cursor_sql}
            ORDER BY m.created_at, m.id, b.id
            LIMIT ?
            """,  # noqa: S608
            (
                MAX_ACTION_CONTENT_CHARS,
                MAX_ACTION_CONTENT_CHARS,
                MAX_ACTION_CONTENT_CHARS,
                session_id,
                *cursor_params,
                # The loop below stops at the row budget, so this is exactly what it could ever
                # take. Without it ORDER BY sorts the whole remaining stream on every page.
                MAX_HYDRATED_ROWS + 1,
            ),
        )

        budget = _HydrationBudget()
        result: list[dict[str, Any]] = []
        content_bytes: dict[str, int] = {}
        # Iterated rather than fetchall'd: a budget can only bound what has not
        # been read yet.
        async for row in cur:
            # Charged on every row including the first, so a row taken is always a row paid for.
            admitted = budget.admits(int(row["content_length"] or 0))
            if not admitted:
                # The sort key is the whole cursor, so cutting here skips nothing, even inside
                # a run of rows sharing a timestamp.
                if result:
                    break
                # Nothing taken yet -- stopping now would leave the cursor unmoved and the next
                # poll would read the same row forever, so this one row is let through anyway.
            msg = _format_message(row)
            msg["branch_id"] = row["branch_id"]
            content_bytes[msg["id"]] = int(row["content_bytes"] or 0)
            result.append(msg)
            if not admitted:
                break

        # One message id can arrive under several branches, so every row carrying it is
        # updated rather than the first one found.
        links = await _fetch_action_link_ids(db, _withheld_sizes(result, content_bytes), budget)
        for msg in result:
            found = links.get(msg["id"])
            if found:
                msg.update(found)
    return result


async def session_exists(session_id: str) -> bool:
    require_file_store()
    if not store_exists():
        return False

    async with _open_db(store_path()) as db:
        cur = await db.execute(
            "SELECT 1 FROM sessions WHERE id = ? LIMIT 1",
            (session_id,),
        )
        row = await cur.fetchone()
        return row is not None


async def get_session_stream_state(session_id: str) -> dict[str, Any] | None:
    """Scalar read for the SSE done-condition check — avoids the full get_session() round-trip."""
    if not store_exists():
        return None

    async with _open_db(store_path()) as db:
        cur = await db.execute(
            "SELECT updated_at, status FROM sessions WHERE id = ?",
            (session_id,),
        )
        row = await cur.fetchone()
    if not row:
        return None
    return {
        "updated_at": row["updated_at"] or 0.0,
        "status": row["status"] or "completed",  # NULL → "completed" for legacy rows
    }


def is_session_stream_done(state: dict[str, Any] | None, *, now: float) -> bool:
    """True only when the session is terminal AND has been stable >= 60s
    (terminal alone may be a transient write; stale time alone risks closing active sessions)."""
    if state is None:
        return False
    return (
        state.get("status") in SESSION_TERMINAL_STATUSES
        and now - float(state.get("updated_at") or 0.0) > SESSION_DONE_STABLE_SECS
    )


# ---------------------------------------------------------------------------
# Route handlers — sessions area
# ---------------------------------------------------------------------------


_get = _partial(studio_route, method="GET", area="sessions")


@_get("/sessions/", name="list_sessions")
async def list_sessions_route(
    limit: int = Query(
        default=MAX_SESSION_PAGE,
        ge=1,
        le=MAX_SESSION_PAGE,
        description=f"Rows to return, newest first (max {MAX_SESSION_PAGE})",
    ),
    offset: int = Query(default=0, ge=0, description="Rows to skip, newest first"),
    sort: str = Query(
        default="recent",
        description="Sort order: 'recent' (default) or 'cost' (highest reported spend first)",
    ),
) -> dict[str, Any]:
    """One page of sessions. The response always reports `total` and
    `truncated` so a bounded answer can never be mistaken for a complete one."""
    if sort not in _SESSION_SORTS:
        raise HTTPException(status_code=422, detail="sort must be one of: recent, cost")
    sessions = await list_sessions(limit=limit, offset=offset, sort=sort)
    total = await count_sessions()
    return {
        "sessions": sessions,
        "total": total,
        "limit": limit,
        "offset": offset,
        "truncated": offset + len(sessions) < total,
    }


@_get("/sessions/{session_id}", name="get_session")
async def get_session_route(
    session_id: str,
    message_limit: int = DEFAULT_MESSAGE_LIMIT,
    message_offset: int = 0,
    message_cursor: str | None = None,
    live_snapshot: bool = False,
    stats: Literal["inline", "deferred"] = "inline",
    request: Request = None,
) -> dict[str, Any]:
    try:
        session = await get_session(
            session_id,
            message_limit=message_limit,
            message_offset=message_offset,
            message_cursor=message_cursor,
            **({"stats": stats} if stats == "deferred" else {}),
            **(
                {"live_snapshot": True, "tail_registry": _session_tail_registry(request)}
                if live_snapshot
                else {}
            ),
        )
    except StreamResyncError as exc:
        raise HTTPException(status_code=409, detail=exc.detail) from exc
    except MessageCursorError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if session is None:
        raise NotFoundError(f"Session '{session_id}' not found")
    return session


@studio_route("/sessions/{session_id}", method="PUT", area="sessions", name="label_session")
async def label_session_route(session_id: str, body: SessionLabelBody) -> dict[str, Any]:
    """Set or clear the display label without changing the session's activity."""
    # Check before opening a writable store: a missing id must not create a
    # database or run migrations merely because a caller attempted a rename.
    if not await session_exists(session_id):
        raise NotFoundError(f"Session '{session_id}' not found")
    if "user_label" in body.model_fields_set:
        async with StateDB(store_path()) as db:
            if not await db.set_session_user_label(session_id, body.user_label):
                raise NotFoundError(f"Session '{session_id}' not found")
    return await get_session_route(session_id)


@_get("/sessions/{session_id}/stream", name="stream_session", response_class=None)
async def stream_session_route(
    session_id: str,
    cursor: str | None = Query(
        None, description="Opaque cursor from the last delivered session-message SSE frame"
    ),
    mode: str | None = None,
    request: Request = None,
):
    # Pre-flight 404 guard: without it a non-existent session silently
    # returns no messages and waits 60s before "done" with no indication.
    if not await session_exists(session_id):
        raise NotFoundError(f"Session '{session_id}' not found")

    if mode is not None:
        if mode != "live":
            raise HTTPException(status_code=400, detail="Unsupported session stream mode")
        try:
            if not cursor:
                raise StreamResyncError("frontier_unavailable")
            subscriber = await _session_tail_registry(request).subscribe(
                session_id, "messages", cursor
            )
        except StreamResyncError as exc:
            raise HTTPException(status_code=409, detail=exc.detail) from exc
        return _live_tail_response(subscriber)

    # A reconnecting client passes back the id of the last frame it handled, so the
    # replay starts after that row rather than at the top of the session.
    try:
        resume = _decode_session_stream_cursor(cursor, session_id=session_id) if cursor else None
    except SessionStreamCursorError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    async def generate():
        after_ts: float = resume[0] if resume else 0.0
        after_id: str | None = resume[1] if resume else None
        after_branch: str | None = resume[2] if resume else None
        last_heartbeat = time.monotonic()

        while True:
            position = (after_ts, after_id, after_branch)
            messages = await get_session_messages_after(
                session_id, after_ts, after_id, after_branch
            )

            if messages:
                for msg in messages:
                    # The frame id names this row, so a reconnect resumes after it. A row
                    # missing any part of the sort key cannot be named, and emitting it
                    # without an id would let the client resume from an older frame and
                    # replay everything between.
                    ts = msg.get("timestamp")
                    if ts is None:
                        ts = msg.get("created_at")
                    message_id = msg.get("id")
                    branch_id = msg.get("branch_id")
                    payload = json.dumps(msg)
                    if (
                        isinstance(ts, (int, float))
                        and not isinstance(ts, bool)
                        and isinstance(message_id, str)
                        and isinstance(branch_id, str)
                    ):
                        frame = _encode_session_stream_cursor(
                            session_id, float(ts), message_id, branch_id
                        )
                        yield f"id: {frame}\ndata: {payload}\n\n"
                    else:
                        yield f"data: {payload}\n\n"
                # Rows come back in cursor order, so the last one is the resume position; the
                # newest timestamp alone would name a whole group rather than a specific row.
                last = messages[-1]
                after_ts = last.get("timestamp") or last.get("created_at") or after_ts
                after_id = last.get("id")
                after_branch = last.get("branch_id")
                last_heartbeat = time.monotonic()
                # A page may have left rows behind the budget; loop immediately (skipping the
                # done check) to drain them, but only while the cursor is actually moving.
                if (after_ts, after_id, after_branch) != position:
                    continue

            if time.monotonic() - last_heartbeat >= 5.0:
                yield 'data: {"type":"heartbeat"}\n\n'
                last_heartbeat = time.monotonic()

            # Reached only once the cursor stopped moving, so "done" describes the whole
            # stream rather than one page of it.
            state = await get_session_stream_state(session_id)
            if is_session_stream_done(state, now=time.time()):
                yield 'data: {"type":"done"}\n\n'
                return

            await sleep(0.5)

    from lionhub.serve.daemon.services._sse import sse_response

    return sse_response(generate())


# ---------------------------------------------------------------------------
# Route handlers — signals area (lives here; both areas share this module)
# ---------------------------------------------------------------------------


@_get("/sessions/{session_id}/signals", name="stream_signals", response_class=None)
async def stream_signals(
    session_id: str,
    after_seq: int = 0,
    mode: str | None = None,
    snapshot: str | None = None,
    request: Request = None,
) -> Any:
    # Pre-flight 404 guard before opening the stream (ADR-0076).
    if not await session_exists(session_id):
        raise NotFoundError(f"Session '{session_id}' not found")

    if mode is not None:
        if mode != "live":
            raise HTTPException(status_code=400, detail="Unsupported signal stream mode")
        try:
            if not snapshot:
                raise StreamResyncError("frontier_unavailable")
            subscriber = await _session_tail_registry(request).subscribe(
                session_id, "signals", snapshot, after_seq=after_seq
            )
        except StreamResyncError as exc:
            raise HTTPException(status_code=409, detail=exc.detail) from exc
        return _live_tail_response(subscriber)

    from lionhub.serve.daemon.services import signals as signals_svc

    async def generate():
        # A reconnecting client names the last seq it finished handling, so the
        # replay starts after that one rather than at the head of the session.
        cursor = max(0, after_seq)
        last_heartbeat = time.monotonic()

        while True:
            rows = await signals_svc.get_signals_after(session_id, cursor)

            if rows:
                for row in rows:
                    # _PAYLOAD_BYTE_CAP (session/observer.py) caps the payload
                    # column only; the row envelope adds overhead so frames can exceed it.
                    yield f"data: {json.dumps(row)}\n\n"
                    if row["seq"] > cursor:
                        cursor = row["seq"]
                last_heartbeat = time.monotonic()
                # get_signals_after is itself page-limited, so a non-empty
                # batch does not mean the client is caught up to the tip —
                # loop again immediately instead of falling through to the
                # done-check below. Checking "done" here would let a
                # long-completed session's first (oldest) page read as the
                # whole stream and close the connection before the rest ever
                # sends.
                continue

            if time.monotonic() - last_heartbeat >= 5.0:
                yield 'data: {"type":"heartbeat"}\n\n'
                last_heartbeat = time.monotonic()

            state = await get_session_stream_state(session_id)
            if is_session_stream_done(state, now=time.time()):
                yield 'data: {"type":"done"}\n\n'
                return

            await sleep(0.5)

    from lionhub.serve.daemon.services._sse import sse_response

    return sse_response(generate())


@_get("/sessions/{session_id}/signals/page", name="session_signals_page")
async def session_signals_page(
    session_id: str,
    through_seq: int = Query(..., ge=0),
    after_seq: int = Query(0, ge=0),
    limit: int = Query(500, ge=1, le=500),
) -> dict[str, Any]:
    """One bounded persisted prefix page; this read does not subscribe to a live tail."""
    if through_seq < after_seq:
        raise HTTPException(status_code=422, detail="through_seq must be at least after_seq")
    if not await session_exists(session_id):
        raise NotFoundError(f"Session '{session_id}' not found")
    from lionhub.serve.daemon.services import signals as signals_svc

    rows = await signals_svc.get_signals_after(
        session_id, after_seq, through_seq=through_seq, limit=limit + 1
    )
    page = rows[:limit]
    return {
        "signals": page,
        "next_after_seq": page[-1]["seq"] if page else after_seq,
        "through_seq": through_seq,
        "has_more": len(rows) > limit,
    }
