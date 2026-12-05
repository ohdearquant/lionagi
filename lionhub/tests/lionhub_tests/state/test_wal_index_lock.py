# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Each store file has its own log-index lock, so one store's wait does not hold up another."""

from __future__ import annotations

import asyncio
import sqlite3
import threading
import time
from pathlib import Path

import pytest


def _store(path: Path) -> Path:
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE t (x INTEGER)")
    conn.commit()
    conn.close()
    return path


async def _connect(path: Path) -> None:
    from lionhub.state.engine import make_engine

    engine = make_engine(f"sqlite+aiosqlite:///{path}")
    try:
        async with engine.connect() as conn:
            await conn.exec_driver_sql("SELECT 1")
    finally:
        await engine.dispose()


# The lock of a store


def test_every_path_to_one_store_file_gets_one_lock(tmp_path):
    from lionhub.state.engine import wal_index_lock

    store = _store(tmp_path / "a.db")
    link = tmp_path / "link.db"
    link.symlink_to(store)

    lock = wal_index_lock(str(store))
    assert wal_index_lock(str(link)) is lock
    assert wal_index_lock(f"file:{store}?mode=rwc", uri=True) is lock
    assert wal_index_lock(f"file://{store}#ignored", uri=True) is lock


def test_a_file_created_after_its_lock_was_given_keeps_that_lock(tmp_path):
    from lionhub.state.engine import wal_index_lock

    path = tmp_path / "new.db"
    lock = wal_index_lock(str(path))
    _store(path)
    link = tmp_path / "link.db"
    link.symlink_to(path)

    assert wal_index_lock(str(path)) is lock
    assert wal_index_lock(str(link)) is lock


def test_two_store_files_get_two_locks(tmp_path):
    from lionhub.state.engine import wal_index_lock

    a = _store(tmp_path / "a.db")
    b = _store(tmp_path / "b.db")
    assert wal_index_lock(str(a)) is not wal_index_lock(str(b))


@pytest.mark.parametrize(
    ("filename", "uri"),
    [
        (":memory:", False),
        ("", False),
        ("file::memory:?cache=shared", True),
        ("file:x?mode=memory", True),
    ],
    ids=["memory", "temporary", "memory-uri", "memory-mode"],
)
def test_a_database_without_a_file_gets_a_lock_of_its_own(filename, uri):
    from lionhub.state.engine import wal_index_lock

    assert wal_index_lock(filename, uri=uri) is not wal_index_lock(filename, uri=uri)


def test_the_map_forgets_a_store_once_nothing_holds_its_lock(tmp_path):
    import gc

    from lionhub.state import engine as engine_mod

    gc.collect()
    before = len(engine_mod._WAL_INDEX_LOCKS)
    locks = [
        engine_mod.wal_index_lock(str(_store(tmp_path / f"scratch-{i}.db"))) for i in range(50)
    ]
    # Each store is entered under its path and under its file.
    assert len(engine_mod._WAL_INDEX_LOCKS) >= before + 100
    del locks
    gc.collect()
    assert len(engine_mod._WAL_INDEX_LOCKS) <= before


# Every site that takes a store's lock reaches the same one


class _Guard:
    """The least a compatibility engine needs of its guard."""

    def configure(self, dbapi_conn, connection_record) -> None:
        pass

    def install(self, sync_engine) -> None:
        pass


async def _connect_with(engine) -> None:
    try:
        async with engine.connect() as conn:
            await conn.exec_driver_sql("SELECT 1")
    finally:
        await engine.dispose()


@pytest.mark.parametrize("form", ["plain", "relative", "uri-with-query"])
def test_the_lineage_read_and_both_connect_listeners_take_one_lock(tmp_path, monkeypatch, form):
    """The lineage read in db.py names the store's lock from the file name it reads off the URL,
    and the connect listeners of make_engine and make_compatibility_engine name it from the URL
    again, each on its own. Every form a store's URL can take brings all three to one lock."""
    from lionhub.state import db as db_mod
    from lionhub.state import engine as engine_mod

    store = tmp_path / "store.db"
    # Frames left in the write-ahead log, so the lineage read takes the lock to read through it.
    keeper = sqlite3.connect(store, isolation_level=None)
    keeper.execute("PRAGMA journal_mode = WAL")
    keeper.execute("PRAGMA wal_autocheckpoint = 0")
    keeper.execute("CREATE TABLE t (x INTEGER)")
    keeper.execute("INSERT INTO t VALUES (1)")
    monkeypatch.chdir(tmp_path)
    url = {
        "plain": f"sqlite+aiosqlite:///{store}",
        "relative": "sqlite+aiosqlite:///store.db",
        "uri-with-query": f"sqlite+aiosqlite:///file:{store}?mode=rwc&uri=true",
    }[form]

    taken: list[tuple[str, object]] = []
    take = engine_mod._take_wal_index_lock

    def take_and_record(lock):
        taken.append(("listener", lock))
        take(lock)

    lineage_lock = db_mod.wal_index_lock

    def lineage_lock_recorded(filename, *, uri=False):
        lock = lineage_lock(filename, uri=uri)
        taken.append(("lineage", lock))
        return lock

    monkeypatch.setattr(engine_mod, "_take_wal_index_lock", take_and_record)
    monkeypatch.setattr(db_mod, "wal_index_lock", lineage_lock_recorded)
    # What the read makes of the rows comes after the lock and is not the question here.
    monkeypatch.setattr(db_mod.StateDB, "_refuse_unless_native", lambda self, current: None)
    try:
        db_mod.StateDB(url)._read_lineage_without_writing(())
        asyncio.run(_connect_with(engine_mod.make_engine(url)))
        asyncio.run(_connect_with(engine_mod.make_compatibility_engine(url, _Guard())))
    finally:
        keeper.close()

    sites = [site for site, _ in taken]
    assert sites.count("lineage") == 1 and sites.count("listener") >= 2, sites
    assert all(lock is taken[0][1] for _, lock in taken), taken
    assert taken[0][1] is engine_mod.wal_index_lock(str(store))


