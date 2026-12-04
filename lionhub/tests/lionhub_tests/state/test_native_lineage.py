"""A native store names lionagi as its lineage, and a store without the row is adopted only when
its shape is one lionagi produced (ADR-0128 D7)."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path

import pytest
from sqlalchemy.dialects.sqlite import dialect as sqlite_dialect
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.schema import CreateTable

from lionhub.state import (
    SchemaMigrationRequiredError,
    SchemaTooNewError,
    StateDB,
    UnreadableStoreError,
    UnrecognizedStoreError,
)
from lionhub.state.db import _LIONAGI_TABLES, _OPERATOR_TABLES, SCHEMA_VERSION
from lionhub.state.schema_meta import metadata

_REPO = Path(__file__).resolve().parents[4]
_STUDIO = _REPO / "apps" / "studio" / "backend" / "src" / "lionagi_studio"
_CREATE_TABLE = re.compile(r"CREATE TABLE IF NOT EXISTS\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(")
_PREVERSIONED_SESSIONS = (
    "CREATE TABLE sessions (id TEXT PRIMARY KEY, created_at REAL NOT NULL, "
    "progression_id TEXT NOT NULL, status TEXT);"
)


def _rows(path: Path, sql: str) -> list[tuple]:
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute(sql).fetchall()


def _execute(path: Path, script: str) -> None:
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript(script)
        conn.commit()


def _files(path: Path) -> dict[str, tuple[bytes, int]]:
    """Every file of the store, with its bytes and modification time."""
    return {
        p.name: (p.read_bytes(), p.stat().st_mtime_ns)
        for p in path.parent.iterdir()
        if p.name.startswith(path.name) and p.is_file()
    }


async def _open_and_close(path: Path) -> None:
    db = StateDB(path)
    await db.open()
    await db.close()


async def _migrate_and_close(path: Path) -> None:
    db = StateDB(path)
    await db.migrate()
    await db.close()


async def test_a_new_store_records_lionagi_as_its_lineage(tmp_path):
    path = tmp_path / "new.db"
    await _open_and_close(path)
    assert _rows(path, "SELECT value FROM schema_meta WHERE key = 'lineage'") == [("lionagi",)]
    assert _rows(path, "SELECT value FROM schema_meta WHERE key = 'version'") == [(SCHEMA_VERSION,)]


@pytest.mark.parametrize("version", ["1", SCHEMA_VERSION])
async def test_a_store_from_before_the_lineage_row_is_adopted_and_stamped(tmp_path, version):
    path = tmp_path / "older.db"
    await _open_and_close(path)
    _execute(
        path,
        f"DELETE FROM schema_meta WHERE key = 'lineage';"
        f"UPDATE schema_meta SET value = '{version}' WHERE key = 'version';",
    )
    if version == SCHEMA_VERSION:
        await _open_and_close(path)
    else:
        await _migrate_and_close(path)
    assert _rows(path, "SELECT value FROM schema_meta WHERE key = 'lineage'") == [("lionagi",)]
    assert _rows(path, "SELECT value FROM schema_meta WHERE key = 'version'") == [(SCHEMA_VERSION,)]


async def test_a_store_holding_only_tables_a_lionagi_component_creates_opens_natively(tmp_path):
    """The Studio Operator store creates its tables in the StateDB file on its own, so they can be
    there before any StateDB open has written schema_meta."""
    path = tmp_path / "operator-first.db"
    _execute(path, "CREATE TABLE studio_operator_turns (id TEXT PRIMARY KEY);")
    await _open_and_close(path)
    assert _rows(path, "SELECT value FROM schema_meta WHERE key = 'lineage'") == [("lionagi",)]
    assert _rows(path, "SELECT count(*) FROM sqlite_master WHERE name = 'sessions'") == [(1,)]


async def test_a_store_holding_a_table_lionagi_never_creates_is_refused_and_left_as_it_was(
    tmp_path,
):
    path = tmp_path / "someone-elses.db"
    _execute(
        path,
        "CREATE TABLE sessions (id TEXT PRIMARY KEY);"
        "CREATE TABLE app_users (id INTEGER PRIMARY KEY);"
        "INSERT INTO app_users VALUES (1);",
    )
    before = _files(path)
    db = StateDB(path)
    with pytest.raises(UnrecognizedStoreError, match="app_users"):
        await db.open()
    assert db._engine is None
    assert _files(path) == before
    assert _rows(path, "PRAGMA journal_mode") == [("delete",)]


@pytest.mark.parametrize(
    "rows",
    [
        "",
        "INSERT INTO schema_meta VALUES ('version', 'not-a-version');",
        "INSERT INTO schema_meta VALUES ('version', '0');",
        "INSERT INTO schema_meta VALUES ('version', '03');",
        "INSERT INTO schema_meta VALUES ('version', ' 3');",
        "INSERT INTO schema_meta VALUES ('version', '');",
    ],
    ids=["no-version", "word", "zero", "padded", "spaced", "empty"],
)
async def test_a_store_without_the_lineage_row_and_a_version_no_release_writes_is_refused(
    tmp_path, rows
):
    path = tmp_path / "unknown.db"
    _execute(
        path,
        "CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
        "CREATE TABLE sessions (id TEXT PRIMARY KEY);" + rows,
    )
    before = _files(path)
    db = StateDB(path)
    with pytest.raises(UnrecognizedStoreError):
        await db.open()
    assert db._engine is None
    assert _files(path) == before
    assert _rows(path, "PRAGMA journal_mode") == [("delete",)]


async def test_a_store_without_the_lineage_row_and_a_higher_version_is_too_new(tmp_path):
    path = tmp_path / "later.db"
    _execute(
        path,
        "CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
        f"INSERT INTO schema_meta VALUES ('version', '{int(SCHEMA_VERSION) + 10}');",
    )
    before = _files(path)
    db = StateDB(path)
    with pytest.raises(SchemaTooNewError):
        await db.open()
    assert db._engine is None
    assert _files(path) == before
    assert _rows(path, "PRAGMA journal_mode") == [("delete",)]


async def test_a_lionagi_store_with_an_unrecognized_version_is_unchanged(tmp_path):
    path = tmp_path / "native.db"
    await _open_and_close(path)
    _execute(path, "UPDATE schema_meta SET value = 'not-a-version' WHERE key = 'version';")
    before = _files(path)
    with pytest.raises(UnrecognizedStoreError, match="not-a-version"):
        await _open_and_close(path)
    assert _files(path) == before


def _created_tables(path: Path) -> set[str]:
    return set(_CREATE_TABLE.findall(path.read_text(encoding="utf-8")))


def test_the_operator_tables_are_the_ones_the_operator_store_creates():
    created = _created_tables(_STUDIO / "operator" / "store.py")
    assert "studio_operator_turns" in created
    assert created == _OPERATOR_TABLES


def test_every_table_lionagi_creates_in_the_state_file_is_one_it_recognizes():
    """A component that starts creating a table in the StateDB file must add it here, or a store
    that component touched first would be refused."""
    sources = [_REPO / "lionhub" / "src" / "lionhub" / "state" / "schema.sql"]
    sources += sorted(_STUDIO.rglob("*.py"))
    created = set().union(*(_created_tables(p) for p in sources))
    assert {"sessions", "approvals", "run_tags", "studio_operator_frames"} <= created
    assert created <= _LIONAGI_TABLES


def _rows_only_in_the_log(path: Path, script: str) -> None:
    """A store at *path* whose rows are all in its write-ahead log, with no index beside it: a
    writer that stopped without a checkpoint."""
    source = path.with_name(f"writer-{path.name}")
    with closing(sqlite3.connect(source, isolation_level=None)) as conn:
        conn.execute("PRAGMA journal_mode = wal")
        conn.execute("PRAGMA wal_autocheckpoint = 0")
        conn.executescript(script)
        shutil.copyfile(source, path)
        shutil.copyfile(f"{source}-wal", f"{path}-wal")


@pytest.mark.parametrize(
    ("script", "refusal"),
    [
        (
            "CREATE TABLE app_users (id INTEGER PRIMARY KEY); INSERT INTO app_users VALUES (1);",
            UnrecognizedStoreError,
        ),
        (
            "CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
            "CREATE TABLE sessions (id TEXT PRIMARY KEY);",
            UnrecognizedStoreError,
        ),
        (
            _PREVERSIONED_SESSIONS + "INSERT INTO sessions VALUES ('s', 1, 'p', 'failed');",
            SchemaMigrationRequiredError,
        ),
    ],
    ids=["foreign-table", "no-version", "preversioned-history"],
)
async def test_a_store_refused_on_rows_only_in_its_log_keeps_its_log(tmp_path, script, refusal):
    """The rows are read from the log before any writable connection exists, so the refusal does
    not leave a connection whose close would fold the log into the file."""
    path = tmp_path / "logged.db"
    _rows_only_in_the_log(path, script)
    before = _files(path)
    assert set(before) == {"logged.db", "logged.db-wal"}
    db = StateDB(path)
    with pytest.raises(refusal):
        await db.open()
    assert db._engine is None
    assert _files(path) == before


async def test_schema_lock_rechecks_history_since_preflight(tmp_path, monkeypatch):
    path = tmp_path / "state.db"
    _execute(path, _PREVERSIONED_SESSIONS + "INSERT INTO sessions VALUES ('s', 1, 'p', 'running');")
    labels = StateDB._sqlite_rebuild_backup_labels

    async def finish_session_after_connection(store, driver):
        assert await labels(store, driver) == ()
        _execute(path, "UPDATE sessions SET status = 'completed';")
        return ()

    async def unexpected_schema(*_args):
        pytest.fail("a terminal row is already committed before the schema lock")

    monkeypatch.setattr(StateDB, "_sqlite_rebuild_backup_labels", finish_session_after_connection)
    monkeypatch.setattr(StateDB, "_apply_schema_changes", unexpected_schema)
    with pytest.raises(SchemaMigrationRequiredError, match="li state migrate"):
        await _open_and_close(path)


async def test_a_store_with_a_legacy_table_and_no_version_is_refused_before_its_backup(tmp_path):
    """The legacy definitions rebuild copies the store aside after a checkpoint; a store refused
    on its rows gets neither."""
    path = tmp_path / "legacy.db"
    _execute(
        path,
        "CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
        "CREATE TABLE sessions (id TEXT PRIMARY KEY);"
        "CREATE TABLE definitions (id TEXT PRIMARY KEY, kind TEXT NOT NULL "
        "CHECK (kind IN ('agent','playbook')));",
    )
    before = _files(path)
    with pytest.raises(UnrecognizedStoreError):
        await _open_and_close(path)
    assert _files(path) == before


async def test_a_refusal_from_a_new_connection_is_not_logged_as_a_failed_inspection(
    tmp_path, monkeypatch, caplog
):
    """A store that changed after the reads before any writable connection is refused by the
    first connection, which the column reconciliation passes on without logging it."""
    path = tmp_path / "changed.db"
    _execute(path, "CREATE TABLE app_users (id INTEGER PRIMARY KEY);")
    monkeypatch.setattr(StateDB, "_read_lineage_without_writing", lambda self, held: None)
    with caplog.at_level(logging.ERROR, logger="lionagi.state.db"):
        with pytest.raises(UnrecognizedStoreError, match="app_users"):
            await _open_and_close(path)
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR] == []


@pytest.mark.parametrize(
    "script",
    [
        "CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
        "INSERT INTO schema_meta VALUES ('version', '1');"
        "CREATE TABLE app_users (id INTEGER PRIMARY KEY);",
        "CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
        "INSERT INTO schema_meta VALUES ('version', '1');"
        "CREATE TABLE app_users (id INTEGER PRIMARY KEY);"
        "CREATE TABLE studio_operator_turns (id TEXT PRIMARY KEY);",
    ],
    ids=["only-foreign", "with-an-operator-table"],
)
async def test_a_store_without_the_lineage_row_or_sessions_holding_a_foreign_table_is_refused(
    tmp_path, script
):
    """Every lionagi release created the sessions table on the open that wrote the version row,
    so a store with a version, no lineage row and no sessions table, holding a table lionagi never
    creates, is not one lionagi created."""
    path = tmp_path / "versioned.db"
    _execute(path, script)
    before = _files(path)
    db = StateDB(path)
    with pytest.raises(UnrecognizedStoreError, match=r"\(app_users\) but no sessions table"):
        await db.open()
    assert db._engine is None
    assert _files(path) == before


@pytest.mark.parametrize(
    "script",
    [
        "CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
        "INSERT INTO schema_meta VALUES ('version', '1');",
        "CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
        "INSERT INTO schema_meta VALUES ('version', '1');"
        "CREATE TABLE app_users (id INTEGER PRIMARY KEY);",
    ],
    ids=["no-sessions-no-foreign-table", "foreign-table-beside-sessions"],
)
async def test_a_store_without_the_lineage_row_is_adopted_by_its_sessions_or_its_tables(
    tmp_path, script
):
    """A user's own table beside lionagi's in a store lionagi created is kept, and a store whose
    first open stopped before it created the sessions table holds only lionagi's tables."""
    path = tmp_path / "versioned.db"
    _execute(path, script)
    if "app_users" in script:
        _execute(
            path, str(CreateTable(metadata.tables["sessions"]).compile(dialect=sqlite_dialect()))
        )
    await _migrate_and_close(path)
    assert _rows(path, "SELECT value FROM schema_meta WHERE key = 'lineage'") == [("lionagi",)]


