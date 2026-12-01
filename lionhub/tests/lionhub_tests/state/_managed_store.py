# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Build a native-schema test store with an additional managed lineage and per-run owners."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest_asyncio

from lionhub.state.compat import CompatibilityProfile, OwnerRule, TableWrites, read_closure
from lionhub.state.db import StateDB

OWNER = "owner_principal_id"
_OWNED = (
    "sessions",
    "branches",
    "progressions",
    "messages",
    "status_transitions",
    "invocations",
    "session_signals",
    "admin_events",
)
_TABLES = (*_OWNED, "message_types", "principals")

_INSERTS = {
    "progressions": {"id", "created_at", "collection", OWNER},
    "sessions": {
        "id",
        "cc_session_id",
        "run_id",
        "created_at",
        "node_metadata",
        "name",
        "user",
        "progression_id",
        "first_msg_id",
        "last_msg_id",
        "updated_at",
        "playbook_name",
        "agent_name",
        "invocation_kind",
        "show_topic",
        "show_play_name",
        "artifacts_path",
        "artifact_contract_json",
        "artifact_verification_json",
        "source_kind",
        "status",
        "started_at",
        "ended_at",
        "ended_at_is_approximate",
        "last_message_at",
        "invocation_id",
        "model",
        "provider",
        "effort",
        "agent_hash",
        "project",
        "project_source",
        "duration_ms",
        OWNER,
    },
    "branches": {
        "id",
        "created_at",
        "node_metadata",
        "user",
        "name",
        "session_id",
        "progression_id",
        "system_msg_id",
        "model",
        "provider",
        "agent_name",
        OWNER,
    },
    "messages": {
        "id",
        "created_at",
        "node_metadata",
        "content",
        "embedding",
        "sender",
        "recipient",
        "channel",
        "role",
        "lion_class",
        OWNER,
    },
    "message_types": {"lion_class"},
    "status_transitions": {
        "id",
        "entity_type",
        "entity_id",
        "previous_status",
        "status",
        "reason_code",
        "reason_summary",
        "evidence_refs",
        "source",
        "actor",
        "created_at",
        "metadata",
        OWNER,
    },
    "session_signals": {"id", "session_id", "seq", "kind", "op_id", "ts", "payload", OWNER},
    "admin_events": {"id", "created_at", "action", "target_id", "details", "actor", OWNER},
}
_UPDATES = {
    "sessions": {
        "status",
        "status_reason_code",
        "status_reason_summary",
        "status_evidence_refs",
        "last_message_at",
        "updated_at",
        "first_msg_id",
        "last_msg_id",
        "node_metadata",
        "artifact_verification_json",
        "ended_at",
        "ended_at_is_approximate",
        "duration_ms",
    },
    "progressions": {"collection"},
    "branches": {"system_msg_id"},
    "messages": {
        "node_metadata",
        "content",
        "embedding",
        "sender",
        "recipient",
        "channel",
        "role",
        "lion_class",
    },
    "invocations": {"session_count", "updated_at"},
}
_OPERATIONS = {
    "create_progression",
    "create_session",
    "create_branch",
    "insert_message",
    "persist_live_message",
    "insert_session_signal",
    "update_session",
    "update_artifact_verification",
    "merge_session_node_metadata",
    "update_status",
}


_OWNER_COLUMN = "TEXT NOT NULL DEFAULT 'principal:default'"


async def _managed_store(
    path: Path, owner_sql: str = _OWNER_COLUMN, owner_name: str = OWNER
) -> Path:
    native = StateDB(path)
    await native.open()
    await native.close()
    return _manage(path, owner_sql, owner_name)


def _manage(path: Path, owner_sql: str = _OWNER_COLUMN, owner_name: str = OWNER) -> Path:
    # The managing application's own columns, principals and version, and the lineage row it writes
    # when it creates the store (ADR-0128 D7). The store was built by a native open, which wrote
    # lionagi's own row; the manager's row replaces it.
    with closing(sqlite3.connect(path)) as conn:
        for table in _OWNED:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {owner_name} {owner_sql}")
        conn.executescript(
            """
            CREATE TABLE principals (id TEXT PRIMARY KEY, kind TEXT NOT NULL);
            INSERT INTO principals VALUES
                ('principal:a', 'human'), ('principal:b', 'human'), ('principal:default', 'human');
            UPDATE schema_meta SET value = '900' WHERE key = 'version';
            INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('lineage', 'manager');
            """
        )
        conn.commit()
    return path


def _columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [row[1] for row in conn.execute(f'PRAGMA table_xinfo("{table}")')]


def _profile(store: Path, inserts: dict | None = None, **changes) -> CompatibilityProfile:
    inserts = _INSERTS if inserts is None else inserts
    with closing(sqlite3.connect(store)) as conn:
        closure = read_closure(conn, _TABLES)
        writes = {}
        for table in set(inserts) | set(_UPDATES):
            insert = inserts.get(table, set())
            unwritten = (
                {c: "left to the store's default" for c in _columns(conn, table) if c not in insert}
                if insert
                else {}
            )
            writes[table] = TableWrites(
                insert=insert, update=_UPDATES.get(table, set()), unwritten=unwritten
            )
    fields = {
        "name": "owned",
        "version": 1,
        "closure": closure,
        "writes": writes,
        "operations": _OPERATIONS,
        "owner": OwnerRule(column=OWNER, principals="principals"),
    }
    fields.update(changes)
    return CompatibilityProfile(**fields)


def _rows(store: Path, sql: str, params: tuple = ()) -> list:
    with closing(sqlite3.connect(store)) as conn:
        return conn.execute(sql, params).fetchall()


def _execute(store: Path, sql: str, params: tuple = ()) -> None:
    with closing(sqlite3.connect(store)) as conn:
        conn.execute(sql, params)
        conn.commit()


def _session(session_id: str = "s1", **fields) -> dict:
    return {"id": session_id, "progression_id": "sp", "status": "running", **fields}


def _system_message(message_id: str = "m-sys", content: str = "you are a test") -> dict:
    return {
        "id": message_id,
        "created_at": 1.0,
        "content": {"text": content},
        "role": "system",
        "node_metadata": {"lion_class": "System"},
    }


async def _setup_run(db: StateDB) -> None:
    """The writes a fresh agent run's setup makes, in its order."""
    await db.create_progression("sp")
    await db.create_progression("bp")
    await db.create_session(_session())
    await db.insert_message(_system_message())
    await db.create_branch(
        {"id": "b1", "session_id": "s1", "progression_id": "bp", "system_msg_id": "m-sys"}
    )


def _live_message(message_id: str = "m1", content: str = "hello", role: str = "user") -> dict:
    return {
        "id": message_id,
        "created_at": 2.0,
        "content": {"text": content},
        "role": role,
        "node_metadata": {"lion_class": "Instruction"},
    }


@pytest_asyncio.fixture
async def store(tmp_path: Path) -> Path:
    return await _managed_store(tmp_path / "managed.db")


@pytest_asyncio.fixture
async def db(store: Path):
    async with StateDB(store, compatibility=_profile(store), owner="principal:a") as handle:
        yield handle


@pytest_asyncio.fixture(params=["native", "managed"])
async def progression_db(tmp_path, request):
    if request.param == "native":
        db = StateDB(tmp_path / "state.db")
    else:
        path = await _managed_store(tmp_path / "managed.db")
        db = StateDB(path, compatibility=_profile(path), owner="principal:a")
    async with db:
        assert (db.compatibility is not None) is (request.param == "managed")
        yield db
