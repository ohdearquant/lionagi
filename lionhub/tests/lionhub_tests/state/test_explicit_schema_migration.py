# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Explicit migration and writable-open admission on both state backends."""

from __future__ import annotations

import asyncio
import sqlite3
from contextlib import closing
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import JSON, bindparam, event, inspect, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.ext.asyncio import create_async_engine

import lionhub.state as state
from lionhub.state import SchemaTooNewError, StateDB, UnrecognizedStoreError
from lionhub.state import db as state_db

from .conftest import _manage_runner_database

_LEGACY_WORKFLOW_DDL = (
    "CREATE TABLE workflow_defs (id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, "
    "description TEXT, spec_json JSON, created_at FLOAT NOT NULL, updated_at FLOAT NOT NULL)"
)

_VERSION = "SELECT value FROM schema_meta WHERE key = 'version'"
_CLASSIFICATION = "migration.terminal_delivery_eligibility"
_END_TIME_REPAIR = "migration.session_ended_at_backfill"
_TRANSITION = """
INSERT INTO status_transitions
    (id, entity_type, entity_id, previous_status, status, reason_code, source, created_at)
VALUES (:id, 'session', 'history', 'running', 'failed', 'failed', 'synthetic', 1)
"""


@pytest_asyncio.fixture(params=["sqlite", "postgresql"])
async def store_url(request, tmp_path, monkeypatch):
    monkeypatch.delenv("LIONAGI_STATE_AUTO_MIGRATE", raising=False)
    if request.param == "sqlite":
        yield StateDB(tmp_path / "state.db").url
        return
    admin = request.getfixturevalue("pg_url")
    database = make_url(admin).set(database=f"state_migration_{uuid4().hex}")
    url = database.render_as_string(hide_password=False)
    assert await _manage_runner_database(admin, url, create=True)
    try:
        yield url
    finally:
        await _manage_runner_database(admin, url, create=False)


async def _seed(url, version):
    async with StateDB(url=url):
        pass
    engine = create_async_engine(url)
    try:
        async with engine.begin() as conn:
            if version == "5":
                # The previous schema had no consumer table, eligibility column,
                # eligibility indexes or classification marker.
                for statement in (
                    "DROP TABLE terminal_consumers",
                    "DROP INDEX idx_status_transitions_unclassified",
                    "DROP INDEX idx_status_transitions_eligible_order",
                    "ALTER TABLE status_transitions DROP COLUMN delivery_eligible",
                ):
                    await conn.exec_driver_sql(statement)
                await conn.execute(
                    text("DELETE FROM schema_meta WHERE key = :key"), {"key": _CLASSIFICATION}
                )
                await conn.execute(text(_TRANSITION), {"id": "historical"})
            if version is None:
                await conn.exec_driver_sql("DELETE FROM schema_meta WHERE key = 'version'")
            else:
                await conn.execute(
                    text("UPDATE schema_meta SET value = :version WHERE key = 'version'"),
                    {"version": version},
                )
        if engine.dialect.name == "sqlite":
            async with engine.connect() as conn:
                await conn.exec_driver_sql("PRAGMA journal_mode = DELETE")
    finally:
        await engine.dispose()


async def _snapshot(url):
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            version = await conn.scalar(text(_VERSION))
            if engine.dialect.name == "sqlite":
                catalog = (
                    await conn.exec_driver_sql(
                        "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name"
                    )
                ).all()
                journal = await conn.scalar(text("PRAGMA journal_mode"))
                return version, catalog, journal
            catalog = (
                await conn.exec_driver_sql(
                    """
                    SELECT 'column', table_name, column_name,
                           concat_ws(':', column_default, is_nullable, udt_name)
                    FROM information_schema.columns WHERE table_schema = current_schema()
                    UNION ALL
                    SELECT 'index', tablename, indexname, indexdef
                    FROM pg_indexes WHERE schemaname = current_schema()
                    UNION ALL
                    SELECT 'constraint', rel.relname, con.conname, pg_get_constraintdef(con.oid)
                    FROM pg_constraint con
                    JOIN pg_class rel ON con.conrelid = rel.oid
                    JOIN pg_namespace ns ON rel.relnamespace = ns.oid
                    WHERE ns.nspname = current_schema()
                    ORDER BY 1, 2, 3, 4
                    """
                )
            ).all()
            return version, catalog, None
    finally:
        await engine.dispose()


async def _transition_columns(conn):
    return await conn.run_sync(
        lambda sync: {column["name"] for column in inspect(sync).get_columns("status_transitions")}
    )