async def _refusal(path: Path, reader: str) -> UnrecognizedStoreError:
    """The refusal of the store at *path* by one of the places a writable open reads its rows."""
    db = StateDB(path)
    with pytest.raises(UnrecognizedStoreError) as caught:
        if reader == "before-any-connection":
            db._read_lineage_without_writing(())
        elif reader == "connection":
            with closing(sqlite3.connect(path)) as conn:
                db._refuse_a_managed_store(conn)
        else:
            engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
            try:
                async with engine.connect() as conn:
                    await db._refuse_newer_schema(conn)
            finally:
                await engine.dispose()
    return caught.value


_READERS = ["before-any-connection", "connection", "migration"]


@pytest.mark.parametrize("reader", _READERS)
async def test_each_reader_refuses_a_table_whose_name_only_looks_like_sqlites_own(tmp_path, reader):
    """SQLite's own tables are named ``sqlite_``; the underscore is matched literally, so a table
    named ``sqliteXapp`` is someone's."""
    path = tmp_path / "lookalike.db"
    _execute(path, "CREATE TABLE sqliteXapp (id INTEGER PRIMARY KEY);")
    assert "sqliteXapp" in str(await _refusal(path, reader))


@pytest.mark.parametrize("reader", _READERS)
async def test_each_reader_names_three_foreign_tables_and_marks_the_rest(tmp_path, reader):
    path = tmp_path / "many.db"
    long_name = "t_" + "x" * 60
    _execute(
        path,
        "".join(f"CREATE TABLE {name} (id INTEGER);" for name in ("t_a", "t_b", "t_c", long_name)),
    )
    message = str(await _refusal(path, reader))
    assert "(t_a, t_b, t_c, ...)" in message
    assert long_name[:40] not in message


