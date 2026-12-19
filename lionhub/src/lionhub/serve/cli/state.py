# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""`li state` — inspect and migrate lionagi state.db."""

from __future__ import annotations

import argparse
import json
import uuid
from pathlib import Path
from typing import Any

from lionagi.ln import coerce_created_at, short_id
from lionhub.orchestration.job import EXIT_CODE_BY_STATUS
from lionhub.orchestration.runs import RUNS_ROOT, _manifest_run_id_matches
from lionhub.serve.cli.registration import CliDeclaration, auto_register
from lionhub.state.content_pruned import CONTENT_PRUNED_KEY, pruned_content_sql
from lionhub.state.session_naming import resolve_display_name

__all__ = [
    # import helpers
    "RUNS_ROOT",
    "_mtime_as_float",
    "_msg_from_collection_entry",
    "_import_runs",
    "_STATUS_MAP",
    "_EXIT_CODE_STATUS_MAP",
    "_derive_import_status",
    "_derive_timestamps",
    "_import_one_run",
    "_import_teams",
    # ops helpers
    "_format_bytes",
    "_list_sessions",
    "_print_stats",
    "_collect_message_breakdown",
    "_checkpoint",
    "_vacuum",
    "_prune",
    "_prune_candidates",
    "_null_content",
    "_null_content_candidates",
    "_null_content_targets",
    "_doctor",
    # CLI entrypoints
    "add_state_subparser",
    "run_state",
    "machine_result",
]