async def test_migration_outcome_tracks_changes_inside_the_transaction(store_url):
    async def migrate():
        db = StateDB(url=store_url)
        try:
            assert await db.migrate() is None
            return db._migration_result
        finally:
            await db.close()

    inspection = await StateDB(url=store_url)._inspect_schema_version()
    assert inspection["status"] in ("missing", "uninitialized")
    assert await migrate() == (None, True)
    current = int(state_db.SCHEMA_VERSION)
    assert await migrate() == (current, False)
    db = StateDB(url=store_url)
    assert (await db._inspect_schema_version())["status"] == "current"
    async with db, db.transaction() as conn:
        await conn.exec_driver_sql("DROP INDEX idx_sessions_terminal_missing_end")
    assert await migrate() == (current, True)
    assert await migrate() == (current, False)
    async with db, db.transaction() as conn:
        await conn.execute(
            text("UPDATE schema_meta SET value=:old WHERE key='version'"), {"old": str(current - 1)}
        )
    assert (await db._inspect_schema_version())["status"] == "older"
    outcomes = await asyncio.gather(migrate(), migrate())
    assert sorted(outcomes) == [(current - 1, True), (current, False)]


async def _migrate(url):
    store = StateDB(url=url)
    try:
        await store.migrate()
    finally:
        await store.close()


async def test_older_native_open_requires_migration_before_touching_the_store(store_url):
    await _seed(store_url, "6")
    before = await _snapshot(store_url)
    store = StateDB(url=store_url)
    try:
        with pytest.raises(RuntimeError, match="li state migrate") as raised:
            await store.open()
        assert isinstance(raised.value, state.SchemaMigrationRequiredError)
        assert store._engine is None
    finally:
        await store.close()
    assert await _snapshot(store_url) == before


@pytest.mark.parametrize(
    "version", ["0", "06", "abc", None], ids=["zero", "padded", "word", "missing"]
)
@pytest.mark.parametrize("operation", ["open", "migrate"])
async def test_native_store_with_unrecognized_version_is_refused(store_url, version, operation):
    await _seed(store_url, version)
    before = await _snapshot(store_url)
    message = f"version {version!r}" if version is not None else "no .*version"
    store = StateDB(url=store_url)
    try:
        with pytest.raises(UnrecognizedStoreError, match=message) as raised:
            await getattr(store, operation)()
        assert "li state migrate" not in str(raised.value)
        assert store._engine is None
    finally:
        await store.close()
    assert await _snapshot(store_url) == before


async def _end_time_state(engine):
    async with engine.connect() as conn:
        marker = await conn.scalar(
            text("SELECT value FROM schema_meta WHERE key = :key"), {"key": _END_TIME_REPAIR}
        )
        row = (
            await conn.exec_driver_sql(
                "SELECT ended_at, ended_at_is_approximate, duration_ms "
                "FROM sessions WHERE id = 'historical-session'"
            )
        ).one()
        return marker, tuple(row)


@pytest.mark.parametrize("opt_in", [False, True], ids=["explicit", "opt-in"])
async def test_incomplete_current_store_requires_end_time_repair(store_url, monkeypatch, opt_in):
    await _seed(store_url, state_db.SCHEMA_VERSION)
    engine = create_async_engine(store_url)
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM schema_meta WHERE key = :key"), {"key": _END_TIME_REPAIR}
            )
            await conn.exec_driver_sql(
                "INSERT INTO progressions (id, created_at, collection) VALUES ('history', 1, '[]')"
            )
            await conn.exec_driver_sql(
                "INSERT INTO sessions "
                "(id, progression_id, status, created_at, started_at, updated_at, "
                "last_message_at, duration_ms) "
                "VALUES ('historical-session', 'history', 'completed', 1, 10, 50, 60, 999)"
            )

        original = (None, (None, 0, 999.0))
        assert await _end_time_state(engine) == original
        store = StateDB(url=store_url)
        try:
            with pytest.raises(
                state.SchemaMigrationRequiredError, match="li state migrate"
            ) as raised:
                await store.open()
            message = str(raised.value)
            assert f"is at current schema version {state_db.SCHEMA_VERSION}" in message
            assert "has not completed the required historical session end-time repair" in message
            assert store._engine is None
        finally:
            await store.close()
        assert await _end_time_state(engine) == original

        if opt_in:
            with monkeypatch.context() as enabled:
                enabled.setenv("LIONAGI_STATE_AUTO_MIGRATE", "1")
                async with StateDB(url=store_url):
                    pass
        else:
            await _migrate(store_url)
        repaired = ("1", (60.0, 1, None))
        assert await _end_time_state(engine) == repaired

        async def reject_backfill(*_args):
            pytest.fail("ordinary open must not run historical repair")

        monkeypatch.setattr(StateDB, "_backfill_session_ended_at_batch", reject_backfill)
        async with StateDB(url=store_url) as store:
            assert await store.schema_version() == state_db.SCHEMA_VERSION
        assert await _end_time_state(engine) == repaired
    finally:
        await engine.dispose()