@pytest.mark.parametrize("reader", _READERS)
async def test_each_reader_refuses_a_schema_meta_without_key_and_value_columns(tmp_path, reader):
    path = tmp_path / "other-schema-meta.db"
    _execute(
        path, "CREATE TABLE schema_meta (version INTEGER); INSERT INTO schema_meta VALUES (3);"
    )
    assert "without the key and value columns" in str(await _refusal(path, reader))


async def test_the_backup_before_a_rebuild_refuses_a_store_first(tmp_path, monkeypatch):
    """The backup checkpoints the store, so it reads the rows itself rather than relying on the
    reads that ran before it; here those reads are switched off to stand for a store that changed
    after them."""
    path = tmp_path / "legacy.db"
    _execute(
        path,
        "CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
        "CREATE TABLE definitions (id TEXT PRIMARY KEY, kind TEXT NOT NULL "
        "CHECK (kind IN ('agent','playbook')));",
    )

    monkeypatch.setattr(StateDB, "_read_lineage_without_writing", lambda self, held: None)
    monkeypatch.setattr(StateDB, "_refuse_a_managed_store", lambda self, dbapi_conn: None)
    with pytest.raises(UnrecognizedStoreError, match="no lineage or version row"):
        await _open_and_close(path)
    assert sorted(p.name for p in tmp_path.iterdir() if ".bak" in p.name) == []


