# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Engine preset identity across both SQLite creation paths and historical layouts."""

import asyncio
import re
import sqlite3
from contextlib import closing

import pytest
from sqlalchemy import CheckConstraint, MetaData
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.schema import CreateTable

from lionhub.state.db import _SCHEMA_PATH, SchemaMigrationRequiredError, StateDB
from lionhub.state.schema_meta import engine_defs

_INSERT = "INSERT INTO engine_defs (id,name,kind,created_at,updated_at) VALUES (?,?,?,0,0)"
_STAMP = "SELECT value FROM schema_meta WHERE key='version'"


def test_preset_identity_check_is_sqlite_only_after_metadata_copy():
    scoped = engine_defs.to_metadata(MetaData(), schema="first_scope")
    copied = scoped.to_metadata(MetaData(), schema="second_scope")
    for table in (engine_defs, scoped, copied):
        sqlite_ddl = str(CreateTable(table).compile(dialect=sqlite.dialect()))
        pg_ddl = str(CreateTable(table).compile(dialect=postgresql.dialect()))
        assert "ck_engine_defs_text_identity" in sqlite_ddl
        assert "typeof(id) = 'text' AND typeof(kind) = 'text'" in sqlite_ddl
        assert "ck_engine_defs_text_identity" not in pg_ddl
        assert "typeof(" not in pg_ddl


def _declaration(source, *, legacy):
    if source == "snapshot":
        ddl = re.search(
            r"CREATE TABLE IF NOT EXISTS engine_defs\s*\(.*?\);", _SCHEMA_PATH.read_text(), re.S
        ).group()
        if legacy:
            ddl = re.sub(r"(\bid\s+TEXT\s+)NOT NULL (PRIMARY KEY)", r"\1\2", ddl)
            ddl = re.sub(r",\n\s*CONSTRAINT ck_engine_defs_text_identity CHECK[^\n]+", "", ddl)
        return ddl
    table = engine_defs.to_metadata(MetaData())
    if legacy:
        for constraint in tuple(table.constraints):
            if (
                isinstance(constraint, CheckConstraint)
                and constraint.name == "ck_engine_defs_text_identity"
            ):
                table.constraints.remove(constraint)
    return str(CreateTable(table).compile(dialect=sqlite.dialect()))


def _assert_enforced(conn):
    nullable = {r[1]: r[3] for r in conn.execute("PRAGMA table_info(engine_defs)")}
    assert nullable["id"] == nullable["kind"] == 1
    for index, (identity, kind) in enumerate(
        ((None, "research"), (b"\xffid", "research"), ("text", b"\xffkind"))
    ):
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(_INSERT, (identity, f"rejected-{index}", kind))
    conn.execute(_INSERT, ("updatable", "updatable", "research"))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE engine_defs SET kind=? WHERE id='updatable'", (b"\xffkind",))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE engine_defs SET id=? WHERE id='updatable'", (b"\xffid",))


@pytest.mark.parametrize("source", ["snapshot", "metadata"])
def test_fresh_sqlite_preset_identity(source):
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.execute(_declaration(source, legacy=False))
        conn.executemany(_INSERT, [("", "empty", "research"), ("工程", "audit", "研究")])
        assert conn.execute("SELECT id, kind FROM engine_defs ORDER BY id").fetchall() == [
            ("", "research"),
            ("工程", "研究"),
        ]
        _assert_enforced(conn)


async def _legacy_store(path, source):
    async with StateDB(path):
        pass
    with closing(sqlite3.connect(path)) as conn, conn:
        indexes = list(
            conn.execute(
                "SELECT sql FROM sqlite_master WHERE tbl_name='engine_defs' AND type='index' AND sql IS NOT NULL"
            )
        )
        conn.execute("DROP TABLE engine_defs")
        conn.execute(_declaration(source, legacy=True))
        for (ddl,) in indexes:
            conn.execute(ddl)
        conn.execute("ALTER TABLE engine_defs ADD COLUMN extra TEXT DEFAULT 'kept'")
        conn.execute(
            "CREATE TABLE saved_links(preset TEXT REFERENCES engine_defs(id) ON DELETE CASCADE)"
        )
        conn.execute("CREATE TABLE audit(name TEXT)")
        conn.execute(
            "CREATE TRIGGER preset_audit AFTER UPDATE OF name ON engine_defs BEGIN INSERT INTO audit VALUES(NEW.name); END"
        )
        conn.executemany(_INSERT, [("", "empty", "research"), ("工程", "audit", "研究")])
        conn.execute(
            "UPDATE engine_defs SET rowid=17, options=?,description=? WHERE id='工程'",
            ('{"key":"値"}', "Résumé"),
        )
        conn.execute("INSERT INTO saved_links VALUES ('工程')")
        conn.execute("UPDATE schema_meta SET value='7' WHERE key='version'")