async def test_version_six_migration_only_stamps_the_store(store_url, monkeypatch):
    monkeypatch.setattr(state_db, "SCHEMA_VERSION", "7")
    await _seed(store_url, "6")
    _, before, _ = await _snapshot(store_url)
    writes = []

    async def reject(*_args):
        pytest.fail("version 6 must not run the earlier schema migration")

    def record(_conn, _cursor, statement, _params, _context, _many):
        verb = statement.lstrip().split(maxsplit=1)[0].upper()
        if verb in {"ALTER", "CREATE", "DELETE", "DROP", "INSERT", "REPLACE", "TRUNCATE", "UPDATE"}:
            writes.append(statement)

    monkeypatch.setattr(StateDB, "_classify_terminal_delivery_history_once", reject)
    event.listen(Engine, "before_cursor_execute", record)
    try:
        await _migrate(store_url)
    finally:
        event.remove(Engine, "before_cursor_execute", record)
    (write,) = writes
    assert "schema_meta" in write and "version" in write
    version, after, _ = await _snapshot(store_url)
    assert version == "7"
    assert after == before

    with monkeypatch.context() as old:
        old.setattr(state_db, "SCHEMA_VERSION", "6")
        store = StateDB(url=store_url)
        try:
            with pytest.raises(SchemaTooNewError):
                await store.open()
        finally:
            await store.close()
    assert (await _snapshot(store_url))[0] == "7"


async def test_version_five_migration_rolls_back_shape_and_rows_then_retries(
    store_url, monkeypatch
):
    await _seed(store_url, "5")
    _, before, _ = await _snapshot(store_url)
    store = StateDB(url=store_url)

    async def fail_before_stamp(_self, conn):
        assert "delivery_eligible" in await _transition_columns(conn)
        assert await conn.scalar(text(_VERSION)) == "5"
        raise RuntimeError("injected failure before schema stamp")

    with monkeypatch.context() as fault:
        fault.setattr(StateDB, "_stamp_schema_version", fail_before_stamp, raising=False)
        try:
            with pytest.raises(RuntimeError, match="injected failure before schema stamp"):
                await store.migrate()
        finally:
            await store.close()
    version, catalog, _ = await _snapshot(store_url)
    assert (version, catalog) == ("5", before)

    # Exercise a matching version's transition write without any new column or table.
    engine = create_async_engine(store_url)
    try:
        async with engine.begin() as conn:
            assert "delivery_eligible" not in await _transition_columns(conn)
            await conn.execute(text(_TRANSITION), {"id": "after_failure"})

        await _migrate(store_url)
        async with engine.connect() as conn:
            assert await conn.scalar(text(_VERSION)) == state_db.SCHEMA_VERSION
            assert (
                await conn.execute(
                    text("SELECT id, delivery_eligible FROM status_transitions ORDER BY id")
                )
            ).all() == [("after_failure", True), ("historical", True)]
    finally:
        await engine.dispose()


async def test_newer_version_refuses_open_and_migrate_even_with_opt_in(store_url, monkeypatch):
    await _seed(store_url, str(int(state_db.SCHEMA_VERSION) + 1))
    monkeypatch.setenv("LIONAGI_STATE_AUTO_MIGRATE", "1")
    before = await _snapshot(store_url)
    store = StateDB(url=store_url)
    try:
        for operation in ("open", "migrate"):
            with pytest.raises(SchemaTooNewError):
                await getattr(store, operation)()
            assert store._engine is None
    finally:
        await store.close()
    assert await _snapshot(store_url) == before


async def test_writable_open_migrates_only_when_opted_in(store_url, monkeypatch):
    await _seed(store_url, "5")
    monkeypatch.setenv("LIONAGI_STATE_AUTO_MIGRATE", "1")
    async with StateDB(url=store_url) as store:
        assert await store.schema_version() == state_db.SCHEMA_VERSION
        rows = await store.fetch_all("SELECT delivery_eligible FROM status_transitions")
        assert len(rows) == 1
        assert rows[0]["delivery_eligible"]


async def test_fresh_and_current_stores_open_without_opt_in(store_url):
    async with StateDB(url=store_url) as store:
        assert await store.schema_version() == state_db.SCHEMA_VERSION
    before = await _snapshot(store_url)
    async with StateDB(url=store_url) as store:
        assert await store.schema_version() == state_db.SCHEMA_VERSION
    assert await _snapshot(store_url) == before


@pytest.mark.parametrize("competing_operation", ["open", "migrate"])
async def test_competing_callers_raise_the_version_once(
    store_url, monkeypatch, competing_operation
):
    await _seed(store_url, "6")
    reached_stamp = asyncio.Event()
    may_stamp = asyncio.Event()
    competing_started = asyncio.Event()
    real_stamp = StateDB._stamp_schema_version
    stamps = []

    async def pause_at_stamp(store, conn):
        stamps.append(await conn.scalar(text(_VERSION)))
        reached_stamp.set()
        await may_stamp.wait()
        return await real_stamp(store, conn)

    async def compete():
        store = StateDB(url=store_url)
        competing_started.set()
        try:
            await getattr(store, competing_operation)()
        except state.SchemaMigrationRequiredError:
            assert competing_operation == "open"
            assert store._engine is None
        finally:
            await store.close()

    monkeypatch.setattr(StateDB, "_stamp_schema_version", pause_at_stamp)
    first = asyncio.create_task(_migrate(store_url))
    tasks = [first]
    try:
        await asyncio.wait_for(reached_stamp.wait(), timeout=10)
        tasks.append(asyncio.create_task(compete()))
        await asyncio.wait_for(competing_started.wait(), timeout=10)
        may_stamp.set()
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=10)
    finally:
        may_stamp.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    assert stamps == ["6"]
    assert (await _snapshot(store_url))[0] == state_db.SCHEMA_VERSION