def _lineage_store(path: Path, *, journal: bool) -> None:
    """A native store whose interrupted rollback-journal transaction wrote another application's
    lineage row into the file, beside its journal; or a store whose file names that application and
    whose log has committed lionagi's own row, with no index."""
    source = path.with_name(f"source-{path.name}")
    shutil.copyfile(path, source)
    with closing(sqlite3.connect(source, isolation_level=None)) as conn:
        if journal:
            conn.execute("PRAGMA journal_mode = delete")
            conn.execute("PRAGMA cache_size = -64")
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('lineage', 'manager')"
            )
            conn.execute("CREATE TABLE unfinished (v TEXT)")
            for _ in range(2000):
                conn.execute("INSERT INTO unfinished (v) VALUES (?)", ("x" * 4000,))
            shutil.copyfile(source, path)
            shutil.copyfile(f"{source}-journal", f"{path}-journal")
            conn.execute("ROLLBACK")
        else:
            conn.execute("PRAGMA journal_mode = wal")
            conn.execute("PRAGMA wal_autocheckpoint = 0")
            conn.execute(
                "INSERT OR REPLACE INTO schema_meta (key, value) VALUES "
                f"('version', '{SCHEMA_VERSION}'), ('lineage', 'manager')"
            )
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.execute(
                "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('lineage', 'lionagi')"
            )
            shutil.copyfile(source, path)
            shutil.copyfile(f"{source}-wal", f"{path}-wal")
            Path(f"{source}-shm").unlink(missing_ok=True)
    assert (Path(f"{path}-journal") if journal else Path(f"{path}-wal")).stat().st_size


@pytest.mark.parametrize("journal", [True, False], ids=["journal", "log"])
async def test_a_store_whose_journal_or_log_cannot_be_read_is_refused_before_any_connection(
    tmp_path, monkeypatch, journal
):
    """The file's own lineage row can be part of an unfinished transaction, or stale beside a log
    that holds the committed one, so when that file cannot be read the open refuses the store as
    unreadable rather than naming the file's row, and leaves every file of the store as it was."""
    from lionhub.state import db as db_mod

    path = tmp_path / "store.db"
    await _open_and_close(path)
    _lineage_store(path, journal=journal)
    before = _files(path)
    monkeypatch.setattr(db_mod, "_read_lineage_from_a_copy", lambda p, suffix: db_mod._UNREAD)
    db = StateDB(path)
    with pytest.raises(UnreadableStoreError, match="could not be read"):
        await db.open()
    assert db._engine is None
    assert _files(path) == before


