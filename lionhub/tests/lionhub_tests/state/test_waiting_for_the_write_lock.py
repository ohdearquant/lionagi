# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""A connection waiting for the write lock while the writer runs on the same event loop.

A connection that waits for the write lock holds its own connection lock for the whole wait.
A statement that failed while it ran stays in use until it is reset again, and that reset takes
the same connection lock. If the failed statement's cursor was left to the garbage collector, a
collection on the event loop thread waited for that lock, so the loop stopped, the writer could
not commit, and the waiting connection gave up with "database is locked". These arms run a
collection on the loop while a connection waits, the way a collection can start at any point.
"""

import asyncio
import gc
import sqlite3

import aiosqlite
import pytest
import sqlalchemy as sa
from sqlalchemy import text

from lionhub.state import engine as engine_mod
from lionhub.state.db import StateDB

# Long enough that a stopped loop is unmistakable, short enough that a regression fails fast.
_BUSY_TIMEOUT_MS = 3000


def _without_automatic_collection():
    """Hold automatic collection off so the arm decides when a collection runs."""
    was_enabled = gc.isenabled()
    gc.disable()
    return was_enabled


async def test_a_failed_call_on_a_driver_cursor_closes_it(tmp_path):
    """The fix rides on the driver: its cursor() and the cursor's _execute must still be the
    route a statement takes. A driver release that bypasses them fails here, by name."""
    engine = engine_mod.make_engine(f"sqlite+aiosqlite:///{tmp_path / 'store.db'}")
    try:
        async with engine.connect() as conn:
            conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
            await conn.exec_driver_sql("CREATE TABLE probe (x INTEGER NOT NULL)")
            driver = (await conn.get_raw_connection()).driver_connection
            cursor = await driver.cursor()
            assert isinstance(cursor, aiosqlite.Cursor)
            with pytest.raises(sqlite3.IntegrityError):
                await cursor.execute("INSERT INTO probe (x) VALUES (NULL)")
            try:
                await cursor.execute("SELECT 1")
            except sqlite3.ProgrammingError as exc:
                assert "closed cursor" in str(exc)
            else:
                pytest.fail(
                    "a failed statement left its aiosqlite cursor open: the installed aiosqlite"
                    " no longer routes cursor calls through Cursor._execute, or Connection.cursor"
                    " no longer returns the cursor class the state engine swaps in, so a cursor"
                    " left open by a failed statement can stop the event loop again when it is"
                    " collected"
                )
    finally:
        await engine.dispose()


async def test_a_failed_statement_does_not_stop_the_loop_while_its_connection_waits(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(engine_mod, "SQLITE_BUSY_TIMEOUT_MS", _BUSY_TIMEOUT_MS)
    url = f"sqlite+aiosqlite:///{tmp_path / 'store.db'}"
    writer_engine = engine_mod.make_engine(url)
    waiter_engine = engine_mod.make_engine(url)
    was_enabled = _without_automatic_collection()
    try:
        async with writer_engine.connect() as writer, waiter_engine.connect() as waiter:
            writer = await writer.execution_options(isolation_level="AUTOCOMMIT")
            waiter = await waiter.execution_options(isolation_level="AUTOCOMMIT")
            await waiter.exec_driver_sql("CREATE TABLE probe (x INTEGER NOT NULL)")
            # Fails while it runs, after it was prepared: the statement stays in use.
            try:
                await waiter.exec_driver_sql("INSERT INTO probe (x) VALUES (NULL)")
            except sa.exc.IntegrityError:
                pass
            else:
                raise AssertionError("the NOT NULL insert was accepted")

            await writer.exec_driver_sql("BEGIN IMMEDIATE")
            await writer.exec_driver_sql("INSERT INTO probe (x) VALUES (1)")
            waiting = asyncio.ensure_future(waiter.exec_driver_sql("BEGIN IMMEDIATE"))
            await asyncio.sleep(0.3)
            assert not waiting.done(), "the second BEGIN IMMEDIATE did not wait for the writer"
            gc.collect()
            await writer.exec_driver_sql("COMMIT")

            await waiting  # raised "database is locked" when the collection stopped the loop
            await waiter.exec_driver_sql("INSERT INTO probe (x) VALUES (2)")
            await waiter.exec_driver_sql("COMMIT")
            rows = (await writer.exec_driver_sql("SELECT x FROM probe ORDER BY x")).all()
        assert [row[0] for row in rows] == [1, 2]
    finally:
        if was_enabled:
            gc.enable()
        await asyncio.gather(writer_engine.dispose(), waiter_engine.dispose())


async def test_a_store_opens_while_a_writer_on_the_same_loop_holds_the_write_lock(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(engine_mod, "SQLITE_BUSY_TIMEOUT_MS", _BUSY_TIMEOUT_MS)
    path = tmp_path / "state.db"
    async with StateDB(path):
        pass  # the schema is current from here on

    async def open_and_read():
        async with StateDB(path) as db:
            return await db.fetch_all("SELECT x FROM probe ORDER BY x")

    was_enabled = _without_automatic_collection()
    try:
        async with StateDB(path) as writer:
            await writer.execute("CREATE TABLE probe (x INTEGER NOT NULL)")
            async with writer.transaction() as conn:
                await conn.execute(text("INSERT INTO probe (x) VALUES (1)"))
                opening = asyncio.ensure_future(open_and_read())
                await asyncio.sleep(0.3)
                assert not opening.done(), "the open did not wait for the writer"
                gc.collect()
            assert await opening == [{"x": 1}]
    finally:
        if was_enabled:
            gc.enable()
