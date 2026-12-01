# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""A pre-rebuild backup must refuse rather than copy a partially checkpointed store.

`PRAGMA wal_checkpoint(TRUNCATE)` asks for a full checkpoint and reports whether
it got one. Where it does not, committed transactions are still in the `-wal`
sidecar, and the main database file on its own is a rollback artifact predating
them. Copying anyway produces a backup that restores cleanly while silently
missing data, on the one path whose entire purpose is being able to go back.
"""

import asyncio
from pathlib import Path
from unittest.mock import Mock

import pytest

from lionhub.state import db as db_module
from lionhub.state import engine
from lionhub.state.db import BackupNotTrustworthyError, StateDB

pytestmark = pytest.mark.asyncio


async def _seeded_db(tmp_path: Path) -> StateDB:
    db = StateDB(path=tmp_path / "state.db")
    await db.open()
    async with db.transaction() as conn:
        await conn.exec_driver_sql("DROP TABLE definitions")
        await conn.exec_driver_sql(
            "CREATE TABLE definitions (id TEXT PRIMARY KEY, kind TEXT "
            "CHECK (kind IN ('agent', 'playbook')))"
        )
    return db


def _backups(tmp_path: Path) -> list[Path]:
    return sorted(tmp_path.glob("state.db.pre-*.bak"))


@pytest.mark.parametrize(
    "timeout_ms",
    [0, 250],
    ids=["zero-wait", "one-budget"],
)
async def test_backup_refuses_when_the_checkpoint_reports_busy(tmp_path, monkeypatch, timeout_ms):
    monkeypatch.setattr(engine, "SQLITE_BUSY_TIMEOUT_MS", timeout_ms)
    db = await _seeded_db(tmp_path)
    try:
        budget = timeout_ms / 1000
        elapsed = 0.0
        drivers = []
        delays = []

        async def advance_clock(delay):
            nonlocal elapsed
            assert delay > 0
            delays.append(delay)
            elapsed += delay

        async def _busy(sql, *, fetch, driver):
            assert not drivers or elapsed < budget, "checkpoint retried after the deadline"
            assert sql == "PRAGMA wal_checkpoint(TRUNCATE)" and fetch
            assert await driver.execute_fetchall("PRAGMA busy_timeout") == [(0,)]
            drivers.append(driver)
            return (1, 7, 3)

        # Clock reads hold the last value. Only a retry sleep advances simulated time.
        with monkeypatch.context() as patch:
            patch.setattr(db_module, "time", Mock(wraps=db_module.time, monotonic=lambda: elapsed))
            patch.setattr(db_module, "asyncio", Mock(wraps=db_module.asyncio, sleep=advance_clock))
            patch.setattr(db, "_raw_sqlite_exec", _busy)
            # Use the real loop clock to catch a retry that never advances the fake clock.
            with pytest.raises(BackupNotTrustworthyError, match="busy=1"):
                await asyncio.wait_for(db._backup_before_rebuild("definitions"), timeout=20)

        assert drivers and all(driver is drivers[0] for driver in drivers)
        if timeout_ms:
            # Short polls, not one wait for the whole budget: about one attempt per 25 ms.
            assert max(delays) <= 0.025
            assert len(drivers) >= round(budget / 0.025)
            assert elapsed == pytest.approx(budget, rel=0, abs=1e-9)
        else:
            assert len(drivers) == 1
            assert delays == []
            assert elapsed == 0
        assert await drivers[0].execute_fetchall("PRAGMA busy_timeout") == [(timeout_ms,)]
        assert _backups(tmp_path) == [], "a backup file was written despite the refusal"
    finally:
        await db.close()


async def test_backup_refuses_when_pages_are_left_uncheckpointed(tmp_path, monkeypatch):
    """busy=0 is not on its own a complete checkpoint.

    A checkpoint can report that it did not block and still leave frames behind,
    so the page counts are the check and the busy flag alone is not.
    """
    db = await _seeded_db(tmp_path)
    try:

        async def _partial(sql, *, fetch, driver):
            return (0, 9, 4)

        monkeypatch.setattr(db, "_raw_sqlite_exec", _partial)

        with pytest.raises(BackupNotTrustworthyError):
            await db._backup_before_rebuild("definitions")

        assert _backups(tmp_path) == []
    finally:
        await db.close()


async def test_backup_proceeds_on_a_complete_checkpoint(tmp_path, monkeypatch):
    """Control: the gate refuses partial checkpoints, not every checkpoint.

    Without this the two tests above would pass against a backup path that had
    simply been broken outright.
    """
    db = await _seeded_db(tmp_path)
    try:

        async def _complete(sql, *, fetch, driver):
            return (0, 5, 5)

        monkeypatch.setattr(db, "_raw_sqlite_exec", _complete)

        await db._backup_before_rebuild("definitions")

        assert len(_backups(tmp_path)) == 1, "a complete checkpoint must still back up"
    finally:
        await db.close()


async def test_backup_proceeds_on_a_real_checkpoint(tmp_path):
    """Second control, unmocked: the real pragma against a real store passes.

    The three tests above all replace the raw pragma result, so together they cannot say
    whether a genuine checkpoint satisfies the predicate. If real sqlite
    returned something the gate rejects, every rebuild would refuse.
    """
    db = await _seeded_db(tmp_path)
    try:
        await db._backup_before_rebuild("definitions")
        assert len(_backups(tmp_path)) == 1
    finally:
        await db.close()


async def test_backup_refuses_when_the_checkpoint_read_returns_no_row(tmp_path, monkeypatch):
    """A checkpoint that cannot be read is not a checkpoint that passed.

    An absent result says nothing about whether the WAL was folded into the database.
    """
    db = await _seeded_db(tmp_path)
    try:

        async def _no_row(sql, *, fetch, driver):
            return None

        monkeypatch.setattr(db, "_raw_sqlite_exec", _no_row)

        with pytest.raises(BackupNotTrustworthyError) as excinfo:
            await db._backup_before_rebuild("definitions")

        assert "no row" in str(excinfo.value)
        assert _backups(tmp_path) == [], "a backup file was written despite the refusal"
    finally:
        await db.close()