async def test_a_journal_a_commit_removes_after_it_was_seen_reads_the_store_again(
    tmp_path, monkeypatch
):
    """A commit removes the rollback journal between the open seeing it and copying it. The open
    reads the store again, now without a journal, rather than refusing it as unreadable."""
    from lionhub.state import db as db_mod

    path = tmp_path / "store.db"
    await _open_and_close(path)
    Path(f"{path}-journal").write_bytes(db_mod._JOURNAL_HEADER + bytes(504))
    real = db_mod._journal_has_a_header

    def committed_after_the_check(opened: str) -> bool:
        seen = real(opened)
        Path(f"{opened}-journal").unlink(missing_ok=True)
        return seen

    monkeypatch.setattr(db_mod, "_journal_has_a_header", committed_after_the_check)
    await _open_and_close(path)


async def test_a_log_a_closing_writer_removes_while_the_store_is_copied_reads_the_store_again(
    tmp_path, monkeypatch
):
    """Another process's last connection closes while the open copies the store, so SQLite folds
    the log into the file and removes it before the log is copied. The open reads the store again
    rather than refusing it as unreadable."""
    from lionhub.state import db as db_mod

    path = tmp_path / "store.db"
    await _open_and_close(path)
    # Closed from the open's worker thread, as another process's close would land at any time.
    writer = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    try:
        writer.execute("PRAGMA wal_autocheckpoint = 0")
        writer.execute("INSERT INTO schema_meta (key, value) VALUES ('written', '1')")
        assert Path(f"{path}-wal").stat().st_size > 0
        _fail_the_read_through_the_log_index(monkeypatch)
        real = db_mod._copy_store_file

        def closed_during_the_copy(source: str, copy: str) -> None:
            real(source, copy)
            writer.close()
            Path(f"{source}-wal").unlink(missing_ok=True)

        monkeypatch.setattr(db_mod, "_copy_store_file", closed_during_the_copy)
        await _open_and_close(path)
    finally:
        writer.close()


def test_a_stopped_copy_ends_before_its_next_chunk(tmp_path, monkeypatch):
    """A copy whose stop is set while it reads a chunk raises before it reads another."""
    from lionhub.state import db as db_mod

    store = tmp_path / "store.db"
    store.write_bytes(b"s" * (3 * db_mod._COPY_CHUNK_BYTES + 1))
    stop = threading.Event()
    offsets = []
    real_pread = os.pread

    def pread(descriptor, size, offset):
        offsets.append(offset)
        stop.set()
        return real_pread(descriptor, size, offset)

    monkeypatch.setattr(db_mod.os, "pread", pread)
    db_mod._LINEAGE_READ.stop = stop
    try:
        with pytest.raises(db_mod._CopyStoppedError):
            db_mod._copy_store_file(str(store), str(tmp_path / "copy.db"))
    finally:
        db_mod._LINEAGE_READ.stop = None
    assert offsets == [0]


def _fail_the_read_through_the_log_index(monkeypatch) -> None:
    """Make the read-only read of a store's log through its index fail, so the open reads the
    lineage from a copy of the store and its log."""
    from lionhub.state import db as db_mod

    read = db_mod._read_lineage

    def without_the_index(target):
        if "readonly_shm=1" in str(target):
            return None
        return read(target)

    monkeypatch.setattr(db_mod, "_read_lineage", without_the_index)
    built = db_mod._read_only_uri("/store.db", False, immutable=False)
    assert "readonly_shm=1" in built, "the read through the index must still be recognisable"


@pytest.mark.parametrize("cancel", ["task", "anyio-scope"])
async def test_a_cancelled_open_returns_at_once_and_stops_copying_the_store(
    tmp_path, monkeypatch, cancel
):
    """The open reads the lineage from a copy of a store file that takes seconds to copy. Once the
    copy has started, the open is cancelled, natively or by an AnyIO cancel scope: it returns
    without waiting for the copy, and the copy stops at its next chunk and removes its directory
    instead of copying the rest of the file."""
    import anyio

    from lionhub.state import db as db_mod

    path = tmp_path / "store.db"
    await _open_and_close(path)
    chunks = 12
    padding = "p" * (chunks * db_mod._COPY_CHUNK_BYTES)
    _execute(path, f"INSERT INTO schema_meta (key, value) VALUES ('padding', '{padding}')")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(db_mod.tempfile, "tempdir", str(scratch))
    writer = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    try:
        writer.execute("PRAGMA wal_autocheckpoint = 0")
        writer.execute("INSERT INTO schema_meta (key, value) VALUES ('written', '1')")
        assert Path(f"{path}-wal").stat().st_size > 0
        _fail_the_read_through_the_log_index(monkeypatch)
        offsets = []
        real_pread = os.pread

        def slow_pread(descriptor, size, offset):
            offsets.append(offset)
            time.sleep(0.3)
            return real_pread(descriptor, size, offset)

        monkeypatch.setattr(db_mod.os, "pread", slow_pread)
        scopes = []

        async def open_in_a_scope():
            with anyio.CancelScope() as scope:
                scopes.append(scope)
                await StateDB(path).open()

        task = asyncio.ensure_future(
            open_in_a_scope() if cancel == "anyio-scope" else StateDB(path).open()
        )
        # Cancelled once the copy is under way, however long the open took to reach it.
        reached_by = time.monotonic() + 30.0
        while not offsets and not task.done() and time.monotonic() < reached_by:
            await asyncio.sleep(0.01)
        assert offsets, "the open must reach the copy of the store"
        started = time.monotonic()
        if cancel == "anyio-scope":
            scopes[0].cancel()
            await task
        else:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        returned = time.monotonic() - started
        stop_by = time.monotonic() + 2.0
        while any(scratch.iterdir()) and time.monotonic() < stop_by:
            await asyncio.sleep(0.05)
        left = list(scratch.iterdir())
    finally:
        writer.close()

    # The rest of the copy would read 11 more chunks at 0.3 s each.
    assert returned < 1.0
    assert left == []
    assert len(offsets) < chunks