async def test_engine_def_identity_across_backends(store_url):
    """Check physical nullability and direct driver writes on the shared SQLite/PostgreSQL fixture."""
    from sqlalchemy.exc import DBAPIError

    await _seed(store_url, "7")
    await _migrate(store_url)
    engine = create_async_engine(store_url)
    insert = text(
        "INSERT INTO engine_defs (id,name,kind,created_at,updated_at) VALUES (:id,:name,:kind,0,0)"
    )
    try:
        async with engine.begin() as conn:
            columns = await conn.run_sync(lambda sync: inspect(sync).get_columns("engine_defs"))
            address = {c["name"]: (c["nullable"], str(c["type"]).upper()) for c in columns}
            assert address["id"] == address["kind"] == (False, "TEXT")
            for no, (identity, kind) in enumerate(
                ((None, "research"), (b"\xffid", "research"), ("valid", b"\xffkind"))
            ):
                with pytest.raises(DBAPIError):
                    async with conn.begin_nested():
                        await conn.execute(
                            insert, {"id": identity, "name": f"invalid-{no}", "kind": kind}
                        )
            for identity, kind in (("", "research"), ("é試", "研究")):
                await conn.execute(insert, {"id": identity, "name": f"label-{kind}", "kind": kind})
                assert (
                    await conn.scalar(
                        text("SELECT kind FROM engine_defs WHERE id=:id"), {"id": identity}
                    )
                    == kind
                )
    finally:
        await engine.dispose()


@pytest.mark.parametrize("old_version", ["7", "8"])
async def test_workflow_revision_migration_backfills_once_and_releases_names(
    store_url, old_version, monkeypatch
):
    await _seed(store_url, old_version)
    engine = create_async_engine(store_url)
    spec = {"version": 1, "nodes": [{"legacy": "café"}]}
    # Include drafts plus enough rows to cross the migration's keyset page.
    legacy = [{"id": str(i), "name": f"flow-{i}", "spec": spec if i else None} for i in range(203)]
    try:
        async with engine.begin() as conn:
            await conn.exec_driver_sql("DROP TABLE workflow_revisions")
            await conn.exec_driver_sql("DROP TABLE workflow_defs")
            await conn.exec_driver_sql(_LEGACY_WORKFLOW_DDL)
            if old_version == "7" and engine.dialect.name == "sqlite":
                from .test_engine_def_identity_migration import _declaration

                await conn.exec_driver_sql("DROP TABLE engine_defs")
                await conn.exec_driver_sql(_declaration("snapshot", legacy=True))
            await conn.exec_driver_sql(
                "INSERT INTO engine_defs (id,name,kind,created_at,updated_at) "
                "VALUES ('preset','preset','audit',1,2)"
            )
            await conn.execute(
                text("INSERT INTO workflow_defs VALUES (:id,:name,'old',:spec,1,2)").bindparams(
                    # Old drivers store real JSON, including a JSON null for a draft.
                    bindparam("spec", type_=JSON)
                ),
                legacy,
            )
        before = (await _snapshot(store_url))[:2]

        # Fail after all backfill pages, before the version stamp. DDL and data must roll back.
        async def interrupt_stamp(self, conn):
            raise RuntimeError("interrupted before version nine")

        with monkeypatch.context() as patch:
            patch.setattr(StateDB, "_stamp_schema_version", interrupt_stamp)
            with pytest.raises(RuntimeError, match="interrupted before version nine"):
                await _migrate(store_url)
        assert (await _snapshot(store_url))[:2] == before
        async with engine.connect() as conn:
            assert not await conn.run_sync(lambda c: inspect(c).has_table("workflow_revisions"))
            assert await conn.scalar(text("SELECT count(*) FROM workflow_defs")) == len(legacy)
            assert await conn.scalar(text("SELECT updated_at FROM workflow_defs WHERE id='1'")) == 2
        for _ in range(2):
            await _migrate(store_url)
        async with StateDB(url=store_url) as store:
            assert await store.schema_version() == state_db.SCHEMA_VERSION
            assert (await store.get_engine_def("preset"))["kind"] == "audit"
            row = await store.get_workflow_def("1")
            assert (row["id"], row["name"], row["description"], row["spec_json"]) == (
                "1",
                "flow-1",
                "old",
                spec,
            )
            assert (row["created_at"], row["updated_at"], row["revision"]) == (1, 2, 1)
            draft = await store.get_workflow_def("0")
            assert draft["spec_json"] is None
            assert draft["revision"] == 1
            assert (
                draft["content_hash"]
                == "74234e98afe7498fb5daf1f36ac2d78acc339464f950703b8c019892f982b90b"
            )
            old_revision = await store.get_workflow_revision(row["revision_id"])
            assert old_revision["source_kind"] is None
            assert await store.delete_workflow_def("1")
            await store.create_workflow_def({"id": "new", "name": "flow-1", "spec_json": None})
            assert (await store.get_workflow_def_by_name("flow-1"))["id"] == "new"
            assert await store.get_workflow_revision(row["revision_id"]) == old_revision
        async with engine.connect() as conn:
            assert (
                await conn.scalar(text("SELECT count(*) FROM workflow_revisions"))
                == len(legacy) + 1
            )
    finally:
        await engine.dispose()