# A store whose file cannot be named from its URL


@pytest.mark.parametrize(
    "url",
    ["sqlite+aiosqlite://user:hunter2@host/x.db", "sqlite+aiosqlite:///x.db?timeout=soon"],
    ids=["host-and-credentials", "option-of-the-wrong-type"],
)
def test_an_unnamed_store_shares_the_fallback_lock_and_is_logged_once(monkeypatch, caplog, url):
    from lionhub.state import engine as engine_mod

    monkeypatch.setattr(engine_mod, "_UNNAMED_STORES_LOGGED", set())
    with caplog.at_level("WARNING", logger="lionagi.state.engine"):
        first = engine_mod._wal_index_lock_for_url(url)
        again = engine_mod._wal_index_lock_for_url(url)
    assert first is again is engine_mod._UNNAMED_STORE_LOCK
    (record,) = [r for r in caplog.records if "could not be read from its URL" in r.getMessage()]
    assert engine_mod.mask_db_url(url) in record.getMessage()
    assert "hunter2" not in record.getMessage()


def test_each_unnamed_store_is_logged_once_of_its_own(monkeypatch, caplog):
    from lionhub.state import engine as engine_mod

    monkeypatch.setattr(engine_mod, "_UNNAMED_STORES_LOGGED", set())
    with caplog.at_level("WARNING", logger="lionagi.state.engine"):
        for url in (
            "sqlite+aiosqlite://a/x.db",
            "sqlite+aiosqlite://b/x.db",
            "sqlite+aiosqlite://a/x.db",
        ):
            engine_mod._wal_index_lock_for_url(url)
    logged = [r for r in caplog.records if "could not be read from its URL" in r.getMessage()]
    assert len(logged) == 2


def test_an_unexpected_error_naming_the_store_is_not_taken_for_an_unnamed_store(monkeypatch):
    from sqlalchemy.dialects.sqlite.aiosqlite import SQLiteDialect_aiosqlite

    from lionhub.state import engine as engine_mod

    def broken(self, url):
        raise RuntimeError("broken on purpose")

    monkeypatch.setattr(SQLiteDialect_aiosqlite, "create_connect_args", broken)
    with pytest.raises(RuntimeError, match="broken on purpose"):
        engine_mod._wal_index_lock_for_url("sqlite+aiosqlite:///x.db")


def test_the_lock_is_held_for_the_block_and_released_when_it_raises(tmp_path):
    from lionhub.state import engine as engine_mod

    store = _store(tmp_path / "a.db")
    lock = engine_mod.wal_index_lock(str(store))
    with pytest.raises(KeyError):
        with engine_mod._holding_wal_index_lock(f"sqlite+aiosqlite:///{store}"):
            assert lock.locked()
            raise KeyError("inside")
    assert not lock.locked()


# What the lock holds up


def test_a_connection_to_one_store_does_not_wait_while_another_stores_lock_is_held(tmp_path):
    from lionhub.state.engine import wal_index_lock

    a = _store(tmp_path / "a.db")
    b = _store(tmp_path / "b.db")
    lock = wal_index_lock(str(a))
    lock.acquire()
    a_done = threading.Event()

    def connect_to_a() -> None:
        asyncio.run(_connect(a))
        a_done.set()

    to_a = threading.Thread(target=connect_to_a)
    try:
        to_a.start()
        asyncio.run(asyncio.wait_for(_connect(b), timeout=10))
        # The control: a connection to A itself still waits for A's lock.
        assert not a_done.wait(0.3)
    finally:
        lock.release()
        to_a.join(30)
    assert a_done.is_set()


def test_a_store_locked_by_another_connection_does_not_hold_up_another_store(tmp_path, monkeypatch):
    """A connection opening a store that is not yet in WAL mode, while another connection holds
    an exclusive lock on it, waits out its busy timeout on each attempt to switch the store to
    WAL, holding that store's log-index lock all the while. A connection to another store in the
    same process goes ahead."""
    from lionhub.state import engine as engine_mod

    monkeypatch.setattr(engine_mod, "SQLITE_BUSY_TIMEOUT_MS", 300)
    a = _store(tmp_path / "a.db")
    b = _store(tmp_path / "b.db")
    holder = sqlite3.connect(a, isolation_level=None)
    holder.execute("BEGIN EXCLUSIVE")

    async def both() -> tuple[float, float]:
        async def timed(path: Path) -> float:
            start = time.perf_counter()
            try:
                await _connect(path)
            except sqlite3.OperationalError:
                pass
            except Exception as exc:  # SQLAlchemy wraps the driver's error
                if "database is locked" not in str(exc):
                    raise
            return time.perf_counter() - start

        to_a = asyncio.ensure_future(timed(a))
        await asyncio.sleep(0.1)  # the connection to A is waiting under A's lock by now
        b_seconds = await timed(b)
        return await to_a, b_seconds

    try:
        a_seconds, b_seconds = asyncio.run(both())
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert a_seconds >= 0.9, a_seconds  # three switch attempts, each waiting out 300 ms at least
    assert b_seconds < a_seconds / 3, (a_seconds, b_seconds)