@pytest.mark.parametrize("journal", ["unreadable", "directory"])
async def test_a_journal_that_is_there_and_cannot_be_opened_is_refused_as_unreadable(
    tmp_path, journal
):
    """A rollback journal this user cannot read, or a directory where the journal goes, can stand
    for an unfinished transaction whose rows are in the file, so the open refuses the store as
    unreadable before any writable connection rather than reading the file's own rows."""
    if journal == "unreadable" and os.geteuid() == 0:
        pytest.skip("root reads a file whatever its mode")
    path = tmp_path / "store.db"
    await _open_and_close(path)
    sidecar = Path(f"{path}-journal")
    if journal == "unreadable":
        _lineage_store(path, journal=True)
    else:
        sidecar.mkdir()
    before = _files(path)
    if journal == "unreadable":
        sidecar.chmod(0o000)
    db = StateDB(path)
    try:
        with pytest.raises(UnreadableStoreError, match="could not be read"):
            await db.open()
    finally:
        if journal == "unreadable":
            sidecar.chmod(0o644)
    assert db._engine is None
    assert _files(path) == before


async def test_a_store_whose_name_leaves_no_room_for_a_journal_opens(tmp_path):
    """With a 251-byte file name the store's `-journal` name passes the file system's 255-byte
    limit, so no journal can be beside it, while its `-wal` and `-shm` still fit and a store in
    write-ahead-log mode opens. The open reads no journal there, rather than refusing the store as
    one whose journal it cannot open. (Creating a store under that name needs a journal, so SQLite
    itself refuses that.)"""
    seed = tmp_path / "seed.db"
    await _open_and_close(seed)
    path = tmp_path / ("a" * 248 + ".db")
    shutil.copyfile(seed, path)
    await _open_and_close(path)
    await _open_and_close(path)
    assert _rows(path, "SELECT value FROM schema_meta WHERE key = 'lineage'") == [("lionagi",)]


@pytest.mark.parametrize("journal", ["zeroed", "truncated"])
async def test_a_journal_a_commit_zeroes_or_truncates_is_read_again_not_matched(
    tmp_path, monkeypatch, journal
):
    """In PERSIST and TRUNCATE journal modes a commit zeroes or truncates the journal instead of
    removing it, and such a journal has no nonce, so two reads of it match across a transaction that
    began and ended between them. The copy of the file taken meanwhile holds that transaction's
    uncommitted row; the open reads the store again rather than taking the row from the copy."""
    from lionhub.state import db as db_mod

    path = tmp_path / "store.db"
    await _open_and_close(path)
    Path(f"{path}-journal").write_bytes(db_mod._JOURNAL_HEADER + os.urandom(24) + bytes(480))
    real_check = db_mod._journal_has_a_header

    def committed_after_the_check(opened: str) -> bool:
        seen = real_check(opened)
        Path(f"{opened}-journal").write_bytes(bytes(512) if journal == "zeroed" else b"")
        return seen

    real_copy = db_mod._copy_store_file

    def copied_inside_a_transaction(source: str, copy: str) -> None:
        real_copy(source, copy)
        _execute(Path(copy), "UPDATE schema_meta SET value = 'manager' WHERE key = 'lineage'")

    monkeypatch.setattr(db_mod, "_journal_has_a_header", committed_after_the_check)
    monkeypatch.setattr(db_mod, "_copy_store_file", copied_inside_a_transaction)
    await _open_and_close(path)
    assert _rows(path, "SELECT value FROM schema_meta WHERE key = 'lineage'") == [("lionagi",)]