async def test_unversioned_legacy_workflows_require_explicit_migration(tmp_path, monkeypatch):
    monkeypatch.delenv("LIONAGI_STATE_AUTO_MIGRATE", raising=False)
    path = tmp_path / "legacy.db"
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(_LEGACY_WORKFLOW_DDL)
        conn.execute("INSERT INTO workflow_defs VALUES ('draft','draft',NULL,NULL,1,2)")
    with pytest.raises(state_db.SchemaMigrationRequiredError, match="li state migrate"):
        async with StateDB(path):
            pass
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT * FROM workflow_defs").fetchall() == [
            ("draft", "draft", None, None, 1, 2)
        ]
        assert not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='workflow_revisions'"
        ).fetchall()
    db = StateDB(path)
    try:
        await db.migrate()
        draft = await db.get_workflow_def("draft")
        assert (draft["revision"], draft["spec_json"]) == (1, None)
    finally:
        await db.close()


@pytest.mark.parametrize(
    ("ddl", "unversioned"),
    [
        (_LEGACY_WORKFLOW_DDL, True),
        # The declaration names the old column only in a comment, so the table has no such column.
        (
            "CREATE TABLE workflow_defs (id TEXT PRIMARY KEY, -- formerly spec_json\n"
            "name TEXT NOT NULL)",
            False,
        ),
    ],
    ids=["inline-graph", "comment-only"],
)
async def test_workflow_defs_backup_follows_the_revision_migration_check(
    tmp_path, ddl, unversioned
):
    path = tmp_path / "state.db"
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(ddl)
    store = StateDB(path)
    engine = create_async_engine(store.url)
    try:
        async with engine.connect() as conn:
            driver = (await conn.get_raw_connection()).driver_connection
            store._migration_allowed = True
            labels = await store._sqlite_rebuild_backup_labels(driver)
            assert ("workflow_defs" in labels) is unversioned
            # Without migration authority the revision migration refuses exactly the tables
            # that would have been backed up, and leaves any other table alone.
            store._migration_allowed = False
            if unversioned:
                with pytest.raises(state_db.SchemaMigrationRequiredError, match="li state migrate"):
                    await store._migrate_workflow_revisions(conn)
            else:
                await store._migrate_workflow_revisions(conn)
                assert not await conn.run_sync(lambda c: inspect(c).has_table("workflow_revisions"))
    finally:
        await engine.dispose()


async def test_workflow_concurrent_writers_append_against_locked_head(store_url):
    from lionhub.state.workflow_revisions import WorkflowRevisionConflictError

    async with StateDB(url=store_url) as left, StateDB(url=store_url) as right:
        await left.create_workflow_def(
            {
                "id": "race",
                "name": "race",
                "spec_json": {"version": 1},
                "source_kind": "playbook",
                "source_session_id": "session",
                "source_playbook_name": "book",
                "source_plan_hash": "digest",
                "inputs": {"secret": "private"},
            }
        )
        first = await left.get_workflow_def("race", revision=1)
        assert [
            first[k]
            for k in (
                "source_kind",
                "source_session_id",
                "source_playbook_name",
                "source_plan_hash",
            )
        ] == ["playbook", "session", "book", "digest"]
        assert "private" not in repr(first)
        ready = asyncio.Barrier(2)

        async def save(store, label, expected):
            await ready.wait()
            return await store.update_workflow_def(
                "race", spec_json={"version": 1, "label": label}, expected_revision=expected
            )

        guarded = await asyncio.gather(
            save(left, "one", 1), save(right, "two", 1), return_exceptions=True
        )
        assert 2 in guarded
        assert sum(isinstance(result, WorkflowRevisionConflictError) for result in guarded) == 1
        saved = await asyncio.gather(save(left, "three", None), save(right, "four", None))
        assert sorted(saved) == [3, 4]
        for number, label in zip(saved, ("three", "four"), strict=True):
            revision = await right.get_workflow_def("race", revision=number)
            assert revision["spec_json"] == {"version": 1, "label": label}
        assert (await right.get_workflow_def("race"))["revision"] == 4
        assert await left.get_workflow_def("race", revision=1) == first

        # A waiting writer with the same edit must see the new head and skip the append.
        assert await asyncio.gather(save(left, "same", None), save(right, "same", None)) == [5, 5]
        assert await left.get_workflow_def("race", revision=6) is None