def _mtime_as_float(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        import time

        return time.time()


def _msg_from_collection_entry(raw: dict[str, Any]) -> dict[str, Any]:
    """Convert a branch-collection message dict to the DB insert shape."""
    return {
        "id": raw["id"],
        "created_at": raw["created_at"],
        "node_metadata": raw.get("metadata"),
        "content": raw.get("content", {}),
        "embedding": raw.get("embedding"),
        "sender": raw.get("sender"),
        "recipient": raw.get("recipient"),
        "channel": raw.get("channel"),
        "role": raw["role"],
    }


_STATUS_MAP = {
    "running": "running",
    "completed": "completed",
    "completed_empty": "completed_empty",
    "failed": "failed",
    "aborted": "aborted",
    "timed_out": "timed_out",
    "cancelled": "cancelled",
    "canceled": "cancelled",
    "success": "completed",
    "error": "failed",
    "timeout": "timed_out",
}

_EXIT_CODE_STATUS_MAP = {v: k for k, v in EXIT_CODE_BY_STATUS.items()}


def _derive_import_status(manifest: dict[str, Any]) -> str:
    """Derive session status from run.json fields."""
    raw_status = manifest.get("status")
    if raw_status is not None:
        return _STATUS_MAP.get(str(raw_status).lower(), "completed")

    exit_code = manifest.get("exit_code")
    if exit_code is not None:
        return _EXIT_CODE_STATUS_MAP.get(exit_code, "failed")

    return "completed"


def _derive_timestamps(
    manifest: dict[str, Any],
    run_dir: Path,
) -> tuple[float, float, bool]:
    """Return timestamps plus whether the end came from filesystem evidence."""
    import time as _time

    started_at = manifest.get("started_at")
    ended_at = manifest.get("ended_at")
    ended_at_is_approximate = ended_at is None

    try:
        stat = run_dir.stat()
        fs_ctime = stat.st_birthtime if hasattr(stat, "st_birthtime") else stat.st_ctime
        fs_mtime = stat.st_mtime
    except OSError:
        now = _time.time()
        fs_ctime = now
        fs_mtime = now

    if started_at is None:
        started_at = fs_ctime
    if ended_at is None:
        ended_at = fs_mtime

    if isinstance(started_at, str):
        try:
            started_at = coerce_created_at(started_at).timestamp()
        except (ValueError, TypeError, OverflowError, OSError):
            started_at = fs_ctime
    if isinstance(ended_at, str):
        try:
            ended_at = coerce_created_at(ended_at).timestamp()
        except (ValueError, TypeError, OverflowError, OSError):
            ended_at = fs_mtime
            ended_at_is_approximate = True

    return float(started_at), float(ended_at), ended_at_is_approximate


class ImportMessageConflictError(ValueError):
    """An imported message differs from one listed by another session."""

    def __init__(self, message_id: str, columns: tuple[str, ...]) -> None:
        self.message_id = message_id
        self.columns = columns
        super().__init__(
            f"Imported message {message_id!r} conflicts with another session in: "
            + ", ".join(columns)
        )


async def _shared_import_messages(db: Any, run_id: str, message_ids: list[str]) -> dict[str, Any]:
    """Read existing messages listed by other sessions, in one read snapshot."""
    from sqlalchemy import text

    if not message_ids:
        return {}
    if db.dialect == "sqlite":
        members = "json_each(p.collection) AS members"
    elif db.dialect == "postgresql":
        members = "jsonb_array_elements_text(p.collection::jsonb) AS members(value)"
    else:
        raise ValueError(f"Import message ownership checks do not support {db.dialect!r}")

    # Keep each IN list within SQLite's conservative bind-parameter ceiling.
    unique = list(dict.fromkeys(message_ids))
    shared: dict[str, Any] = {}
    async with db.read_snapshot() as conn:
        for start in range(0, len(unique), 500):
            chunk = unique[start : start + 500]
            placeholders = ",".join(f":message_id_{index}" for index in range(len(chunk)))
            params = {f"message_id_{index}": value for index, value in enumerate(chunk)}
            # A fresh import commonly has no existing IDs: avoid expanding every
            # stored progression when none of this chunk can overlap a message.
            existing = (
                (
                    await conn.execute(
                        text(f"SELECT id FROM messages WHERE id IN ({placeholders})"),  # noqa: S608
                        params,
                    )
                )
                .scalars()
                .all()
            )
            if not existing:
                continue
            placeholders = ",".join(f":message_id_{index}" for index in range(len(existing)))
            params = {f"message_id_{index}": value for index, value in enumerate(existing)}
            params["run_id"] = run_id
            sql = (  # noqa: S608 -- only fixed SQL fragments and generated bind names
                "SELECT m.id, CAST(m.content AS TEXT) AS content, "  # noqa: S608 -- fixed SQL and bind names only
                "CAST(m.node_metadata AS TEXT) AS node_metadata, "
                "m.role, m.sender, m.recipient, m.channel, m.embedding, "
                "m.lion_class AS lion_class_id, mt.lion_class AS lion_class "
                "FROM messages m LEFT JOIN message_types mt ON mt.type_id = m.lion_class "
                f"WHERE m.id IN ({placeholders}) AND ("  # noqa: S608
                "EXISTS (SELECT 1 FROM sessions s WHERE s.id != :run_id "
                "AND (s.first_msg_id = m.id OR s.last_msg_id = m.id)) OR "
                "EXISTS (SELECT 1 FROM branches b JOIN sessions s ON s.id = b.session_id "
                "WHERE b.system_msg_id = m.id AND s.id != :run_id) OR "
                "m.id IN (SELECT members.value FROM progressions p "
                f"CROSS JOIN {members} "  # noqa: S608
                "WHERE EXISTS (SELECT 1 FROM sessions s "
                "WHERE s.progression_id = p.id AND s.id != :run_id) OR "
                "EXISTS (SELECT 1 FROM branches b JOIN sessions s ON s.id = b.session_id "
                "WHERE b.progression_id = p.id AND s.id != :run_id)))"
            )
            rows = (await conn.execute(text(sql), params)).mappings().all()
            for row in rows:
                # CAST avoids driver-specific JSON decoding; parse each JSON
                # text once so a JSON string such as "true" stays a string.
                record = dict(row)
                record["content"] = json.loads(record["content"])
                metadata = record["node_metadata"]
                record["node_metadata"] = None if metadata is None else json.loads(metadata)
                shared[record["id"]] = record
    return shared


def _import_content_bytes(content: Any) -> str:
    """Compare JSON without collapsing booleans into numeric values."""
    return json.dumps(content, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _import_message_fingerprint(raw: dict[str, Any]) -> str:
    """Identify repeated input without inspecting fields the importer ignores."""
    return json.dumps(_msg_from_collection_entry(raw), sort_keys=True, separators=(",", ":"))


def _import_message_differences(existing: dict[str, Any], raw: dict[str, Any]) -> tuple[str, ...]:
    """Compare the fields the normal message upsert would replace."""
    from lionhub.state.db import _MESSAGE_UPSERT_FIELDS, _pack_embedding

    incoming = _msg_from_collection_entry(raw)
    metadata = incoming["node_metadata"]
    lion_class = (metadata or {}).get("lion_class", "") or "__unknown__"
    stored_lion_class = existing["lion_class"] if existing["lion_class_id"] != 0 else "__unknown__"
    differences = []
    # Preserve the established diagnostic order while using the upsert's
    # authoritative field set.
    order = (
        "content",
        "node_metadata",
        "role",
        "sender",
        "recipient",
        "channel",
        "lion_class",
        "embedding",
    )
    for field in sorted(_MESSAGE_UPSERT_FIELDS, key=order.index):
        if field == "lion_class":
            differs = _import_content_bytes(stored_lion_class) != _import_content_bytes(lion_class)
        elif field == "embedding":
            differs = _pack_embedding(existing[field]) != _pack_embedding(incoming[field])
        else:
            differs = _import_content_bytes(existing[field]) != _import_content_bytes(
                incoming[field]
            )
        if differs:
            differences.append(field)
    return tuple(differences)


class _ImportAlreadyExistsError(Exception):
    """Abort the transaction when another importer admitted this run first."""


def _import_candidates_sql(dialect: str) -> str:
    if dialect == "sqlite":
        return "SELECT value AS id FROM json_each(:candidate_ids)"
    if dialect == "postgresql":
        return "SELECT value AS id FROM jsonb_array_elements_text(CAST(:candidate_ids AS jsonb))"
    raise ValueError(f"Import message ownership checks do not support {dialect!r}")


async def _shared_import_messages_in_tx(
    conn: Any, dialect: str, run_id: str, message_ids: list[str]
) -> dict[str, Any]:
    """Read all shared candidates in this transaction with one membership expansion."""
    from sqlalchemy import text

    if not message_ids:
        return {}
    candidates = _import_candidates_sql(dialect)
    members = (
        "json_each(p.collection) AS members"
        if dialect == "sqlite"
        else "jsonb_array_elements_text(p.collection::jsonb) AS members(value)"
    )
    sql = (  # noqa: S608 -- fragments are selected above, values are bound
        f"WITH candidates AS ({candidates}) "  # noqa: S608 -- fixed dialect fragments only
        "SELECT m.id, CAST(m.content AS TEXT) AS content, "
        "CAST(m.node_metadata AS TEXT) AS node_metadata, "
        "m.role, m.sender, m.recipient, m.channel, m.embedding, "
        "m.lion_class AS lion_class_id, mt.lion_class AS lion_class "
        "FROM messages m LEFT JOIN message_types mt ON mt.type_id = m.lion_class "
        "WHERE m.id IN (SELECT id FROM candidates) AND ("
        "EXISTS (SELECT 1 FROM sessions s WHERE s.id != :run_id "
        "AND (s.first_msg_id = m.id OR s.last_msg_id = m.id)) OR "
        "EXISTS (SELECT 1 FROM branches b JOIN sessions s ON s.id = b.session_id "
        "WHERE b.system_msg_id = m.id AND s.id != :run_id) OR "
        "m.id IN (SELECT members.value FROM progressions p "
        f"CROSS JOIN {members} "
        "WHERE (EXISTS (SELECT 1 FROM sessions s "
        "WHERE s.progression_id = p.id AND s.id != :run_id) OR "
        "EXISTS (SELECT 1 FROM branches b JOIN sessions s ON s.id = b.session_id "
        "WHERE b.progression_id = p.id AND s.id != :run_id)) "
        "AND members.value IN (SELECT id FROM candidates)))"
    )
    rows = (
        await conn.execute(text(sql), {"candidate_ids": json.dumps(message_ids), "run_id": run_id})
    ).mappings()
    shared = {}
    for row in rows:
        record = dict(row)
        record["content"] = json.loads(record["content"])
        metadata = record["node_metadata"]
        record["node_metadata"] = None if metadata is None else json.loads(metadata)
        shared[record["id"]] = record
    return shared


async def _lock_import_messages_in_tx(conn: Any, message_ids: list[str]) -> set[str]:
    """Lock currently present PostgreSQL candidate rows in deterministic order."""
    from sqlalchemy import text

    if not message_ids:
        return set()
    candidates = _import_candidates_sql("postgresql")
    sql = (  # noqa: S608 -- candidate SQL is fixed and IDs are bound
        "SELECT m.id FROM messages m "  # noqa: S608 -- fixed SQL and bound candidate values
        f'WHERE m.id IN ({candidates}) ORDER BY m.id COLLATE "C" FOR UPDATE OF m'
    )
    rows = await conn.execute(text(sql), {"candidate_ids": json.dumps(message_ids)})
    return set(rows.scalars().all())


async def _existing_sqlite_import_messages_in_tx(conn: Any, message_ids: list[str]) -> set[str]:
    """Find present SQLite candidates under the import transaction's writer reservation."""
    from sqlalchemy import text

    if not message_ids:
        return set()
    sql = (
        "WITH candidates AS (SELECT value AS id FROM json_each(:candidate_ids)) "
        "SELECT id FROM messages WHERE id IN (SELECT id FROM candidates)"
    )
    rows = await conn.execute(text(sql), {"candidate_ids": json.dumps(message_ids)})
    return set(rows.scalars().all())


async def _import_one_run(
    db: Any,
    run_id: str,
    run_dir: Path,
    manifest: dict[str, Any],
) -> tuple[int, int, int]:
    from sqlalchemy import text

    from lionhub.state import StateDB

    db._refuse_in_compatibility("import_runs", "run import is not supported in compatibility mode")
    created_at = _mtime_as_float(run_dir)
    session_name = manifest.get("kind") or "agent"

    status = _derive_import_status(manifest)
    started_at, ended_at, ended_at_is_approximate = _derive_timestamps(manifest, run_dir)

    session_prog_id = str(uuid.uuid4())
    branches_dir = run_dir / "branches"
    branch_files = list(branches_dir.glob("*.json")) if branches_dir.exists() else []
    prepared_branches: list[tuple[Path, dict[str, Any], list[dict[str, Any]]]] = []
    # Read once and validate the selected messages before the first database write.
    # Later branch errors must not strand a partially imported session or
    # overwrite a shared message before the invalid entry is discovered.
    for branch_file in sorted(branch_files, key=lambda p: p.stat().st_mtime):
        try:
            branch_data = json.loads(branch_file.read_text())
        except Exception as exc:
            print(f"    [warn] {branch_file.name}: failed to read — {exc}")
            continue
        messages_pile = branch_data.get("messages", {})
        raw_collection = messages_pile.get("collections", [])
        order = messages_pile.get("progression", {}).get("order", [])
        by_id = {m["id"]: (index, m) for index, m in enumerate(raw_collection) if "id" in m}
        selected = (
            [by_id[mid] for mid in order if mid in by_id]
            if order
            else list(enumerate(raw_collection))
        )
        for index, raw_msg in selected:
            message_id = raw_msg.get("id") if isinstance(raw_msg, dict) else None
            try:
                StateDB.validate_progression_message_id(session_prog_id, message_id)
            except ValueError as exc:
                raise ValueError(f"{branch_file.name}: message entry {index}: {exc}") from exc
        prepared_branches.append((branch_file, branch_data, [message for _, message in selected]))

    selected_messages = [message for _, _, messages in prepared_branches for message in messages]
    unique_messages: dict[str, dict[str, Any]] = {}
    for message in selected_messages:
        unique_messages.setdefault(message["id"], message)

    raw_kind = (manifest.get("kind") or "").lower()
    invocation_kind = {"agent": "agent", "play": "play", "flow": "flow", "fanout": "fanout"}.get(
        raw_kind
    )
    artifacts_path = manifest.get("artifact_root") or manifest.get("artifacts_path")
    if artifacts_path is None:
        candidate = run_dir / "artifacts"
        if candidate.exists():
            artifacts_path = str(candidate)
    session = {
        "id": run_id,
        "created_at": created_at,
        "node_metadata": None,
        "name": session_name,
        "user": None,
        "progression_id": session_prog_id,
        "first_msg_id": None,
        "last_msg_id": None,
        "invocation_kind": invocation_kind,
        "playbook_name": manifest.get("playbook_name") or manifest.get("playbook"),
        "agent_name": manifest.get("agent_name") or manifest.get("agent"),
        "artifacts_path": artifacts_path,
        "source_kind": "imported_fs",
        "status": status,
        "started_at": started_at,
        "ended_at": ended_at,
        "ended_at_is_approximate": ended_at_is_approximate,
    }
    session_params, session_now = db._prepare_session_insert(session)
    branch_info = []
    for branch_file, branch_data, ordered_msgs in prepared_branches:
        branch_id = branch_data.get("id") or branch_file.stem
        branch_created_at = branch_data.get("created_at") or _mtime_as_float(branch_file)
        system_msg_id = next(
            (message["id"] for message in ordered_msgs if message.get("role") == "system"),
            None,
        )
        manifest_branch_meta = next(
            (item for item in manifest.get("branches", []) if item.get("id") == branch_id), {}
        )
        node_meta: dict[str, Any] = {}
        provider = manifest_branch_meta.get("provider") or manifest.get("provider")
        model = manifest_branch_meta.get("model") or manifest.get("model")
        if provider:
            node_meta["provider"] = provider
        if model:
            node_meta["model"] = model
        branch_info.append(
            (
                {
                    "id": branch_id,
                    "created_at": branch_created_at,
                    "node_metadata": node_meta or None,
                    "user": branch_data.get("user"),
                    "name": manifest_branch_meta.get("name") or manifest.get("kind"),
                    "session_id": run_id,
                    "progression_id": str(uuid.uuid4()),
                    "system_msg_id": system_msg_id,
                },
                ordered_msgs,
            )
        )

    try:
        async with db._tx() as conn:
            reserved: set[str] = set()
            existing: set[str] = set()
            candidate_ids = sorted(unique_messages)
            if db.dialect == "postgresql":
                existing = await _lock_import_messages_in_tx(conn, candidate_ids)
            found = await conn.execute(
                text("SELECT id FROM sessions WHERE id = :id"), {"id": run_id}
            )
            if found.first() is not None:
                raise _ImportAlreadyExistsError

            if db.dialect == "sqlite":
                existing = await _existing_sqlite_import_messages_in_tx(conn, candidate_ids)
            shared_ids = sorted(existing)
            shared = await _shared_import_messages_in_tx(conn, db.dialect, run_id, shared_ids)
            compared: set[tuple[str, str]] = set()

            def check_shared(rows: dict[str, Any]) -> None:
                for message in selected_messages:
                    message_id = message["id"]
                    if message_id in rows:
                        key = (message_id, _import_message_fingerprint(message))
                        if key not in compared:
                            differences = _import_message_differences(rows[message_id], message)
                            if differences:
                                raise ImportMessageConflictError(message_id, differences)
                            compared.add(key)

            check_shared(shared)

            await db._create_progression_in_tx(conn, session_prog_id)
            admitted = await db._create_session_in_tx(conn, session, session_params, session_now)
            if not admitted:
                raise _ImportAlreadyExistsError

            if db.dialect == "postgresql":
                conflicted = []
                for message_id in candidate_ids:
                    if message_id not in existing:
                        inserted = await db._insert_import_message_if_absent_in_tx(
                            conn, _msg_from_collection_entry(unique_messages[message_id])
                        )
                        if inserted:
                            reserved.add(message_id)
                        else:
                            conflicted.append(message_id)
                if conflicted:
                    existing.update(await _lock_import_messages_in_tx(conn, conflicted))
                    late_shared = await _shared_import_messages_in_tx(
                        conn, db.dialect, run_id, conflicted
                    )
                    check_shared(late_shared)
                    shared.update(late_shared)

            session_msg_ids: list[str] = []
            pending_reserved = set(reserved)
            last_written: dict[str, str] = {}
            for branch, ordered_msgs in branch_info:
                branch_msg_ids: list[str] = []
                for raw_msg in ordered_msgs:
                    message_id = raw_msg["id"]
                    if message_id not in shared:
                        fingerprint = _import_message_fingerprint(raw_msg)
                        if message_id in pending_reserved:
                            pending_reserved.remove(message_id)
                        elif last_written.get(message_id) != fingerprint:
                            msg = _msg_from_collection_entry(raw_msg)
                            if (
                                message_id in reserved
                                or message_id in existing
                                or not await db._insert_import_message_if_absent_in_tx(conn, msg)
                            ):
                                db._validate_message(msg)
                                await db._insert_message_in_tx(conn, msg)
                            else:
                                reserved.add(message_id)
                        last_written[message_id] = fingerprint
                    branch_msg_ids.append(message_id)
                await db._create_progression_in_tx(conn, branch["progression_id"], branch_msg_ids)
                await db._create_branch_in_tx(conn, branch)
                session_msg_ids.extend(branch_msg_ids)

            if session_msg_ids:
                await db._set_progression_in_tx(conn, session_prog_id, session_msg_ids)
                await db._update_session_message_refs_in_tx(
                    conn, run_id, session_msg_ids[0], session_msg_ids[-1]
                )
    except _ImportAlreadyExistsError:
        return 0, 0, 0

    total_branches = len(branch_info)
    total_messages = len(session_msg_ids)
    print(f"  imported {run_id}: {total_branches} branch(es), {total_messages} message(s)")
    return 1, total_branches, total_messages


def _format_bytes(n: int) -> str:
    for unit in ("B", "KiB", "MiB", "GiB"):
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TiB"


async def _collect_sessions(db: Any, *, limit: int, status: str | None) -> list[dict[str, Any]]:
    """Sessions newest-first, each with its branch and message counts.

    The one query the listing runs, so the printed table and the machine result
    report the same rows and the same counts rather than two readings of the
    store taken by two pieces of code.
    """
    from sqlalchemy import inspect, text

    async with db._read() as conn:
        # Machine reads open the store read-only and cannot migrate an older
        # schema. A missing label column means there is no explicit label yet.
        columns = await conn.run_sync(
            lambda sync: {col["name"] for col in inspect(sync).get_columns("sessions")}
        )
        user_label = "user_label" if "user_label" in columns else "NULL AS user_label"
        # Same fields resolve_display_name reads for the Studio API, so all
        # surfaces agree instead of exposing the raw system name here.
        select_cols = (
            f"id, name, {user_label}, status, updated_at, playbook_name, agent_name, "
            "show_play_name, started_at"
        )
        if status:
            rows = (
                (
                    await conn.execute(
                        text(
                            f"SELECT {select_cols} FROM sessions "  # noqa: S608
                            "WHERE status = :st ORDER BY updated_at DESC LIMIT :lim"
                        ),
                        {"st": status, "lim": limit},
                    )
                )
                .mappings()
                .all()
            )
        else:
            rows = (
                (
                    await conn.execute(
                        text(
                            f"SELECT {select_cols} FROM sessions "  # noqa: S608
                            "ORDER BY updated_at DESC LIMIT :lim"
                        ),
                        {"lim": limit},
                    )
                )
                .mappings()
                .all()
            )

    collected: list[dict[str, Any]] = []
    for row in rows:
        sid = row["id"]
        async with db._read() as conn:
            bc = (
                (
                    await conn.execute(
                        text("SELECT COUNT(*) AS n FROM branches WHERE session_id = :sid"),
                        {"sid": sid},
                    )
                )
                .mappings()
                .first()["n"]
            )

            prog_row = (
                (
                    await conn.execute(
                        text("SELECT progression_id FROM sessions WHERE id = :id"),
                        {"id": sid},
                    )
                )
                .mappings()
                .first()
            )
        msg_count = 0
        if prog_row and prog_row["progression_id"]:
            prog_data = await db.get_progression(prog_row["progression_id"])
            msg_count = len(prog_data)
        collected.append(
            {
                "id": sid,
                "name": resolve_display_name(dict(row)),
                "status": row["status"],
                "updated_at": row["updated_at"],
                "branch_count": bc,
                "message_count": msg_count,
            }
        )
    return collected


async def _list_sessions(*, limit: int = 50, status: str | None = None) -> None:
    import time

    from lionhub.state.db import StateDB

    async with StateDB() as db:
        rows = await _collect_sessions(db, limit=limit, status=status)

        if not rows:
            print("(no sessions in state.db)")
            return

        header = (
            f"{'ID':<36}  {'NAME':<16}  {'STATUS':<10}  "
            f"{'BRANCHES':>8}  {'MESSAGES':>8}  {'UPDATED':<20}"
        )
        print(header)
        print("-" * len(header))
        for row in rows:
            name = (row["name"] or "")[:16]
            sstat = (row["status"] or "")[:10]
            updated = row["updated_at"]
            updated_str = (
                time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(updated)) if updated else ""
            )
            print(
                f"{row['id']:<36}  {name:<16}  {sstat:<10}  "
                f"{row['branch_count']:>8}  {row['message_count']:>8}  {updated_str:<20}"
            )


# The tables a size report counts, and the pragmas it reads, in the order both
# are printed. Named once so the machine result and the printout cannot come to
# describe different databases.
_STATS_TABLES = (
    "messages",
    "progressions",
    "sessions",
    "branches",
    "definitions",
    "shows",
    "plays",
)

_STATS_PRAGMAS = (
    "journal_mode",
    "wal_autocheckpoint",
    "busy_timeout",
    "synchronous",
    "foreign_keys",
)

# Age thresholds the message breakdown reports, in days. Every one is printed
# whether or not a row falls in it, because a bucket reading zero is itself the
# answer: it says a prune keeping that many days can free nothing.
_MESSAGE_AGE_DAYS = (7, 14, 30, 90)


def _db_sizes() -> dict[str, Any]:
    """Bytes on disk for the configured store, when the configured store is a file.

    Size and WAL are questions about a file. A server or in-memory URL still has
    rows to report; it just has no bytes on disk to report them next to, and
    answering with the default path's size there would describe a file nothing
    is reading. ``is_file`` says which case this is, so a null size means "not
    answerable" and can never be read as "empty".
    """
    from lionhub.state.db import StateDB, state_db_file
    from lionhub.state.engine import mask_credentials, mask_db_url

    db_path = state_db_file()
    if db_path is None:
        # A store with no file behind it is a server URL, so this name is the
        # one that most obviously carries a password. `is_file` is already
        # false here, so nothing downstream treats it as a path to open.
        return {
            "path": mask_db_url(StateDB().url),
            "is_file": False,
            "exists": False,
            "size_bytes": None,
            "wal_size_bytes": None,
        }
    wal_path = db_path.with_name(db_path.name + "-wal")
    return {
        # And so is this one, less obviously. A store URL with no scheme is
        # read as a filesystem path, credential and all, which puts a password
        # in the name of a real file and sends it down the branch that looks
        # like it has nothing to hide.
        "path": mask_credentials(str(db_path)),
        "is_file": True,
        "exists": db_path.exists(),
        "size_bytes": db_path.stat().st_size if db_path.exists() else 0,
        "wal_size_bytes": wal_path.stat().st_size if wal_path.exists() else 0,
    }


async def _collect_message_breakdown(db: Any) -> dict[str, Any]:
    """Messages by role and by age — the two axes a retention decision is made on.

    A total row count can't say whether a retention setting reclaims anything;
    the age histogram makes that readable before a prune runs rather than
    after. Counts only, no content-size sum: that query is unindexable here
    (measured 57s against 1.68M rows, vs under 2s for everything else) — the
    prune command reports the size of its own touched population instead.
    """
    import time as _time

    from sqlalchemy import text

    now = _time.time()

    async with db._read() as conn:
        role_rows = (
            (
                await conn.execute(
                    text(
                        "SELECT role AS r, COUNT(*) AS n FROM messages GROUP BY role ORDER BY n DESC"
                    )
                )
            )
            .mappings()
            .all()
        )

    by_role: list[dict[str, Any]] = [{"role": r["r"], "count": r["n"]} for r in role_rows]

    by_age: list[dict[str, Any]] = []
    for days in _MESSAGE_AGE_DAYS:
        async with db._read() as conn:
            row = (
                (
                    await conn.execute(
                        text("SELECT COUNT(*) AS n FROM messages WHERE created_at < :cutoff"),
                        {"cutoff": now - days * 86400},
                    )
                )
                .mappings()
                .first()
            )
        by_age.append({"older_than_days": days, "count": row["n"]})

    async with db._read() as conn:
        row = (
            (await conn.execute(text("SELECT MIN(created_at) AS oldest FROM messages")))
            .mappings()
            .first()
        )
    oldest = row["oldest"] if row else None
    # None on an empty table, and reported as None rather than as an age of
    # zero: no messages and messages all written this instant are different
    # states, and only one of them says a prune has nothing to reach.
    oldest_age_days = None if oldest is None else (now - oldest) / 86400.0

    return {
        "messages_by_role": by_role,
        "messages_by_age": by_age,
        "oldest_message_age_days": oldest_age_days,
    }


async def _collect_stats(db: Any) -> dict[str, Any]:
    """Row counts, the message breakdown, the session status distribution, and the pragmas."""
    from sqlalchemy import text

    counts: dict[str, int] = {}
    for table in _STATS_TABLES:
        async with db._read() as conn:
            row = (
                (
                    await conn.execute(
                        text(f"SELECT COUNT(*) AS n FROM {table}")  # noqa: S608
                    )
                )
                .mappings()
                .first()
            )
        counts[table] = row["n"]

    async with db._read() as conn:
        status_rows = (
            (
                await conn.execute(
                    text(
                        "SELECT status AS s, COUNT(*) AS n "
                        "FROM sessions GROUP BY status ORDER BY n DESC"
                    )
                )
            )
            .mappings()
            .all()
        )

    pragmas: dict[str, Any] = {}
    for pragma in _STATS_PRAGMAS:
        async with db._read() as conn:
            row = (await conn.execute(text(f"PRAGMA {pragma}"))).first()
        pragmas[pragma] = row[0] if row else None

    breakdown = await _collect_message_breakdown(db)

    return {
        "row_counts": counts,
        # A list of pairs, not an object: a session whose status was never
        # recorded is a null key, and the printout's "(null)" placeholder for it
        # would be indistinguishable from a status literally spelled that way.
        "sessions_by_status": [{"status": r["s"], "count": r["n"]} for r in status_rows],
        "pragmas": pragmas,
        **breakdown,
    }


async def _print_stats() -> None:
    from lionhub.state.db import StateDB

    sizes = _db_sizes()

    print(f"state.db path:   {sizes['path']}")
    if sizes["is_file"]:
        print(f"state.db size:   {_format_bytes(sizes['size_bytes'])}")
        print(f"state.db-wal:    {_format_bytes(sizes['wal_size_bytes'])}")
    else:
        print("state.db size:   (not a local file)")
    print()

    if sizes["is_file"] and not sizes["exists"]:
        print("(no state.db yet — first run will create it)")
        return

    async with StateDB() as db:
        collected = await _collect_stats(db)

    print("Row counts:")
    for table, n in collected["row_counts"].items():
        print(f"  {table:<14} {n:>10}")
    print()

    print("Messages by role:")
    for entry in collected["messages_by_role"]:
        label = "(null)" if entry["role"] is None else entry["role"]
        print(f"  {label:<14} {entry['count']:>10}")
    if not collected["messages_by_role"]:
        print("  (none)")
    print()

    print("Messages by age:")
    for entry in collected["messages_by_age"]:
        print(f"  older than {entry['older_than_days']:>3}d {entry['count']:>10}")
    oldest = collected["oldest_message_age_days"]
    if oldest is None:
        print("  oldest          (no messages)")
    else:
        print(f"  oldest       {oldest:>10.1f}d")
        # About MESSAGES, not the prune as a whole: `li state prune` selects by
        # session age and frees only messages nothing surviving still
        # references, so it can delete thousands of sessions and free no
        # message rows at all.
        print("  (messages only — prune selects by SESSION age, see prune's own output)")
    print()

    print("Sessions by status:")
    for entry in collected["sessions_by_status"]:
        label = "(null)" if entry["status"] is None else entry["status"]
        print(f"  {label:<14} {entry['count']:>10}")
    print()

    print("PRAGMAs:")
    for pragma, value in collected["pragmas"].items():
        print(f"  {pragma:<22} {'?' if value is None else value}")


async def _checkpoint(mode: str) -> str:
    from lionhub.state.db import StateDB

    async with StateDB() as db:
        row = await db.checkpoint(mode)
        if row is None:
            return "(not applicable on this backend)"
        return f"busy={row[0]}, log_pages={row[1]}, checkpointed={row[2]}"


async def _vacuum() -> None:
    from lionhub.state.db import StateDB

    async with StateDB() as db:
        await db.vacuum()


async def _migrate() -> str:
    from lionhub.state.db import SCHEMA_VERSION, StateDB

    db = StateDB()
    try:
        await db.migrate()
        if db._migration_result is None:
            raise RuntimeError("The state store migration did not report a committed outcome.")
        previous, changed = db._migration_result
    finally:
        await db.close()
    if previous is None:
        return f"Initialized state store at schema version {SCHEMA_VERSION}."
    if str(previous) != SCHEMA_VERSION:
        return f"Migrated state store schema from {previous} to {SCHEMA_VERSION}."
    if changed:
        return f"Repaired state store at schema version {SCHEMA_VERSION}."
    if changed is None:
        return f"Reconciled state store at schema version {SCHEMA_VERSION}."
    return f"State store already at schema version {SCHEMA_VERSION}; nothing to migrate."


def _report_old_names() -> int:
    from lionagi._feature_errors import MissingFeatureError
    from lionagi.ln.concurrency import run_async
    from lionagi.migration.convert import Mapping, MappingError
    from lionhub.orchestration.console import log_error
    from lionhub.state.db import StateDB
    from lionhub.state.engine import mask_credentials, mask_db_url

    from ._state_old_names import find_old_names

    try:
        mapping = Mapping.load()
    except MappingError as exc:
        log_error(f"error reading the lionagi 2.0.0 mapping: {exc}")
        return 1
    db = StateDB()
    try:
        found = run_async(find_old_names(db, mapping))
    except (ModuleNotFoundError, MissingFeatureError):
        raise
    except Exception as exc:  # noqa: BLE001 -- report store errors without their traceback
        log_error(f"error reading state store: {mask_credentials(str(exc))}")
        return 1
    if found is None:
        print(f"No state store at {mask_db_url(db.url)}, so no stored name needs converting.")
        return 0
    if not found:
        print("No stored message class name needs converting for lionagi 2.0.0.")
        return 0
    print("column\told_name\tnew_name\tmessages")
    for row in found:
        print(f"{row.column}\t{row.old}\t{row.new}\t{row.messages}")
    names = len({row.old for row in found})
    print(
        f"{names} stored class name(s) are rewritten by mapping {mapping.name} "
        f"(sha256 {mapping.digest}). The store was not changed."
    )
    return 0


def _state_version(argv: list[str]) -> dict[str, Any]:
    from lionagi._feature_errors import MissingFeatureError
    from lionagi.ln.concurrency import run_async
    from lionhub.state.db import ForeignLineageError, StateDB, UnrecognizedStoreError

    from .machine import MachineError

    if argv:
        raise MachineError("invalid_input", "li state version takes no arguments")
    try:
        return run_async(StateDB()._inspect_schema_version())
    except (MissingFeatureError, ModuleNotFoundError):
        raise
    except (ForeignLineageError, UnrecognizedStoreError) as exc:
        raise MachineError(
            "unavailable", "The configured store has no recognized native schema."
        ) from exc
    except Exception as exc:
        raise MachineError(
            "unavailable", "Could not read the configured state store's schema."
        ) from exc


# Which sessions the prune deletes, written once. The prune selects ids with it
# and the check below counts what it still selects afterwards; two copies of this
# predicate drifting apart would make the pair agree while describing different
# populations, which is worse than having no check.
_PRUNE_VICTIMS = (
    "FROM sessions "
    "WHERE id NOT IN ("
    "  SELECT id FROM sessions ORDER BY updated_at DESC LIMIT :keep_n"
    ") AND (updated_at < :cutoff OR updated_at IS NULL)"
    " AND NOT EXISTS (SELECT 1 FROM cli_worker_spawns w"
    " WHERE w.session_id = sessions.id AND w.confirmed_empty_at IS NULL)"
)

# Bound the number of records submitted to each executemany call. Each
# statement binds only one id, including on SQLite builds with a 999 limit.
_PRUNE_VICTIM_INSERT_BATCH_SIZE = 500


async def _prune_candidates(*, keep_days: int, keep_n: int) -> dict[str, Any]:
    """Recount what the prune's own predicate selects, and how old the oldest
    session is. Printed beside the prune's result as a cross-check: after a
    real run this must read zero, after a preview it must match the count the
    preview reported. The age guards against a keep-window wider than the
    whole store, which selects nothing and would otherwise report a no-op
    prune as an unqualified success.
    """
    import time as _time

    from sqlalchemy import text

    from lionhub.state.db import StateDB

    cutoff = _time.time() - (keep_days * 86400)
    now = _time.time()

    async with StateDB() as db:
        async with db._read() as conn:
            row = (
                (
                    await conn.execute(
                        text(f"SELECT COUNT(*) AS n {_PRUNE_VICTIMS}"),  # noqa: S608
                        {"keep_n": keep_n, "cutoff": cutoff},
                    )
                )
                .mappings()
                .first()
            )
            remaining = row["n"]
            row = (
                (await conn.execute(text("SELECT MIN(updated_at) AS oldest FROM sessions")))
                .mappings()
                .first()
            )
    oldest = row["oldest"] if row else None
    return {
        "candidates": remaining,
        # None rather than an age of zero on an empty store: no sessions and
        # sessions all touched this instant are different states.
        "oldest_session_age_days": None if oldest is None else (now - oldest) / 86400.0,
    }


class _PreviewOnlyError(Exception):
    """Signals the end of a preview so its transaction unwinds instead of
    committing. The preview runs the real prune statements and refuses to
    commit them, carrying the real counts out via this exception, so the
    reported "would free" number can't drift from the real one."""

    def __init__(self, counts: dict[str, Any]) -> None:
        super().__init__("preview complete")
        self.counts = counts


async def _prune(
    *,
    keep_days: int,
    keep_n: int,
    dry_run: bool,
) -> dict[str, Any]:
    """Delete old sessions and the branches, progressions and messages they owned.

    ``dry_run`` runs exactly the same statements and then rolls the transaction
    back, so the reported counts are measurements of the prune rather than an
    estimate of it.
    """
    import time as _time

    from lionhub.state.db import StateDB, _locked_cli_worker_prune_candidates

    cutoff = _time.time() - (keep_days * 86400)

    from sqlalchemy import text

    from lionhub.orchestration._prune_lineage import (
        _non_array_progression_sql,
        _progression_members,
        _prune_lineage_refs_sql,
        _prune_temp_table,
        _retained_message_ids_sql,
    )
    from lionhub.state.lifecycle._retention import (
        _checking_delivery,
        _DeliveryReadError,
        _lock_delivery_writes,
        _lock_session_resolvers,
        _owed_retention_sql,
    )

    counts: dict[str, Any] = {"sessions": 0, "branches": 0, "messages": 0}

    async with StateDB() as db:
        if db.dialect not in ("sqlite", "postgresql"):
            raise ValueError(f"State prune does not support {db.dialect!r}")
        victims = _prune_temp_table(db.dialect, "prune_victims")
        orphans = _prune_temp_table(db.dialect, "prune_orphan_progressions")
        direct = _prune_temp_table(db.dialect, "prune_direct_messages")
        lineage = _prune_temp_table(db.dialect, "prune_lineage_refs")
        members = _progression_members(db.dialect)
        non_array = _non_array_progression_sql(db.dialect)

        try:
            async with db._tx() as conn:
                rows = (
                    (
                        await conn.execute(
                            text(f"SELECT id {_PRUNE_VICTIMS}"),  # noqa: S608
                            {"keep_n": keep_n, "cutoff": cutoff},
                        )
                    )
                    .mappings()
                    .all()
                )
                victim_ids = await _locked_cli_worker_prune_candidates(
                    conn, [r["id"] for r in rows], dialect=db.dialect
                )
                if not victim_ids:
                    raise _PreviewOnlyError(counts)

                # Keep one globally deduplicated set for all subsequent steps:
                # collecting and deleting one chunk at a time can misclassify
                # progressions or messages shared by multiple victim sessions.
                await conn.execute(text(f"DROP TABLE IF EXISTS {victims}"))
                await conn.execute(
                    text(
                        f"CREATE TEMPORARY TABLE {victims} (id TEXT PRIMARY KEY, owed INTEGER DEFAULT 0)"
                    )
                )
                for start in range(0, len(victim_ids), _PRUNE_VICTIM_INSERT_BATCH_SIZE):
                    await conn.execute(
                        text(f"INSERT INTO {victims} (id) VALUES (:id)"),  # noqa: S608
                        [
                            {"id": value}
                            for value in victim_ids[start : start + _PRUNE_VICTIM_INSERT_BATCH_SIZE]
                        ],
                    )
                # The worker guard locks candidates first. Recheck retention on
                # that exact set before examining or deleting any dependents.
                await conn.execute(
                    text(
                        f"DELETE FROM {victims} WHERE id NOT IN (SELECT id {_PRUNE_VICTIMS})"  # noqa: S608
                    ),
                    {"keep_n": keep_n, "cutoff": cutoff},
                )

                select_victims = text(f"SELECT id FROM {victims} ORDER BY id")  # noqa: S608
                eligible = (await conn.execute(select_victims)).scalars().all()
                if not eligible:
                    raise _PreviewOnlyError(counts)
                await _lock_session_resolvers(conn, eligible)
                await _lock_delivery_writes(conn)
                debt = _owed_retention_sql("session", f"SELECT id FROM {victims}")  # noqa: S608
                with _checking_delivery("session", len(eligible)):
                    await conn.execute(
                        text(f"UPDATE {victims} SET owed = 1 WHERE id IN ({debt})")  # noqa: S608
                    )
                    owed_count = (
                        await conn.execute(
                            text(f"SELECT COUNT(*) FROM {victims} WHERE owed = 1")  # noqa: S608
                        )
                    ).scalar_one()

                retained_tables = (
                    "artifacts",
                    "plays",
                    "team_messages",
                    "dispatch_outbox",
                    "approvals",
                )
                by_reference = {}
                for table in retained_tables:
                    count = (
                        await conn.execute(
                            text(
                                f"SELECT COUNT(DISTINCT session_id) FROM {table} "  # noqa: S608
                                f"WHERE session_id IN (SELECT id FROM {victims})"
                            )
                        )
                    ).scalar_one()
                    if count:
                        by_reference[table] = count
                if by_reference:
                    referenced = " OR ".join(
                        f"id IN (SELECT session_id FROM {table} "  # noqa: S608
                        "WHERE session_id IS NOT NULL)"
                        for table in retained_tables
                    )
                    counts["skipped_by_reference"] = by_reference
                    await conn.execute(
                        text(f"DELETE FROM {victims} WHERE {referenced}")  # noqa: S608
                    )

                if owed_count:
                    counts["sessions_retained_for_delivery"] = owed_count
                    counts.setdefault("skipped_by_reference", {})
                    await conn.execute(text(f"DELETE FROM {victims} WHERE owed = 1"))  # noqa: S608
                victim_count = (
                    await conn.execute(text(f"SELECT COUNT(*) FROM {victims}"))  # noqa: S608
                ).scalar_one()
                # A play reference and an outstanding event can protect the same root.
                if skipped := len(eligible) - victim_count:
                    counts["skipped_sessions"] = skipped
                if not victim_count:
                    raise _PreviewOnlyError(counts)

                branch_count = (
                    (
                        await conn.execute(
                            text(
                                "SELECT COUNT(*) AS n FROM branches "  # noqa: S608
                                f"WHERE session_id IN (SELECT id FROM {victims})"
                            )
                        )
                    )
                    .mappings()
                    .first()["n"]
                )

                # Collect the protected references before deleting their owners.
                refs_sql = _prune_lineage_refs_sql(db.dialect, f"SELECT id FROM {victims}")  # noqa: S608
                await conn.execute(text(f"DROP TABLE IF EXISTS {lineage}"))
                await conn.execute(text(f"CREATE TEMPORARY TABLE {lineage} AS {refs_sql}"))
                await conn.execute(text(f"DROP TABLE IF EXISTS {orphans}"))
                await conn.execute(
                    text(
                        f"CREATE TEMPORARY TABLE {orphans} "
                        "(id TEXT PRIMARY KEY, deferred INTEGER NOT NULL)"
                    )
                )
                await conn.execute(
                    text(
                        f"INSERT INTO {orphans} (id, deferred) "  # noqa: S608
                        f"SELECT id, deferred FROM {lineage} WHERE kind = 'progression'"
                    )
                )

                await conn.execute(text(f"DROP TABLE IF EXISTS {direct}"))
                await conn.execute(
                    text(
                        f"CREATE TEMPORARY TABLE {direct} "
                        "(id TEXT NOT NULL, deferred INTEGER NOT NULL, PRIMARY KEY (id, deferred))"
                    )
                )
                await conn.execute(
                    text(
                        f"INSERT INTO {direct} (id, deferred) "  # noqa: S608
                        f"SELECT id, deferred FROM {lineage} WHERE kind = 'message'"
                    )
                )
                await conn.execute(text(f"DROP TABLE {lineage}"))

                await conn.execute(
                    text(f"DELETE FROM sessions WHERE id IN (SELECT id FROM {victims})")  # noqa: S608
                )

                # Branches cascade with their session, so what is still
                # referenced now is what survives the prune. A progression a
                # survivor still points at is not an orphan, whoever else
                # pointed at it.
                await conn.execute(
                    text(
                        f"DELETE FROM {orphans} WHERE id IN ("  # noqa: S608
                        "  SELECT progression_id FROM sessions WHERE progression_id IS NOT NULL"
                        "  UNION"
                        "  SELECT progression_id FROM branches WHERE progression_id IS NOT NULL"
                        ")"
                    )
                )

                # Count the two non-array cohorts separately. Only rows without
                # surviving owners can have been deferred by this prune.
                deferred_count, survivor_count = (
                    await conn.execute(
                        text(
                            "SELECT COUNT(o.id), COUNT(*) - COUNT(o.id)"  # noqa: S608
                            f" FROM progressions p LEFT JOIN {orphans} o ON o.id = p.id"
                            f" WHERE {non_array}"
                        )
                    )
                ).one()
                if deferred_count:
                    counts["deferred_victim_progressions"] = deferred_count
                if survivor_count:
                    counts["non_array_survivor_progressions"] = survivor_count
                # An array progression is kept when its owner also points at a
                # non-array one, even when that non-array progression is shared
                # with a survivor and so is not counted above.
                deferred_arrays = (
                    await conn.execute(
                        text(
                            f"SELECT COUNT(*) FROM {orphans} o"  # noqa: S608
                            " JOIN progressions p ON p.id = o.id"
                            f" WHERE o.deferred = 1 AND CASE WHEN {non_array} THEN 0 ELSE 1 END = 1"
                        )
                    )
                ).scalar_one()
                if deferred_arrays:
                    counts["deferred_array_progressions"] = deferred_arrays

                # Subtract retained IDs as a set, in the same snapshot as the
                # DELETE. PostgreSQL can hash or sort the set without rescanning
                # surviving collections for each candidate.
                retained = _retained_message_ids_sql(
                    db.dialect,
                    excluded_progressions_sql=f"SELECT id FROM {orphans} WHERE deferred = 0",  # noqa: S608
                    deferred_direct_sql=f"SELECT id FROM {direct} WHERE deferred = 1",  # noqa: S608
                )
                deleted_messages = (
                    await conn.execute(
                        text(
                            "DELETE FROM messages WHERE id IN ("  # noqa: S608 -- fixed dialect fragments
                            "WITH candidate_messages(id) AS ("
                            f"  SELECT CAST(members.value AS TEXT) FROM {orphans} o"
                            "  JOIN progressions p ON p.id = o.id"
                            f"  CROSS JOIN {members} WHERE o.deferred = 0 AND members.value IS NOT NULL"
                            "  UNION ALL"
                            f"  SELECT id FROM {direct} WHERE deferred = 0"
                            f"), retained_messages(id) AS ({retained})"
                            "  SELECT id FROM candidate_messages EXCEPT SELECT id FROM retained_messages"
                            ")"
                        )
                    )
                ).rowcount

                await conn.execute(
                    text(
                        "DELETE FROM progressions "  # noqa: S608
                        f"WHERE id IN (SELECT id FROM {orphans} WHERE deferred = 0)"
                    )
                )
                await conn.execute(text(f"DROP TABLE {orphans}"))
                await conn.execute(text(f"DROP TABLE {direct}"))
                await conn.execute(text(f"DROP TABLE {victims}"))

                counts.update(
                    {
                        "sessions": victim_count,
                        "branches": branch_count,
                        "messages": deleted_messages,
                    }
                )
                if dry_run:
                    raise _PreviewOnlyError(counts)
        except _DeliveryReadError as exc:
            counts.update(
                skipped_sessions=exc.count,
                skipped_by_reference={},
                sessions_with_unverified_delivery=exc.count,
            )
        except _PreviewOnlyError as preview:
            return preview.counts

    return counts


# Which message bodies the reclaim replaces, written once so the operation and
# the recount below can't describe different populations. The already-reclaimed
# exclusion makes a second run of the same command a no-op rather than a
# marker rewrite reporting work it didn't do.
_NULL_CONTENT_TARGETS = (
    "FROM messages "
    "WHERE created_at < :cutoff "
    "  AND content IS NOT NULL "
    f"  AND json_extract(content, '$.{CONTENT_PRUNED_KEY}') IS NULL"
)


def _null_content_targets(roles: tuple[str, ...]) -> str:
    """The predicate, with the role filter appended when one was asked for."""
    if not roles:
        return _NULL_CONTENT_TARGETS
    placeholders = ",".join(f":role{i}" for i in range(len(roles)))
    return f"{_NULL_CONTENT_TARGETS} AND role IN ({placeholders})"


def _null_content_params(*, cutoff: float, roles: tuple[str, ...]) -> dict[str, Any]:
    params: dict[str, Any] = {"cutoff": cutoff}
    for i, role in enumerate(roles):
        params[f"role{i}"] = role
    return params


async def _null_content_candidates(
    *,
    older_than_days: int,
    roles: tuple[str, ...],
) -> dict[str, Any]:
    """Recount what the reclaim's own predicate still selects, and their size.
    Printed beside the result as a cross-check: after a real run must read
    zero, after a preview must match what the preview reported. Runs outside
    the operation's transaction deliberately — inside it, it would read the
    same uncommitted rows the operation just wrote and agree by construction.
    """
    import time as _time

    from sqlalchemy import text

    from lionhub.state.db import StateDB

    cutoff = _time.time() - (older_than_days * 86400)
    params = _null_content_params(cutoff=cutoff, roles=roles)
    where = _null_content_targets(roles)

    async with StateDB() as db:
        async with db._read() as conn:
            row = (
                (
                    await conn.execute(
                        text(  # noqa: S608
                            f"SELECT COUNT(*) AS n, "
                            f"COALESCE(SUM(LENGTH(content)), 0) AS b, "
                            f"MIN(created_at) AS oldest {where}"
                        ),
                        params,
                    )
                )
                .mappings()
                .first()
            )

    oldest = row["oldest"] if row else None
    return {
        "candidates": int(row["n"]) if row else 0,
        "bytes": int(row["b"]) if row else 0,
        # None rather than 0.0 when nothing is selected: no rows and rows
        # written this instant are different states, and only one of them means
        # the window has nothing to reach.
        "oldest_age_days": None if oldest is None else (_time.time() - oldest) / 86400.0,
    }


async def _null_content(
    *,
    older_than_days: int,
    roles: tuple[str, ...],
    dry_run: bool,
) -> dict[str, int]:
    """Replace old message bodies with a marker, keeping every row and reference.

    Exists because the prune can't reach these bytes: the prune selects
    sessions, the bytes live on messages, and a message some surviving
    progression still names is kept whatever its age. Only the body is
    dropped; a marker recording that a body was there and how large it was
    takes its place, so the row stays legible instead of reading as an empty
    turn.

    ``dry_run`` performs the update and rolls it back, so reported numbers are
    measurements, not estimates — a preview is therefore a WRITE taking the
    same lock for the same duration, not a quick read.
    """
    import time as _time

    from sqlalchemy import text

    from lionhub.state.db import StateDB

    now = _time.time()
    cutoff = now - (older_than_days * 86400)
    params = _null_content_params(cutoff=cutoff, roles=roles)
    where = _null_content_targets(roles)

    counts = {"messages": 0, "bytes_before": 0, "bytes_after": 0}

    async with StateDB() as db:
        try:
            async with db._tx() as conn:
                # Batch pinned to a scratch table before any write: both
                # measurements must be about the same rows, and the predicate
                # stops selecting them the moment the update lands. Also keeps
                # the after-size from re-including markers an earlier run left
                # behind, which the predicate excludes but a raw sum wouldn't.
                await conn.execute(text("DROP TABLE IF EXISTS null_content_batch"))
                await conn.execute(
                    text("CREATE TEMPORARY TABLE null_content_batch (id TEXT PRIMARY KEY)")
                )
                await conn.execute(
                    text(f"INSERT INTO null_content_batch (id) SELECT id {where}"),  # noqa: S608
                    params,
                )

                measured = (
                    (
                        await conn.execute(
                            text(
                                "SELECT COUNT(*) AS n, "
                                "COALESCE(SUM(LENGTH(content)), 0) AS b "
                                "FROM messages WHERE id IN (SELECT id FROM null_content_batch)"
                            )
                        )
                    )
                    .mappings()
                    .first()
                )
                target_count = int(measured["n"])
                bytes_before = int(measured["b"])

                # Marker built in SQL, not Python, so LENGTH(content) evaluates
                # against each row as it's overwritten -- original_bytes is the
                # row's OWN size, not a batch average recorded under a per-row
                # name. pruned_content_sql() takes no argument, so the
                # interpolated expression is a module constant; :at is bound.
                await conn.execute(
                    text(
                        f"UPDATE messages SET content = {pruned_content_sql()} "  # noqa: S608
                        "WHERE id IN (SELECT id FROM null_content_batch)"
                    ),
                    {"at": now},
                )

                # Read back inside the same transaction what the markers
                # actually occupy -- SQLite wrote them and is the only authority.
                bytes_after = int(
                    (
                        (
                            await conn.execute(
                                text(
                                    "SELECT COALESCE(SUM(LENGTH(content)), 0) AS b "
                                    "FROM messages "
                                    "WHERE id IN (SELECT id FROM null_content_batch)"
                                )
                            )
                        )
                        .mappings()
                        .first()
                    )["b"]
                )
                await conn.execute(text("DROP TABLE IF EXISTS null_content_batch"))

                counts = {
                    "messages": target_count,
                    "bytes_before": bytes_before,
                    "bytes_after": bytes_after,
                }
                if dry_run:
                    raise _PreviewOnlyError(counts)
        except _PreviewOnlyError as preview:
            return preview.counts

    return counts


async def _doctor(
    *,
    stale_hours: int,
    dry_run: bool,
    new_status: str = "aborted",
    victims_out: list[str] | None = None,
) -> dict[str, int]:
    """Sweep sessions stuck at status='running' older than stale_hours.

    *victims_out*, when given, receives the id of every session judged stuck, swept or (in a
    dry run) not.
    """
    import time as _time

    from lionhub.state.db import StateDB
    from lionhub.state.reasons import SessionReasons

    cutoff = _time.time() - (stale_hours * 3600)

    from sqlalchemy import text

    from lionhub.orchestration.job import pid_alive
    from lionhub.orchestration.kill import (
        NOT_JUDGEABLE_HERE,
        check_pid_identity,
        imported_degraded_process_is_live,
        read_pid_from_entity,
        unaddressable_pid_reason,
    )

    async with StateDB() as db:
        async with db._read() as conn:
            rows = (
                (
                    await conn.execute(
                        text(
                            "SELECT id, started_at, node_metadata, artifacts_path, source_kind "
                            "FROM sessions WHERE status = 'running'"
                        )
                    )
                )
                .mappings()
                .all()
            )
        total = len(rows)
        victims: list[str] = []
        skipped = 0
        for row in rows:
            started = row["started_at"]
            if started is not None and started >= cutoff:
                skipped += 1
                continue
            # Session age isn't process age: a branch picked up again keeps the
            # session's original start time while its process is new, so the
            # sweep checks the process itself before calling anything stuck.
            entity = dict(row)
            meta = entity.get("node_metadata")
            if isinstance(meta, str):
                try:
                    meta = json.loads(meta)
                except ValueError:
                    meta = None
            entity["node_metadata"] = meta if isinstance(meta, dict) else None
            if unaddressable_pid_reason(entity["node_metadata"] or {}) in NOT_JUDGEABLE_HERE:
                # Recorded on another machine or an unmanaged runtime — every check below
                # asks this host's process table about a pid that means something else here.
                skipped += 1
                continue
            pid = read_pid_from_entity(entity)
            if (
                pid is None
                and entity.get("source_kind") == "imported_fs"
                and imported_degraded_process_is_live(row["id"])
            ):
                skipped += 1
                continue
            if pid is not None and pid_alive(pid):
                # A live PID alone isn't proof — the OS can hand a dead session's number to an
                # unrelated process, so reuse the same identity check as the stale-kill sweep.
                raw_ct = (entity["node_metadata"] or {}).get("pid_create_time")
                try:
                    expected_create_time = float(raw_ct) if raw_ct is not None else None
                except (TypeError, ValueError):
                    expected_create_time = None
                verdict = check_pid_identity(
                    pid,
                    "lionagi",
                    expected_session_id=row["id"],
                    expected_create_time=expected_create_time,
                )
                # "unverifiable" means inspection failed, not that the process
                # is gone -- skip it rather than reap a row out from under a
                # live worker. "zombie" means the process exited and is only
                # waiting to be reaped, so that row belongs in the sweep.
                if verdict in ("ours", "unverifiable"):
                    skipped += 1
                    continue
            victims.append(row["id"])
        if victims_out is not None:
            victims_out.extend(victims)

        swept_count = 0
        if dry_run:
            swept_count = len(victims)
        else:
            # Per-row through the guarded write path (ADR-0035): update_status()
            # re-asserts the CAS and records a reason_code + audit row.
            for vid in victims:
                transitioned = await db.update_status(
                    "session",
                    vid,
                    new_status=new_status,
                    reason_code=SessionReasons.HEALTH_STALE_NO_HEARTBEAT,
                    reason_summary=f"doctor sweep: running longer than {stale_hours}h",
                    source="admin",
                    actor="doctor",
                    expected_statuses={"running"},
                    # ended_at and the phase clear ride one statement with the
                    # status, so a swept row cannot keep the live phase it had.
                    extra_fields={"ended_at": _time.time(), "current_phase": None},
                )
                if transitioned:
                    swept_count += 1

        return {"running": total, "swept": swept_count, "skipped": skipped}


def _recorded_process_state(meta: Any) -> tuple[str, str | None]:
    """Whether the process a session row recorded about itself has ended.

    ``("gone", None)`` when it has, otherwise ``("alive", why)`` or ``("unverifiable", why)``.
    A session records its own pid and that pid's start time, read from its own process in one
    call, and a pid is not reissued while its holder lives. So the recorded process has ended when
    nothing holds the pid, when only an unreaped exited process holds it, when it was recorded
    before this machine last booted, or, outside Linux, when the pid's holder started at another
    time. On Linux a start time read now can be anchored to a different boot epoch than the
    recorded one, so a disagreement there shows nothing.
    """
    import math

    import psutil

    from lionagi.ln._proc import process_create_time, start_time_matches
    from lionhub.orchestration.kill import _pid_addressability, unaddressable_pid_reason

    if not isinstance(meta, dict):
        return "unverifiable", "recorded no process"
    try:
        pid = int(meta["pid"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return "unverifiable", "recorded no process"
    if not 0 < pid < 2**31:
        return "unverifiable", "recorded no process"
    reason, _ = _pid_addressability(unaddressable_pid_reason(meta), pid, observational=True)
    if reason == "boot_mismatch":
        return "gone", None
    if reason is not None:
        return "unverifiable", f"pid {pid} cannot be judged from this host ({reason})"
    try:
        recorded = float(meta["pid_create_time"])
    except (KeyError, TypeError, ValueError, OverflowError):
        recorded = math.nan
    if not math.isfinite(recorded):
        return "unverifiable", f"pid {pid} was recorded with no start time"
    state, observed = process_create_time(pid)
    if state == "gone":
        return "gone", None
    if state != "found" or observed is None:
        return "unverifiable", f"pid {pid} could not be inspected"
    if start_time_matches(observed, recorded):
        return "alive", f"pid {pid} is still running"
    if getattr(psutil, "LINUX", False) is True:
        return "unverifiable", f"pid {pid} has a start time that cannot be compared reliably"
    return "gone", None


def _why_run_stays_running(rows: list[dict[str, Any]], ending: frozenset[str]) -> str | None:
    """Why a run whose run.json says running must stay so, or None when it may be settled."""
    from lionhub.state.db import SESSION_TERMINAL_STATUSES

    if not rows:
        return "no session in the store records this run"
    for row in rows:
        if row.get("status") not in SESSION_TERMINAL_STATUSES and row.get("id") not in ending:
            return f"session {row.get('id')} is still {row.get('status')!r}"
    for row in rows:
        meta = row.get("node_metadata")
        if isinstance(meta, str):
            try:
                meta = json.loads(meta)
            except ValueError:
                meta = None
        state, why = _recorded_process_state(meta)
        if state != "gone":
            return f"session {row.get('id')}: {why}"
    return None


def _settle_dead_run_manifest(path: Path, judged: dict[str, Any]) -> bool:
    """Write ``cancelled`` and ``ended_at`` on *path* if it still holds *judged*, under its lock.

    Invocations that share a run id share its run.json, and one that joins rewrites it. Read again
    under the run's manifest lock, a file that differs from the one judged is another record, and
    is left as it is. So is one whose lock cannot be taken or that cannot be read or written.
    """
    import time as _time

    from lionhub.orchestration.runs import _atomic_write_json, _run_manifest_lock

    try:
        with _run_manifest_lock(path.parent):
            current = json.loads(path.read_text())
            if current != judged:
                return False
            current["status"] = "cancelled"
            current["ended_at"] = _time.time()
            _atomic_write_json(path, current)
    except (OSError, ValueError):
        return False
    return True


async def _settle_run_manifests(
    *, stale_hours: int, dry_run: bool, ending: frozenset[str] = frozenset()
) -> dict[str, Any]:
    """Settle each run.json that a process which died left at ``running``.

    A run.json is settled, to ``cancelled`` with ``ended_at``, only when it was last written more
    than *stale_hours* ago (by its ``started_at`` and by the file's modification time), the store
    records at least one session for the run, every one of them has ended, and every process those
    sessions recorded, and any process the run.json itself records, is gone
    (`_recorded_process_state`). Any other run is left as it is and listed with the reason. The
    age threshold is what covers an invocation that joined the run id (``LIONAGI_RUN_ID``) and
    has recorded no process yet, in the store or on the run.json: joining rewrites the run.json
    with a new ``started_at``. *ending* names sessions a dry-run sweep would end, so the preview counts
    them as ended. Returns ``settled`` (would settle, in a dry run), ``recent`` and ``kept``, a
    list of ``(run_id, reason)``.
    """
    import time as _time

    from lionhub.orchestration import runs
    from lionhub.orchestration.kill import _run_manifest_path
    from lionhub.state.db import StateDB

    from ._state_runs import _finite_time, _read_manifest

    cutoff = _time.time() - stale_hours * 3600
    settled = 0
    recent = 0
    kept: list[tuple[str, str]] = []
    try:
        run_dirs = sorted(runs.RUNS_ROOT.iterdir())
    except FileNotFoundError:
        run_dirs = []
    async with StateDB() as db:
        for run_dir in run_dirs:
            run_id = run_dir.name
            try:
                path = _run_manifest_path(run_id)
            except (OSError, RuntimeError, ValueError):
                continue
            if path is None or not run_dir.is_dir():
                continue
            manifest = _read_manifest(run_dir, run_id)
            if manifest is None or manifest.get("status") != "running":
                continue
            try:
                written = path.stat().st_mtime
            except OSError:
                continue
            started = _finite_time(manifest.get("started_at"))
            if max(written, started if started is not None else written) >= cutoff:
                recent += 1
                continue
            reason = _why_run_stays_running(await db.get_sessions_for_run(run_id), ending)
            if reason is None and manifest.get("pid") is not None:
                # An invocation whose persistence setup failed records its own process on the
                # run.json it shares, and no session: that process has to be gone too.
                state, why = _recorded_process_state(manifest)
                if state != "gone":
                    reason = f"its run.json: {why}"
            if reason is None and not dry_run and not _settle_dead_run_manifest(path, manifest):
                reason = "its run.json changed, or could not be locked, read or written"
            if reason is None:
                settled += 1
            else:
                kept.append((run_id, reason))
    return {"settled": settled, "recent": recent, "kept": kept}


async def _import_runs() -> dict[str, int]:
    """Scan RUNS_ROOT and import every run with a run.json manifest."""
    from lionhub.state.db import StateDB

    counts = {"sessions": 0, "branches": 0, "messages": 0, "skipped": 0, "errors": 0}

    if not RUNS_ROOT.exists():
        print(f"runs directory not found: {RUNS_ROOT}")
        return counts

    run_dirs = [p for p in RUNS_ROOT.iterdir() if p.is_dir()]
    run_dirs.sort(key=lambda p: p.stat().st_mtime)

    print(f"scanning {len(run_dirs)} run directories in {RUNS_ROOT} ...")

    async with StateDB() as db:
        for run_dir in run_dirs:
            manifest_path = run_dir / "run.json"
            if not manifest_path.exists():
                continue

            try:
                manifest = json.loads(manifest_path.read_text())
            except Exception as exc:
                print(f"  [error] {run_dir.name}: failed to read run.json — {exc}")
                counts["errors"] += 1
                continue

            if not _manifest_run_id_matches(run_dir.name, manifest):
                print(
                    f"  [error] {run_dir.name!r}: manifest run_id "
                    f"{manifest['run_id']!r} does not match its directory"
                )
                counts["errors"] += 1
                continue
            run_id = run_dir.name

            existing = await db.get_session(run_id)
            if existing is not None:
                counts["skipped"] += 1
                continue

            try:
                session_count, branch_count, msg_count = await _import_one_run(
                    db, run_id, run_dir, manifest
                )
            except Exception as exc:
                print(f"  [error] {run_dir.name}: {exc}")
                counts["errors"] += 1
                continue

            if not session_count:
                counts["skipped"] += 1
                continue
            counts["sessions"] += session_count
            counts["branches"] += branch_count
            counts["messages"] += msg_count

    return counts


async def _import_teams() -> dict[str, int]:
    """Backfill ~/.lionagi/teams/*.json into the teams + team_messages tables."""
    from sqlalchemy import JSON, bindparam, text

    from lionhub.orchestration.team import read_team_json
    from lionhub.state.db import StateDB

    teams_dir = (RUNS_ROOT.parent / "teams").resolve()
    counts = {"teams": 0, "messages": 0, "skipped_teams": 0, "errors": 0}
    if not teams_dir.exists():
        return counts

    json_files = sorted(teams_dir.glob("*.json"))
    if not json_files:
        return counts

    async with StateDB() as db:
        for path in json_files:
            data = read_team_json(path)  # shared-flock read; None on torn/corrupt
            if data is None:
                counts["errors"] += 1
                continue
            team_id = data.get("id")
            if not team_id:
                counts["errors"] += 1
                continue

            async with db._read() as conn:
                existing = (
                    await conn.execute(
                        text("SELECT 1 FROM teams WHERE id = :id LIMIT 1"),
                        {"id": team_id},
                    )
                ).first()
            if existing is not None:
                counts["skipped_teams"] += 1
                continue

            members = data.get("members") or []
            created_at = _mtime_as_float(path)

            rows_to_insert: list[dict] = []
            msg_rows: list[dict] = []

            rows_to_insert.append(
                {
                    "id": team_id,
                    "name": data.get("name") or team_id,
                    "created_at": created_at,
                    "updated_at": created_at,
                    "member_count": len(members),
                    "members": members,
                    "status": "active",
                }
            )
            counts["teams"] += 1

            for msg in data.get("messages") or []:
                msg_id = msg.get("id") or short_id(12)
                to = msg.get("to") or []
                if isinstance(to, str):
                    recipient = to or "all"
                else:
                    recipient = "all" if to == ["*"] else ",".join(to) or "all"
                content = msg.get("content") or ""
                ts_raw = msg.get("timestamp")
                try:
                    created = coerce_created_at(ts_raw).timestamp()
                except (ValueError, TypeError, OverflowError, OSError):
                    created = created_at
                read_by = msg.get("read_by") or {}
                if isinstance(read_by, dict):
                    read_by_arr = sorted(read_by.keys())
                elif isinstance(read_by, list):
                    read_by_arr = list(read_by)
                else:
                    read_by_arr = []
                msg_rows.append(
                    {
                        "id": msg_id,
                        "team_id": team_id,
                        "created_at": created,
                        "sender": msg.get("from") or "_unknown",
                        "recipient": recipient,
                        "content": content,
                        "summary": (content[:200] + "…") if len(content) > 200 else None,
                        "read_by": read_by_arr,
                        "session_id": None,
                    }
                )
                counts["messages"] += 1

            # members and read_by are bound as JSON so the engine's serializer
            # encodes them; imported team files are outside data, and a
            # pre-serialized string would be handed to the driver unchecked.
            team_stmt = text(
                "INSERT INTO teams "
                "(id, name, created_at, updated_at, member_count, members, status) "
                "VALUES (:id, :name, :created_at, :updated_at, "
                ":member_count, :members, :status)"
            ).bindparams(bindparam("members", type_=JSON))
            msg_stmt = text(
                "INSERT INTO team_messages "
                "(id, team_id, created_at, sender, recipient, content, "
                "summary, read_by, session_id) "
                "VALUES (:id, :team_id, :created_at, :sender, :recipient, "
                ":content, :summary, :read_by, :session_id)"
            ).bindparams(bindparam("read_by", type_=JSON))

            async with db._tx() as conn:
                for row in rows_to_insert:
                    await conn.execute(team_stmt, row)
                for mrow in msg_rows:
                    await conn.execute(msg_stmt, mrow)

    return counts


def _non_negative_days(value: str) -> int:
    days = int(value)
    if days < 0:
        raise argparse.ArgumentTypeError(f"must be 0 or more days, not {days}")
    return days


def add_state_subparser(subparsers: argparse._SubParsersAction) -> None:
    state = subparsers.add_parser(
        "state",
        help="Inspect and maintain LionAGI state.",
        description="Manage the configured SQLite or PostgreSQL state store.",
    )
    state_sub = state.add_subparsers(dest="state_command", required=True)

    state_sub.add_parser(
        "migrate",
        help="Explicitly upgrade the configured state store.",
        description=(
            "Upgrade the configured SQLite or PostgreSQL state store to this version of LionAGI. "
            "Stop writers and close all handles before migrating an existing store."
        ),
    )

    version = state_sub.add_parser("version", help="Read the configured store's schema version.")
    version.add_argument(
        "--machine", action="store_true", help="Emit the versioned machine-readable result."
    )

    state_sub.add_parser(
        "report-old-names",
        help="List stored message class names lionagi 2.0.0 no longer loads.",
        description=(
            "Read the configured SQLite or PostgreSQL state store without changing it, and list "
            "each stored message class name the lionagi 2.0.0 mapping rewrites, the name it "
            "becomes and how many messages carry it. Convert exported files with "
            "'python -m lionagi.migration convert'."
        ),
    )

    consumers = state_sub.add_parser(
        "terminal-consumer",
        help="Inspect durable terminal notification consumers.",
        description="Inspect registered terminal consumers and their outstanding deliveries.",
    )
    consumer_sub = consumers.add_subparsers(dest="terminal_consumer_command", required=True)
    consumer_list = consumer_sub.add_parser(
        "list",
        help="List consumers and outstanding deliveries.",
        description="Show registered and retired consumers. Use --machine for JSON output.",
    )
    consumer_list.add_argument(
        "--machine", action="store_true", help="Emit the versioned machine-readable result."
    )

    # li state import
    state_sub.add_parser(
        "import",
        help="Import all runs from ~/.lionagi/runs/ into state.db.",
        description=(
            "Scan ~/.lionagi/runs/ for run directories with run.json manifests "
            "and load their sessions, branches, and messages into state.db. "
            "Already-imported sessions are skipped (idempotent)."
        ),
    )

    # li state import-teams
    state_sub.add_parser(
        "import-teams",
        help="Backfill team JSON files (~/.lionagi/teams/*.json) into state.db.",
        description=(
            "Scan ~/.lionagi/teams/*.json and INSERT each team + its messages "
            "into the `teams` and `team_messages` tables. Idempotent: "
            "existing rows (matched by team id) are left alone. Run once after "
            "upgrading; the runtime can keep using JSON until the dual-write "
            "path ships."
        ),
    )

    # li state ls
    ls = state_sub.add_parser(
        "ls",
        help="List sessions in state.db.",
        description="Print a table of sessions stored in state.db.",
    )
    ls.add_argument(
        "--limit",
        type=int,
        default=50,
        help="Maximum sessions to print, newest first (default 50).",
    )
    ls.add_argument(
        "--status",
        default=None,
        help=(
            "Show only sessions in this status: running, completed, failed or aborted. "
            "Omit to list every status."
        ),
    )

    # li state stats — no flags, and the machine surface takes none either, so
    # its projected schema stays empty and the two cannot describe different
    # commands.
    state_sub.add_parser(
        "stats",
        help="Print DB/WAL size, row counts, message role/age breakdown, and lifecycle health.",
        description=(
            "Report state.db + state.db-wal sizes, per-table row counts, "
            "messages broken down by role and by age, session status "
            "distribution, and SQLite PRAGMAs (journal_mode, "
            "wal_autocheckpoint, busy_timeout). Use to spot growth and "
            "lock contention, and to check before pruning whether the "
            "keep-window can reach anything at all."
        ),
    )

    # li state checkpoint
    cp = state_sub.add_parser(
        "checkpoint",
        help="Force a WAL checkpoint (frees disk if no readers active).",
        description=(
            "Run PRAGMA wal_checkpoint(TRUNCATE|PASSIVE|RESTART|FULL). "
            "Default is TRUNCATE — most aggressive, frees the WAL file if "
            "no readers are active."
        ),
    )
    cp.add_argument(
        "--mode",
        default="TRUNCATE",
        choices=["PASSIVE", "FULL", "RESTART", "TRUNCATE"],
        help=(
            "How hard to push the WAL back into the database. TRUNCATE (default) frees the WAL "
            "file outright but needs no active readers; PASSIVE, FULL and RESTART give up "
            "completeness to avoid blocking. No run data is lost in any mode."
        ),
    )

    # li state vacuum
    state_sub.add_parser(
        "vacuum",
        help="Rebuild the DB file to reclaim free pages.",
        description=(
            "Run VACUUM — rebuilds the entire DB file, reclaiming pages "
            "freed by previous deletes. Holds an exclusive lock for the "
            "duration. Run after `li state prune`."
        ),
    )

    # li state prune
    prune = state_sub.add_parser(
        "prune",
        help="Delete old sessions (and their branches/messages).",
        description=(
            "Delete sessions older than --keep-days (default 30), keeping "
            "the most recent --keep-n (default 100). Foreign key cascades "
            "drop branches; messages are dropped if no other session "
            "references them via progression. Sessions referenced by retained "
            "records are skipped and reported by table. Use --dry-run to preview.\n\n"
            "SESSIONS ARE THE AXIS, AND MESSAGES HOLD THE BYTES. A message a "
            "surviving progression still names is kept whatever its age, so a "
            "run can delete thousands of sessions and free no message rows. "
            "Read the message counts, not the session count, to judge whether "
            "this reclaimed space; `li state stats` shows both distributions.\n\n"
            "--dry-run is not a read. It runs the real deletes and rolls the "
            "transaction back, which is what makes its counts exact rather "
            "than estimated, and which means it takes the same write lock for "
            "the same duration as the real thing."
        ),
    )
    prune.add_argument(
        "--keep-days",
        type=int,
        default=30,
        help="Keep sessions updated within the last N days (default 30).",
    )
    prune.add_argument(
        "--keep-n",
        type=int,
        default=100,
        help="Always keep the N most recent sessions (default 100).",
    )
    prune.add_argument(
        "--dry-run",
        action="store_true",
        help="Print what WOULD be deleted, but don't actually delete.",
    )

    # li state null-content — reclaim message bodies the prune cannot reach
    nullc = state_sub.add_parser(
        "null-content",
        help="Replace old message bodies with a marker, keeping the rows.",
        description=(
            "Reclaim the space held by message bodies older than --older-than "
            "days, keeping every row, id, role, timestamp and progression "
            "reference. THIS IS WHERE THE BYTES ARE, and prune cannot reach "
            "them: prune selects SESSIONS, and a message any surviving "
            "progression still names is kept whatever its age. A store can "
            "therefore be almost entirely message content, have every message "
            "inside a keep-window, and give a prune nothing to delete.\n\n"
            "A reclaimed body is not emptied. It is replaced with a marker "
            "recording that a body was there and how large it was, so it stays "
            "distinguishable from a turn that genuinely produced nothing. "
            "Reclaiming is not reversible: the text is gone.\n\n"
            "The file does not shrink. Freed pages return to the database's own "
            "free list and the bytes on disk stay where they are until "
            "`li state vacuum` rebuilds the file.\n\n"
            "--dry-run is not a read. It performs the update and rolls it back, "
            "so its numbers measure the operation instead of estimating it, and "
            "it takes the same write lock for the same duration."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    nullc.add_argument(
        "--older-than",
        type=int,
        required=True,
        metavar="DAYS",
        help=(
            "Reclaim bodies older than N days. Required and deliberately has no "
            "default: there is no age that is safe to assume for an "
            "irreversible operation."
        ),
    )
    nullc.add_argument(
        "--role",
        action="append",
        default=None,
        metavar="ROLE",
        help=(
            "Limit to messages with this role; repeatable. Omitted means every "
            "role. Check `li state stats` first — the roles are not evenly "
            "sized, and one of them usually holds most of the bytes."
        ),
    )
    nullc.add_argument(
        "--dry-run",
        action="store_true",
        help="Perform the reclaim and roll it back, reporting what it measured.",
    )

    # li state runs — run directories under RUNS_ROOT, which no other verb removes
    runs = state_sub.add_parser(
        "runs",
        help="List run directories by age and remove a finished one.",
        description=(
            "A run's directory holds its manifest, checkpoint and artifacts, and for a "
            "written graph every scope's workspace. `li state prune` removes store rows only; "
            "these commands work on the directories and never touch the store."
        ),
    )
    runs_sub = runs.add_subparsers(dest="runs_command", required=True)
    runs_list = runs_sub.add_parser(
        "list",
        help="List run directories, with status, age and size.",
        description=(
            "Scan the runs directory and print, after a line saying how many run directories "
            "were scanned and how many passed the bound, each run's status, where that status "
            "was read (the store, the run's run.json, or both when the store's sessions have "
            "ended and the run.json has not), its age and its size. Age is "
            "measured from the recorded end, or from the directory's modification time when "
            "no end is recorded, and says which. Nothing is removed."
        ),
    )
    runs_list.add_argument(
        "--older-than",
        type=_non_negative_days,
        default=None,
        metavar="DAYS",
        help="List only runs older than N days. Omit to list every run.",
    )
    runs_remove = runs_sub.add_parser(
        "remove",
        help="Remove one finished run's directory.",
        description=(
            "Remove the directory of the run with exactly this id. Refused, with nothing "
            "removed, when the id is not a real directory under the runs directory, when the "
            "run has not finished (every session the store records for it must have ended, "
            "and a status its run.json records must be an end too; with no session there, "
            "its run.json must record an end; with neither, it is refused as unknown), or "
            "when its execution lease is held. Store rows stay.\n\n"
            "Only flow runs and resumes take the execution lease, so for any other run the "
            "recorded status is the only guard. A run whose process died leaves its run.json "
            "at a live status, and such a run is refused until `li state doctor` settles it."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    runs_remove.add_argument(
        "run_id", metavar="RUN_ID", help="The run's full id; a prefix is refused."
    )

    # li state doctor — sweep stale 'running' sessions
    doctor = state_sub.add_parser(
        "doctor",
        help="Sweep sessions and run.json files stuck at 'running' after a crash.",
        description=(
            "A SIGKILL or unclean exit between session-open and teardown "
            "leaves the session row at status='running' forever. This "
            "command resets such rows (older than --stale-hours, default "
            "24) to --new-status (default 'aborted'). Conservative: a "
            "session is swept only if its started_at is older than the "
            "threshold AND its recorded process is not running, so an "
            "actively-running CLI process is left alone even when the "
            "session it resumed started long ago. "
            "It then settles run.json files left at 'running': one written more than "
            "--stale-hours ago is marked 'cancelled' when the store records at least one "
            "session for its run, every one of them has ended, and every process those "
            "sessions recorded, and any the run.json itself records (its pid and start time), "
            "is gone. A run with a session still "
            "open, a recorded process that is alive or cannot be checked, or no session in the "
            "store is left as it is, and printed with the reason. The age threshold is what "
            "covers an invocation that joined the run id and has not written its session yet, "
            "since joining rewrites the run.json. Use --dry-run first."
        ),
    )
    doctor.add_argument(
        "--stale-hours",
        type=int,
        default=24,
        help="Threshold in hours since started_at (default 24).",
    )
    doctor.add_argument(
        "--new-status",
        default="aborted",
        choices=["aborted", "failed"],
        help="Status to assign swept sessions (default 'aborted').",
    )
    doctor.add_argument(
        "--dry-run",
        action="store_true",
        help="Print what WOULD be swept and settled, but write nothing.",
    )


@auto_register(area="state", cli=CliDeclaration(seed="state", parser_factory=add_state_subparser))
def run_state(args: argparse.Namespace) -> int:
    from lionagi.ln.concurrency import run_async

    if args.state_command == "migrate":
        from lionagi._feature_errors import MissingFeatureError
        from lionhub.orchestration.console import log_error
        from lionhub.state.engine import mask_credentials

        try:
            result = run_async(_migrate())
        except (ModuleNotFoundError, MissingFeatureError):
            raise
        except Exception as exc:  # noqa: BLE001 -- report store errors without their traceback
            log_error(f"error migrating state store: {mask_credentials(str(exc))}")
            return 1
        print(result)
        return 0

    if args.state_command == "version":
        from lionhub.orchestration.console import log_error

        from .machine import MachineError

        try:
            result = _state_version([])
        except MachineError as exc:
            log_error(str(exc))
            return 1
        target, recorded = result["target_version"], result["recorded_version"]
        if recorded is None:
            print(f"State store is {result['status']}. This build uses schema version {target}.")
        else:
            status = result["status"].replace("_", " ")
            print(
                f"State store schema version {recorded} ({status}). This build uses version {target}."
            )
        return 0

    if args.state_command == "report-old-names":
        return _report_old_names()

    if args.state_command == "terminal-consumer":
        from lionhub.orchestration.console import log_error
        from lionhub.state.lifecycle.consumer_inspection import ConsumerInspectionBackendError

        try:
            result = run_async(_terminal_consumer_list_data())
        except ConsumerInspectionBackendError as exc:
            log_error(str(exc))
            return 1
        if not result["consumers"]["available"]:
            log_error(result["consumers"]["detail"] or "Terminal consumer inspection unavailable.")
            return 1
        print("name\tregistered_at\tretired_at\towed")
        for row in result["consumers"]["value"]:
            retired_at = row["retired_at"] if row["retired_at"] is not None else "-"
            print(f"{row['name']}\t{row['registered_at']}\t{retired_at}\t{row['owed']}")
        return 0

    if args.state_command == "import":
        counts = run_async(_import_runs())
        print(
            f"\nimported {counts['sessions']} session(s), "
            f"{counts['branches']} branch(es), "
            f"{counts['messages']} message(s) "
            f"[skipped={counts['skipped']}, errors={counts['errors']}]"
        )
        return 0 if counts["errors"] == 0 else 1

    if args.state_command == "import-teams":
        counts = run_async(_import_teams())
        print(
            f"\nimported {counts['teams']} team(s), "
            f"{counts['messages']} team message(s) "
            f"[skipped_teams={counts['skipped_teams']}, errors={counts['errors']}]"
        )
        return 0 if counts["errors"] == 0 else 1

    if args.state_command == "ls":
        run_async(
            _list_sessions(
                limit=args.limit,
                status=args.status,
            )
        )
        return 0

    if args.state_command == "stats":
        run_async(_print_stats())
        return 0

    if args.state_command == "checkpoint":
        freed = run_async(_checkpoint(args.mode))
        print(f"checkpoint({args.mode}) → {freed}")
        return 0

    if args.state_command == "vacuum":
        run_async(_vacuum())
        print("vacuum complete")
        return 0

    if args.state_command == "prune":
        result = run_async(
            _prune(
                keep_days=args.keep_days,
                keep_n=args.keep_n,
                dry_run=args.dry_run,
            )
        )
        prefix = "(dry-run) would delete" if args.dry_run else "deleted"
        print(
            f"{prefix} {result['sessions']} session(s), "
            f"{result['branches']} branch(es), "
            f"{result['messages']} orphan message(s)"
        )
        if result.get("skipped_sessions"):
            print(f"  skipped {result['skipped_sessions']} session(s):")
            for table, count in result["skipped_by_reference"].items():
                print(f"    {table}: {count}")
            if held := result.get("sessions_retained_for_delivery"):
                print(f"    {held} session(s) with owed terminal deliveries")
            if unknown := result.get("sessions_with_unverified_delivery"):
                print(f"    {unknown} session(s) with unreadable terminal delivery state")
        kept = result.get("deferred_victim_progressions", 0)
        kept_arrays = result.get("deferred_array_progressions", 0)
        verb, owners = ("would keep", "selected") if args.dry_run else ("kept", "deleted")
        if kept:
            print(f"  {verb} {kept} non-array progression(s) from {owners} sessions")
        if kept_arrays:
            print(
                f"  {verb} {kept_arrays} array progression(s) from {owners} sessions "
                "that also point at a non-array progression"
            )
        if kept or kept_arrays:
            print(
                "  later session prunes leave the orphaned progressions and their messages in place"
            )
        if retained := result.get("non_array_survivor_progressions"):
            print(f"  retained {retained} other non-array progression(s)")
        # Recomputed after the fact, never carried out of the prune's own
        # transaction: a count the prune produced cannot contradict the prune.
        check = run_async(_prune_candidates(keep_days=args.keep_days, keep_n=args.keep_n))
        expected = result.get("skipped_sessions", 0)
        if args.dry_run:
            expected += result["sessions"]
        print(
            f"  still selected by --keep-days {args.keep_days} --keep-n {args.keep_n}: "
            f"{check['candidates']} (expected {expected})"
        )
        age = check["oldest_session_age_days"]
        if age is None:
            print("  oldest session: (none)")
        else:
            print(f"  oldest session: {age:.1f}d")
            # Gated on the operation's own count, not age alone: the same
            # age-vs-window comparison means "window reaches nothing" before a
            # prune but "it worked, every survivor is in-window" after one.
            # Ungated, it would print "this reclaimed nothing" beneath "deleted
            # 2000 session(s)" and suggest lowering the window when nothing was
            # wrong.
            if result["sessions"] == 0 and age < args.keep_days:
                print(
                    f"  NOTHING IS OLDER THAN --keep-days {args.keep_days}, so this "
                    "selected nothing and no smaller change to the data would have "
                    "helped. Lower the window or prune on a different axis."
                )
        return 0

    if args.state_command == "null-content":
        roles = tuple(args.role or ())
        result = run_async(
            _null_content(
                older_than_days=args.older_than,
                roles=roles,
                dry_run=args.dry_run,
            )
        )
        prefix = "(dry-run) would reclaim" if args.dry_run else "reclaimed"
        scope = f"role(s) {', '.join(roles)}" if roles else "every role"
        freed = result["bytes_before"] - result["bytes_after"]
        print(
            f"{prefix} {result['messages']} message body(ies) older than "
            f"{args.older_than}d, {scope}"
        )
        print(
            f"  content size: {_format_bytes(result['bytes_before'])} → "
            f"{_format_bytes(result['bytes_after'])} "
            f"(freed {_format_bytes(freed)} inside the DB)"
        )
        # Recomputed from the same predicate, outside the operation's
        # transaction. A real run has to leave nothing selected; a preview has
        # to leave exactly what it reported. Until this line existed the success
        # line was a number with nothing to contradict it.
        check = run_async(_null_content_candidates(older_than_days=args.older_than, roles=roles))
        expected = result["messages"] if args.dry_run else 0
        print(
            f"  still selected by --older-than {args.older_than}: "
            f"{check['candidates']} (expected {expected})"
        )
        if check["oldest_age_days"] is not None:
            print(f"  oldest still selected: {check['oldest_age_days']:.1f}d")
        print("  the file does not shrink until `li state vacuum`")
        return 0

    if args.state_command == "runs":
        from ._state_runs import run_runs_command

        return run_runs_command(args)

    if args.state_command == "doctor":
        # A dry run ends nothing, so the run.json pass is told which sessions the sweep would
        # end; after a real sweep the store says so itself.
        would_end: list[str] = []
        result = run_async(
            _doctor(
                stale_hours=args.stale_hours,
                dry_run=args.dry_run,
                new_status=args.new_status,
                victims_out=would_end if args.dry_run else None,
            )
        )
        prefix = "(dry-run) would sweep" if args.dry_run else "swept"
        print(
            f"running={result['running']}, "
            f"{prefix}={result['swept']} → {args.new_status}, "
            f"skipped_recent={result['skipped']} "
            f"(threshold: {args.stale_hours}h)"
        )
        manifests = run_async(
            _settle_run_manifests(
                stale_hours=args.stale_hours,
                dry_run=args.dry_run,
                ending=frozenset(would_end),
            )
        )
        prefix = "(dry-run) would settle" if args.dry_run else "settled"
        print(
            f"run.json: {prefix}={manifests['settled']} → cancelled, "
            f"left_running={len(manifests['kept'])}, "
            f"skipped_recent={manifests['recent']} "
            f"(threshold: {args.stale_hours}h)"
        )
        for run_id, reason in manifests["kept"]:
            print(f"  run {run_id} left running: {reason}")
        return 0

    return 1


async def _machine_ls_data(*, limit: int, status: str | None) -> dict[str, Any]:
    from .machine import available, readonly_state_db

    result: dict[str, Any] = {"filters": {"status": status}, "limit": limit}
    async with readonly_state_db() as (db, why):
        if db is None:
            result["sessions"] = why
            return result
        rows = await _collect_sessions(db, limit=limit, status=status)
    result["sessions"] = available(rows)
    return result


async def _machine_stats_data() -> dict[str, Any]:
    from .machine import available, readonly_state_db

    sizes = _db_sizes()
    result: dict[str, Any] = {"database": sizes}
    async with readonly_state_db() as (db, why):
        if db is None:
            absent = why
            result["row_counts"] = absent
            result["sessions_by_status"] = absent
            result["messages_by_role"] = absent
            result["messages_by_age"] = absent
            result["oldest_message_age_days"] = absent
            result["journal_mode"] = absent
            return result
        collected = await _collect_stats(db)
    result["row_counts"] = available(collected["row_counts"])
    result["sessions_by_status"] = available(collected["sessions_by_status"])
    # Carried here for the same reason _STATS_TABLES is named once: a machine
    # caller and the printout must not come to describe different databases.
    result["messages_by_role"] = available(collected["messages_by_role"])
    result["messages_by_age"] = available(collected["messages_by_age"])
    result["oldest_message_age_days"] = available(collected["oldest_message_age_days"])
    # Only the one pragma that describes the database rather than the connection
    # that asked. busy_timeout, synchronous and the rest are settings of whichever
    # connection reads them, so reporting them here would hand a caller this
    # reader's configuration under a name that reads like the store's.
    result["journal_mode"] = available(collected["pragmas"]["journal_mode"])
    return result


async def _terminal_consumer_list_data() -> dict[str, Any]:
    from dataclasses import asdict

    from lionhub.state.db import StateDB, read_only_open_supported
    from lionhub.state.lifecycle.consumer_inspection import (
        ConsumerInspectionBackendError,
        list_consumers,
    )

    from .machine import available, readonly_state_db

    # The shared machine helper can fall back to a writable open on backends
    # without read-only support. Inspection must never migrate or create a store.
    if not read_only_open_supported():
        # Constructing the handle identifies the backend without opening a connection.
        raise ConsumerInspectionBackendError(StateDB().dialect)
    async with readonly_state_db() as (db, why):
        if db is None:
            return {"consumers": why}
        return {"consumers": available([asdict(row) for row in await list_consumers(db)])}


def _machine_terminal_consumer(argv: list[str]) -> dict[str, Any]:
    from lionagi.ln.concurrency import run_async
    from lionhub.state.lifecycle.consumer_inspection import ConsumerInspectionBackendError

    from .machine import MachineError

    if argv != ["list"]:
        raise MachineError("invalid_input", "li state terminal-consumer requires list")
    try:
        return run_async(_terminal_consumer_list_data())
    except ConsumerInspectionBackendError as exc:
        raise MachineError("unavailable", str(exc)) from exc


def _machine_ls(argv: list[str]) -> dict[str, Any]:
    from lionagi.ln.concurrency import run_async

    from .machine import MachineError, machine_parser, parse_machine_argv

    parser = machine_parser("li state ls")
    parser.add_argument("--limit", type=int, default=50, help=argparse.SUPPRESS)
    parser.add_argument("--status", default=None, help=argparse.SUPPRESS)
    args = parse_machine_argv(parser, argv)
    if args.limit < 1:
        raise MachineError("invalid_input", "--limit must be at least 1")
    return run_async(_machine_ls_data(limit=args.limit, status=args.status))


def _machine_stats(argv: list[str]) -> dict[str, Any]:
    from lionagi.ln.concurrency import run_async

    from .machine import MachineError

    if argv:
        raise MachineError("invalid_input", f"li state stats takes no arguments: {' '.join(argv)}")
    return run_async(_machine_stats_data())


def machine_result(argv: list[str]) -> dict[str, Any]:
    """`li state <sub> --machine`.

    `migrate` is not among the subcommands routed here and is not reachable from
    the MCP surface at all; it rewrites the store every other reader reports on.
    """
    from .machine import machine_subcommand

    return machine_subcommand(
        "state",
        argv,
        {
            "ls": _machine_ls,
            "stats": _machine_stats,
            "version": _state_version,
            "terminal-consumer": _machine_terminal_consumer,
        },
        without_seam={
            "import": "it loads run directories into the store, which is a write",
            "import-teams": "it loads team files into the store, which is a write",
            "checkpoint": "it checkpoints the write-ahead log",
            "vacuum": "it rebuilds the database file",
            "prune": "it deletes rows",
            "null-content": "it destroys message bodies, which is an irreversible write",
            "doctor": "it sweeps stale rows to a new status, which is a write",
            "runs": "it prints a listing for a person, and its remove deletes run files",
        },
    )