def _wal_reopened(path: Path, script: str) -> None:
    """Run *script* on a store in its log, leaving the log beside the file uncheckpointed: a
    reader holds the store open, so the writer's close does not fold the log into the file."""
    with closing(sqlite3.connect(path)) as reader:
        assert reader.execute("PRAGMA journal_mode = wal").fetchone() == ("wal",)
        with closing(sqlite3.connect(path, isolation_level=None)) as conn:
            conn.execute("PRAGMA wal_autocheckpoint = 0")
            conn.execute(script)
        assert Path(f"{path}-wal").stat().st_size > 0


async def test_a_kept_engine_reads_the_store_before_it_reuses_a_connection(tmp_path, monkeypatch):
    """An open that fails before its schema transaction keeps its engine. Its next open reads the
    store before it runs any step on a connection, so a store another writer moved to a later
    version is refused without the schema transaction or a new writable connection."""
    from lionhub.state import db as db_mod

    path = tmp_path / "kept.db"
    await _open_and_close(path)
    db = StateDB(path)
    monkeypatch.setattr(
        StateDB,
        "_refuse_newer_schema",
        lambda self, conn: _raise(RuntimeError("before the schema")),
    )
    with pytest.raises(RuntimeError, match="before the schema"):
        await db.open()
    assert db._engine is not None and not db._schema_applied
    monkeypatch.undo()
    await db._engine.dispose()
    _wal_reopened(
        path, f"UPDATE schema_meta SET value = '{int(SCHEMA_VERSION) + 1}' WHERE key = 'version'"
    )
    before = _files(path)
    connections = []
    reads = []
    real = StateDB._read_lineage_without_writing
    monkeypatch.setattr(
        StateDB, "_refuse_a_managed_store", lambda self, conn: connections.append(conn)
    )
    monkeypatch.setattr(
        StateDB,
        "_read_lineage_without_writing",
        lambda self, held: (reads.append(self.url), real(self, held))[1],
    )
    with pytest.raises(SchemaTooNewError):
        await db.open()
    assert reads, "the open read the store before its schema"
    assert connections == []
    assert db._engine is None
    assert _files(path) == before


async def _raise(exc):
    raise exc


async def test_a_kept_engine_whose_schema_committed_reads_a_replaced_store_as_an_open_does(
    tmp_path, monkeypatch
):
    """An open that fails after its schema transaction committed keeps its engine, and its next
    open runs that transaction again. Until it commits, that open's connections read the store as
    an open's do, so a store another writer put in its place is refused before a connection's
    settings change it, and left as it was."""
    path = tmp_path / "kept.db"
    db = StateDB(path)
    apply_schema = db._apply_schema

    async def fail_after_commit():
        await apply_schema()
        raise RuntimeError("after the schema")

    monkeypatch.setattr(db, "_apply_schema", fail_after_commit)
    with pytest.raises(RuntimeError, match="after the schema"):
        await db.open()
    assert db._engine is not None and db._schema_committed and not db._schema_applied
    monkeypatch.undo()
    await db._engine.dispose()
    replaced = {}

    def replaced_after_the_read(self, held) -> None:
        for name in (path.name, f"{path.name}-wal", f"{path.name}-shm"):
            (tmp_path / name).unlink(missing_ok=True)
        with closing(sqlite3.connect(path)) as conn:
            assert conn.execute("PRAGMA journal_mode = delete").fetchone() == ("delete",)
            conn.execute("CREATE TABLE app_users (id TEXT PRIMARY KEY)")
            conn.commit()
        replaced.update(_files(path))

    monkeypatch.setattr(StateDB, "_read_lineage_without_writing", replaced_after_the_read)
    with pytest.raises(UnrecognizedStoreError, match="app_users"):
        await db.open()
    assert db._engine is None
    assert _rows(path, "PRAGMA journal_mode") == [("delete",)]
    assert _files(path) == replaced


async def test_a_connection_opened_after_the_schema_is_applied_does_not_refuse_a_newer_version(
    tmp_path,
):
    """The schema transaction committed and its lineage row is written, so a version another
    writer records afterwards is refused by an open, never by an ordinary call: a connection this
    open makes later reads the store and refuses only a lineage row naming another application."""
    path = tmp_path / "applied.db"
    db = StateDB(path)
    await db.open()
    assert db._engine is not None and db._schema_applied
    await db._engine.dispose()
    _execute(
        path,
        f"UPDATE schema_meta SET value = '{int(SCHEMA_VERSION) + 1}' WHERE key = 'version';"
        "CREATE TABLE app_users (id TEXT PRIMARY KEY);",
    )
    rows = await db.fetch_all("SELECT value FROM schema_meta WHERE key = 'lineage'")
    assert rows == [{"value": "lionagi"}]
    await db.close()