async def test_workflow_history_survives_revert_deletion_and_name_reuse(store_url):
    from lionhub.state.workflow_revisions import WorkflowRevisionConflictError

    # The saved graph is at the 200-node limit. There is no history quota.
    original = {
        "version": 1,
        "nodes": [
            {"id": f"n{i}", "kind": "chat", "pos": {"x": i, "y": 0}, "config": {"prompt": "test"}}
            for i in range(200)
        ],
    }
    changed = {"version": 1, "nodes": original["nodes"][:-1]}
    async with StateDB(url=store_url) as db:
        await db.create_workflow_def({"id": "old", "name": "book", "spec_json": original})
        first = await db.get_workflow_def("old", revision=1)
        assert await db.update_workflow_def("old", spec_json=changed, expected_revision=1) == 2
        second = await db.get_workflow_def("old", revision=2)
        assert await db.update_workflow_def("old", spec_json=original, expected_revision=2) == 3
        third = await db.get_workflow_def("old", revision=3)
        assert third["id"] != first["id"]
        assert first["content_hash"] == third["content_hash"] != second["content_hash"]

        # The stale editor sends the exact current content, including after A -> B -> A.
        head = await db.get_workflow_def("old")
        with pytest.raises(WorkflowRevisionConflictError):
            await db.update_workflow_def("old", spec_json=original, expected_revision=1)
        assert await db.update_workflow_def("old", spec_json=original, expected_revision=3) == 3
        assert await db.get_workflow_def("old") == head
        assert await db.get_workflow_def("old", revision=4) is None

        assert await db.delete_workflow_def("old")
        await db.create_workflow_def({"id": "new", "name": "book", "spec_json": original})

    async with StateDB(url=store_url) as db:
        assert (await db.get_workflow_def_by_name("book"))["id"] == "new"
        assert await db.resolve_workflow_revision("old") is None
        assert await db.get_workflow_def("old", content_hash=first["content_hash"]) == third
        assert await db.get_workflow_def("old", content_hash=second["content_hash"]) == second
        assert await db.get_workflow_def("new", content_hash=second["content_hash"]) is None
        for row in (first, second, third):
            assert await db.get_workflow_def("old", revision=row["revision"]) == row
            assert await db.get_workflow_revision(row["id"]) == row