def _state(path):
    with closing(sqlite3.connect(path)) as conn:
        return (
            conn.execute(_STAMP).fetchone()[0],
            conn.execute("SELECT rowid,* FROM engine_defs ORDER BY rowid").fetchall(),
            conn.execute("SELECT * FROM saved_links").fetchall(),
            conn.execute(
                "SELECT type, name, sql FROM sqlite_master WHERE tbl_name='engine_defs' ORDER BY name"
            ).fetchall(),
        )


@pytest.mark.parametrize("source", ["snapshot", "metadata"])
async def test_legacy_preset_identity_rollback_and_preservation(tmp_path, monkeypatch, source):
    path = tmp_path / "state.db"
    await _legacy_store(path, source)
    before = _state(path)
    with pytest.raises(SchemaMigrationRequiredError, match="li state migrate"):
        async with StateDB(path):
            pass
    assert _state(path) == before

    async def abort_stamp(self, conn):
        raise RuntimeError("injected before stamp")

    with monkeypatch.context() as patch:
        patch.setattr(StateDB, "_stamp_schema_version", abort_stamp)
        with pytest.raises(RuntimeError, match="injected before stamp"):
            await StateDB(path).migrate()
    assert _state(path) == before

    db = StateDB(path)
    try:
        await db.migrate()
        assert (await db.get_engine_def(""))["name"] == "empty"
        assert (await db.get_engine_def("工程"))["kind"] == "研究"
    finally:
        await db.close()
    version, rows, links, objects = _state(path)
    assert version == "8"
    assert (rows, links) == before[1:3]
    assert [obj for obj in objects if obj[0] != "table"] == [
        obj for obj in before[3] if obj[0] != "table"
    ]
    with closing(sqlite3.connect(path)) as conn:
        assert list(conn.execute("PRAGMA foreign_key_check")) == []
        _assert_enforced(conn)
        conn.execute("UPDATE engine_defs SET name='edited' WHERE id='工程'")
        assert conn.execute("SELECT name FROM audit").fetchall() == [("edited",)]


@pytest.mark.parametrize(
    "after_preflight", [False, True], ids=["before-preflight", "before-successful-checkpoint"]
)
async def test_a_completed_peer_keeps_its_pre_rebuild_backup(
    tmp_path, monkeypatch, after_preflight
):
    path = tmp_path / "state.db"
    await _legacy_store(path, "snapshot")
    before = _state(path)
    first, peer = StateDB(path), StateDB(path)
    backup = first._backup_before_rebuild
    raw_exec = first._raw_sqlite_exec
    checkpoints = []

    async def migrate_peer_before_preflight(label):
        assert label == "engine_defs"
        await peer.migrate()
        await backup(label)

    async def observe_checkpoint(sql, **options):
        assert after_preflight, "a table already rebuilt at preflight needs no checkpoint"
        assert sql == "PRAGMA wal_checkpoint(TRUNCATE)"
        await peer.migrate()
        result = await raw_exec(sql, **options)
        checkpoints.append(result)
        return result

    if not after_preflight:
        monkeypatch.setattr(first, "_backup_before_rebuild", migrate_peer_before_preflight)
    monkeypatch.setattr(first, "_raw_sqlite_exec", observe_checkpoint)
    try:
        await first.migrate()
        if after_preflight:
            [(busy, pages, copied)] = checkpoints
            assert busy == 0 and copied == pages
        [path_to_backup] = tmp_path.glob("state.db.pre-engine_defs.*.bak")
        assert _state(path_to_backup) == before
        assert _state(path)[:3] == ("8", *before[1:3])
    finally:
        await first.close()
        await peer.close()