async def test_a_connection_opened_after_the_open_does_not_read_the_store_tables(
    tmp_path, monkeypatch
):
    """A table another writer adds after the open is met by that writer's own connection, not by
    an ordinary call of this handle: a connection made after the schema is applied reads the
    ``schema_meta`` rows alone."""
    from lionhub.state import db as db_mod

    path = tmp_path / "added-later.db"
    db = StateDB(path)
    await db.open()
    try:
        reads = []
        real = db_mod._sqlite_store_rows

        def recording(execute, **kwargs):
            reads.append(kwargs.get("tables", True))
            return real(execute, **kwargs)

        monkeypatch.setattr(db_mod, "_sqlite_store_rows", recording)
        await db._engine.dispose()
        _execute(path, "CREATE TABLE app_users (id INTEGER PRIMARY KEY);")
        assert await db.fetch_all("SELECT value FROM schema_meta WHERE key = 'lineage'") == [
            {"value": "lionagi"}
        ]
        assert reads == [False]
    finally:
        await db.close()


async def test_a_connection_opened_after_the_open_refuses_a_foreign_lineage_row(tmp_path):
    """A lineage row written after the open reaches a connection the open makes later, which
    refuses it; the store is not migrated to it."""
    from lionhub.state import ForeignLineageError

    path = tmp_path / "foreign-later.db"
    db = StateDB(path)
    await db.open()
    try:
        await db._engine.dispose()
        _execute(
            path,
            "UPDATE schema_meta SET value = 'manager' WHERE key = 'lineage';"
            "CREATE TABLE app_users (id TEXT PRIMARY KEY);",
        )
        with pytest.raises(ForeignLineageError, match="'manager' as the application"):
            await db.fetch_all("SELECT 1")
    finally:
        await db.close()


def _frames_left_in_the_log(path: Path) -> None:
    """Commit a write to the store at *path* and close a read-only connection last: it folds
    nothing into the file, so the log keeps its frames with no connection open."""
    writer = sqlite3.connect(path, isolation_level=None)
    writer.execute("PRAGMA journal_mode = wal")
    # SQLite skips a write that leaves a row as it was, so the row changes and changes back.
    writer.execute("UPDATE schema_meta SET value = value || '.' WHERE key = 'version'")
    writer.execute("UPDATE schema_meta SET value = rtrim(value, '.') WHERE key = 'version'")
    reader = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
    reader.execute("SELECT count(*) FROM schema_meta").fetchall()
    writer.close()
    reader.close()
    assert os.path.getsize(f"{path}-wal") > 0


async def _write(db: StateDB) -> None:
    from sqlalchemy import text

    async with db.transaction() as conn:
        await conn.execute(text("UPDATE schema_meta SET value = value WHERE key = 'version'"))


@pytest.mark.parametrize(
    "open_first", [False, True], ids=["a-handle-opened-then", "a-new-connection-of-an-open-handle"]
)
def test_a_writer_connected_during_the_read_through_the_log_index_can_still_write(
    tmp_path, monkeypatch, open_first
):
    """SQLite keeps one mapping of a store's log index per process. A writable connection that
    first reads the index while the lineage read's ``readonly_shm`` connection holds the only
    mapping would share a read-only one, and every write it began would fail with "attempt to
    write a readonly database". Here one open's read through the index holds that mapping while
    a writable connection in the same process is made, by a handle opened then or by one already
    open; the two take turns, and the write lands."""
    from lionhub.state import db as db_mod

    path = tmp_path / "store.db"
    asyncio.run(_open_and_close(path))
    real_read = db_mod._read_lineage
    mapped, written = threading.Event(), threading.Event()
    held: list[str] = []

    def read_holding_the_index(uri: str):
        if "readonly_shm=1" in uri and not held:
            held.append(uri)
            with closing(sqlite3.connect(uri, uri=True)) as reader:
                reader.execute("SELECT count(*) FROM schema_meta").fetchall()
                mapped.set()
                written.wait(1)
        return real_read(uri)

    monkeypatch.setattr(db_mod, "_read_lineage", read_holding_the_index)
    failures: list[BaseException] = []

    def open_in_a_thread() -> None:
        try:
            asyncio.run(_open_and_close(path))
        except BaseException as exc:  # reported below
            failures.append(exc)

    opener = threading.Thread(target=open_in_a_thread)

    async def write_while_the_index_is_held() -> None:
        db = StateDB(path)
        try:
            if open_first:
                await db.open()
                # No connection stays open, so the write below makes a new one.
                await db._engine.dispose()
            _frames_left_in_the_log(path)
            opener.start()
            assert await asyncio.to_thread(mapped.wait, 10), "no open read through the index"
            if not open_first:
                await db.open()
            await _write(db)
        finally:
            written.set()
            await db.close()

    try:
        asyncio.run(write_while_the_index_is_held())
    finally:
        written.set()
        if opener.ident is not None:
            opener.join(30)
    assert not opener.is_alive()
    assert failures == []