async def test_workflow_spec_byte_limit_applies_only_to_new_revisions(store_url, monkeypatch):
    from lionhub.state.workflow_revisions import (
        WorkflowRevisionConflictError,
        canonical_workflow_json,
    )

    limit = 1_048_576

    def graph(size):
        room = size - len('{"note":"private","version":1}')
        spec = {"version": 1, "note": "private" + "é" * (room // 2) + "x" * (room % 2)}
        assert len(canonical_workflow_json(spec).encode("utf-8")) == size
        return spec

    below, at, over = (graph(limit + delta) for delta in (-1, 0, 1))
    message = "Workflow spec exceeds 1048576 UTF-8 bytes"
    async with StateDB(url=store_url) as db:
        with pytest.raises(ValueError, match=message):
            await db.create_workflow_def({"id": "big", "name": "big", "spec_json": over})
        assert await db.get_workflow_def("big", revision=1) is None
        await db.create_workflow_def({"id": "ok", "name": "ok", "spec_json": at})
        assert await db.update_workflow_def("ok", spec_json=below) == 2
        assert await db.update_workflow_def("ok", spec_json=at) == 3
        head = await db.get_workflow_def("ok")
        with pytest.raises(WorkflowRevisionConflictError):
            await db.update_workflow_def("ok", expected_revision=1, spec_json=over)
        with pytest.raises(ValueError, match=message):
            await db.update_workflow_def("ok", expected_revision=3, name="renamed", spec_json=over)
        assert await db.get_workflow_def("ok") == head
        assert await db.get_workflow_def("ok", revision=4) is None

        # Reproduce a store written before the limit.
        with monkeypatch.context() as old:
            old.setattr(state_db, "_WORKFLOW_SPEC_MAX_BYTES", limit + 1)
            await db.create_workflow_def({"id": "big", "name": "big", "spec_json": over})

    async with StateDB(url=store_url) as db:
        assert await db.update_workflow_def("big", expected_revision=1, spec_json=over) == 1
        assert await db.update_workflow_def("big", spec_json=below) == 2
        assert (await db.get_workflow_def("big", revision=1))["spec_json"] == over


async def test_workflow_integer_tokens_survive_each_revision_reader(store_url):
    import json
    from hashlib import sha256

    from lionhub.state.workflow_revisions import canonical_workflow_json

    tokens = [
        b"9007199254740991",
        b"9007199254740992",
        b"9007199254740993",
        b"-9007199254740991",
        b"-9007199254740992",
        b"-9007199254740993",
    ]
    history = []
    async with StateDB(url=store_url) as store:
        for number, token in enumerate(tokens, 1):
            raw = b'{"value":' + token + b',"version":1}'
            spec = json.loads(raw)
            if number == 1:
                await store.create_workflow_def({"id": "exact", "name": "exact", "spec_json": spec})
            else:
                assert await store.update_workflow_def("exact", spec_json=spec) == number
            current = await store.resolve_workflow_revision("exact")
            assert current and current.revision == number
            assert current.canonical_spec.encode() == raw
            assert current.content_hash == sha256(raw).hexdigest()
            assert type(current.spec["value"]) is int and current.spec["value"] == int(token)
            history.append(current)

        assert len({row.content_hash for row in history}) == len(tokens)
        for saved in history:
            for row in (
                await store.get_workflow_def("exact", revision=saved.revision),
                await store.get_workflow_def("exact", content_hash=saved.content_hash),
                await store.get_workflow_revision(saved.revision_id),
            ):
                assert row["id"] == saved.revision_id and row["content_hash"] == saved.content_hash
                assert (
                    canonical_workflow_json(row["spec_json"]).encode()
                    == saved.canonical_spec.encode()
                )


def test_workflow_float_tokens_hash_the_value_already_parsed():
    import json
    from decimal import Decimal
    from hashlib import sha256

    from lionhub.state.workflow_revisions import canonical_workflow_json, workflow_content_hash

    cases = {
        "1": b"1",
        "1.0": b"1",
        "-0.0": b"0",
        "0.01": b"0.01",
        "0.001": b"1e-3",
        "9007199254740993.0": b"9007199254740992",
        "-9.007199254740993e15": b"-9007199254740992",
        "1e300": format(Decimal.from_float(1e300), "f").encode(),
    }
    for token, expected in cases.items():
        encoded = canonical_workflow_json(json.loads(token))
        assert encoded.encode() == expected
        assert workflow_content_hash(encoded) == sha256(expected).hexdigest()


def test_workflow_hash_uses_compact_sorted_utf8():
    from hashlib import sha256

    from lionhub.state.workflow_revisions import canonical_workflow_json, workflow_content_hash

    one = canonical_workflow_json({"x": [False, "café"], "a": {"z": 1, "b": 0}})
    assert one == '{"a":{"b":0,"z":1},"x":[false,"café"]}'
    two = canonical_workflow_json({"a": {"b": 0, "z": 1}, "x": [False, "café"]})
    assert (
        workflow_content_hash(one)
        == workflow_content_hash(two)
        == sha256(one.encode("utf-8")).hexdigest()
    )
    assert canonical_workflow_json([1.0, -0.0, 1.25, 0.0001, 1e-7]) == "[1,0,1.25,1e-4,1e-7]"
    assert canonical_workflow_json({"n": 1.0}) == canonical_workflow_json({"n": 1})
    with pytest.raises(ValueError):
        canonical_workflow_json({"float": float("inf")})


async def test_version_nine_adds_indexed_engine_preset_history(store_url, monkeypatch):
    """An explicit upgrade preserves old sessions and recent reads use the new index."""
    monkeypatch.setattr(state_db, "SCHEMA_VERSION", "10")
    await _seed(store_url, "9")
    engine = create_async_engine(store_url)
    try:
        async with engine.begin() as conn:
            await conn.exec_driver_sql("DROP INDEX idx_sessions_engine_preset_recent")
            await conn.exec_driver_sql("ALTER TABLE sessions DROP COLUMN engine_preset_id")
            await conn.exec_driver_sql(
                "INSERT INTO progressions (id, created_at, collection) VALUES ('prior', 1, '[]')"
            )
            await conn.exec_driver_sql(
                "INSERT INTO sessions (id, progression_id, created_at, updated_at) "
                "VALUES ('historical', 'prior', 1, 1)"
            )
        before = await _snapshot(store_url)
        assert before[0] == "9"
        refused = StateDB(url=store_url)
        try:
            with pytest.raises(state.SchemaMigrationRequiredError, match="li state migrate"):
                await refused.open()
        finally:
            await refused.close()
        assert await _snapshot(store_url) == before
        await _migrate(store_url)
        async with engine.connect() as conn:
            assert await conn.scalar(text(_VERSION)) == "10"
            assert (
                await conn.exec_driver_sql(
                    "SELECT id, engine_preset_id FROM sessions WHERE id = 'historical'"
                )
            ).one() == ("historical", None)
            index = await conn.run_sync(
                lambda c: next(
                    i
                    for i in inspect(c).get_indexes("sessions")
                    if i["name"] == "idx_sessions_engine_preset_recent"
                )
            )
            assert index["column_names"] == ["engine_preset_id", "created_at", "id"]
            recent = (
                "SELECT id FROM sessions WHERE engine_preset_id='preset' "
                "ORDER BY created_at DESC,id DESC LIMIT 5"
            )
            if conn.dialect.name == "sqlite":
                plan = await conn.exec_driver_sql("EXPLAIN QUERY PLAN " + recent)
                plan_text = " ".join(str(row) for row in plan)
                assert "TEMP B-TREE" not in plan_text
            else:
                # One row fits in a single page. Ask whether the index can supply
                # the required order without sorting, independent of table size.
                await conn.exec_driver_sql("SET LOCAL enable_seqscan = off")
                plan = await conn.exec_driver_sql("EXPLAIN (COSTS OFF) " + recent)
                plan_text = " ".join(str(row) for row in plan)
                assert "Sort" not in plan_text
            assert "idx_sessions_engine_preset_recent" in plan_text
        async with StateDB(url=store_url) as store:
            await store.create_invocation(
                {
                    "id": "launch",
                    "skill": "launch:engine",
                    "plugin": "studio_launch",
                    "started_at": 2,
                    "node_metadata": {"engine_preset_id": "preset"},
                }
            )
            await store.create_session(
                {
                    "id": "signal",
                    "invocation_kind": "engine",
                    "invocation_id": "launch",
                    "created_at": 2,
                    "progression_id": "prior",
                }
            )
            assert await state_db._recent_engine_preset_sessions(store, "preset") == ["signal"]
    finally:
        await engine.dispose()


async def test_version_eleven_adds_the_run_notice_and_the_result_heads(store_url):
    """An explicit upgrade from 10 adds an empty notice to old runs and an empty heads table."""
    await _seed(store_url, "10")
    engine = create_async_engine(store_url)
    try:
        async with engine.begin() as conn:
            await conn.exec_driver_sql("DROP TABLE schedule_result_heads")
            await conn.exec_driver_sql("ALTER TABLE schedule_runs DROP COLUMN notice")
            await conn.exec_driver_sql(
                "INSERT INTO schedule_runs "
                "(id, trigger_context, action_kind, action_args, status, fired_at, created_at) "
                "VALUES ('historical', '{}', 'agent', '{}', 'completed', 1, 1)"
            )
        before = await _snapshot(store_url)
        assert before[0] == "10"
        refused = StateDB(url=store_url)
        try:
            with pytest.raises(state.SchemaMigrationRequiredError, match="li state migrate"):
                await refused.open()
        finally:
            await refused.close()
        assert await _snapshot(store_url) == before
        await _migrate(store_url)
        async with engine.connect() as conn:
            assert await conn.scalar(text(_VERSION)) == "11"
            columns = await conn.run_sync(
                lambda c: {
                    column["name"]: column["nullable"]
                    for column in inspect(c).get_columns("schedule_result_heads")
                }
            )
            assert columns == {
                "schedule_id": False,
                "repo": False,
                "pr_number": False,
                "head_sha": False,
                "first_seen_at": False,
                "alerted_at": True,
                "settled_at": True,
            }
            assert await conn.scalar(text("SELECT count(*) FROM schedule_result_heads")) == 0
        notice = {"target": "team", "delivered": False, "reason": "no_delivery_command"}
        async with StateDB(url=store_url) as store:
            assert (await store.get_schedule_run("historical"))["notice"] is None
            await store.update_schedule_run("historical", notice=notice)
            assert (await store.get_schedule_run("historical"))["notice"] == notice
            await store.update_schedule_run("historical", notice=None)
            assert (await store.get_schedule_run("historical"))["notice"] is None
    finally:
        await engine.dispose()


async def test_a_result_heads_table_gains_its_settled_time_on_the_next_open(store_url):
    """A version 11 store whose result heads table predates settled_at gains the column on its
    next writable open, without an explicit migration, and a settled head then leaves the due
    heads."""
    await _seed(store_url, "11")
    engine = create_async_engine(store_url)
    try:
        async with engine.begin() as conn:
            await conn.exec_driver_sql("ALTER TABLE schedule_result_heads DROP COLUMN settled_at")
        head = "a" * 40
        async with StateDB(url=store_url) as store:
            await store.create_schedule(
                {
                    "id": "poll",
                    "name": "poll",
                    "trigger_type": "github_poll",
                    "github_repo": "owner/repo",
                    "poll_interval_sec": 60,
                    "action_kind": "agent",
                    "action_model": "gpt-4.1-mini",
                    "action_prompt": "handle it",
                }
            )
            await store.record_github_result_heads("poll", "owner/repo", [(7, head)], seen_at=1.0)
            assert len(await store.due_github_result_heads("poll", seen_before=2.0)) == 1
            assert await store.settle_github_result_head(
                "poll", "owner/repo", 7, head, settled_at=3.0
            )
            assert await store.due_github_result_heads("poll", seen_before=4.0) == []
        async with engine.connect() as conn:
            assert await conn.scalar(text(_VERSION)) == "11"
            columns = await conn.run_sync(
                lambda c: {
                    column["name"]: column["nullable"]
                    for column in inspect(c).get_columns("schedule_result_heads")
                }
            )
            assert columns["settled_at"] is True
    finally:
        await engine.dispose()