@pytest.mark.parametrize("peer_commits", [True, False], ids=["peer-commits", "peer-rolls-back"])
async def test_overlapping_migrations_retry_only_pending_rebuilds(
    tmp_path, monkeypatch, peer_commits
):
    path = tmp_path / "state.db"
    await _legacy_store(path, "snapshot")
    before = _state(path)
    first, peer = StateDB(path), StateDB(path)
    at_checkpoint, peer_writing = asyncio.Event(), asyncio.Event()
    busy_read, peer_done = asyncio.Event(), asyncio.Event()
    raw_exec = first._raw_sqlite_exec
    stamp = peer._stamp_schema_version
    peer_backup = peer._backup_before_rebuild
    checkpoints = []

    async def leave_committed_frame(label):
        await peer_backup(label)
        # Keep one committed frame after the peer truncated its WAL, so the competing
        # checkpoint has work to do while the peer holds its migration transaction.
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute("INSERT INTO audit VALUES ('after the backup')")

    async def observe_checkpoint(sql, **options):
        if sql != "PRAGMA wal_checkpoint(TRUNCATE)":
            return await raw_exec(sql, **options)
        if not checkpoints:
            at_checkpoint.set()
            await peer_writing.wait()
        result = await raw_exec(sql, **options)
        checkpoints.append(result)
        if len(checkpoints) == 1:
            assert result[0] == 1, "the other migration must hold its real SQLite write lock"
            busy_read.set()
            await peer_done.wait()
        return result

    async def hold_writer(conn):
        peer_writing.set()
        await busy_read.wait()
        if not peer_commits:
            raise RuntimeError("roll back this migration before the stamp")
        await stamp(conn)

    async def migrate_peer():
        await at_checkpoint.wait()
        try:
            if peer_commits:
                await peer.migrate()
            else:
                with pytest.raises(RuntimeError, match="roll back this migration"):
                    await peer.migrate()
        finally:
            peer_done.set()

    monkeypatch.setattr(first, "_raw_sqlite_exec", observe_checkpoint)
    monkeypatch.setattr(peer, "_backup_before_rebuild", leave_committed_frame)
    monkeypatch.setattr(peer, "_stamp_schema_version", hold_writer)
    try:
        async with asyncio.timeout(20), asyncio.TaskGroup() as tasks:
            tasks.create_task(first.migrate())
            tasks.create_task(migrate_peer())
        assert len(checkpoints) == (1 if peer_commits else 2)
        if not peer_commits:
            busy, pages, copied = checkpoints[1]
            assert busy == 0 and copied == pages
        assert _state(path)[:3] == ("8", *before[1:3])
        backups = list(tmp_path.glob("state.db.pre-engine_defs.*.bak"))
        assert backups
        assert all(_state(backup) == before for backup in backups)
    finally:
        await first.close()
        await peer.close()


@pytest.mark.parametrize(
    ("source", "identity", "kind"),
    [
        ("snapshot", None, "research"),
        ("snapshot", b"\xffid", "research"),
        ("metadata", b"\xffid", "research"),
        ("snapshot", "invalid", b"\xffkind"),
        ("metadata", "invalid", b"\xffkind"),
    ],
)
async def test_legacy_invalid_preset_requires_operator_recovery(tmp_path, source, identity, kind):
    path = tmp_path / "state.db"
    await _legacy_store(path, source)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(_INSERT, (identity, "historical", kind))
    before = _state(path)
    with pytest.raises(SchemaMigrationRequiredError, match="Recover the intended text"):
        await StateDB(path).migrate()
    assert _state(path) == before
    async with StateDB(path, readonly=True) as reader:
        assert await reader.schema_version() == "7"


async def test_unversioned_native_partial_table_needs_explicit_migration(tmp_path, monkeypatch):
    monkeypatch.delenv("LIONAGI_STATE_AUTO_MIGRATE", raising=False)
    path = tmp_path / "partial.db"
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(_declaration("snapshot", legacy=True))
        conn.execute(_INSERT, ("", "initial", "research"))
    with pytest.raises(
        SchemaMigrationRequiredError, match="engine_defs table needs text identity constraints"
    ):
        async with StateDB(path):
            pass
    db = StateDB(path)
    try:
        await db.migrate()
        assert (await db.get_engine_def(""))["name"] == "initial"
        assert await db.schema_version() == "8"
    finally:
        await db.close()


@pytest.mark.parametrize("foreign", [False, True], ids=["newer", "foreign"])
async def test_incompatible_store_refused_before_legacy_rebuild(tmp_path, foreign):
    from lionhub.state.db import ForeignLineageError, SchemaTooNewError

    path = tmp_path / "state.db"
    await _legacy_store(path, "snapshot")
    with closing(sqlite3.connect(path)) as conn, conn:
        if foreign:
            conn.execute("UPDATE schema_meta SET value='manager' WHERE key='lineage'")
        else:
            conn.execute("UPDATE schema_meta SET value='99' WHERE key='version'")
        conn.execute(_INSERT, (None, "preserve", "research"))
    before = _state(path)
    with pytest.raises(ForeignLineageError if foreign else SchemaTooNewError):
        await StateDB(path).migrate()
    assert _state(path) == before
