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
