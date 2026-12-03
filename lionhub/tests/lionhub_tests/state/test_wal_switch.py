# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Many connections opening one new store file at the same moment.

Two connections that both switch a new file to WAL can each hold the shared lock the other
has to wait out, and SQLite refuses one of them at once rather than calling its busy handler.
The engine asks that connection again, and the second ask waits like any other statement.
"""

import asyncio
import sqlite3

import pytest
import sqlalchemy as sa

from lionhub.state import engine as engine_mod


class _Cursor:
    """Answers the WAL switch, raising the queued errors first."""

    def __init__(self, errors):
        self.errors = list(errors)
        self.calls = 0

    def execute(self, sql):
        assert sql == "PRAGMA journal_mode = WAL"
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)

    def fetchone(self):
        return ("WAL",)


def _locked():
    return sqlite3.OperationalError("database is locked")


def test_a_refused_switch_is_asked_again():
    cursor = _Cursor([_locked()])
    assert engine_mod._switch_to_wal(cursor) == "wal"
    assert cursor.calls == 2


def test_any_other_error_is_raised_at_once():
    cursor = _Cursor([sqlite3.OperationalError("disk I/O error")])
    with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
        engine_mod._switch_to_wal(cursor)
    assert cursor.calls == 1


def test_the_last_refusal_is_raised():
    cursor = _Cursor([_locked() for _ in range(engine_mod._WAL_SWITCH_ATTEMPTS)])
    with pytest.raises(sqlite3.OperationalError, match="database is locked"):
        engine_mod._switch_to_wal(cursor)
    assert cursor.calls == engine_mod._WAL_SWITCH_ATTEMPTS


async def test_sixteen_engines_open_one_new_store_file_together(tmp_path):
    async def journal_mode(engine):
        async with engine.connect() as conn:
            return await conn.scalar(sa.text("PRAGMA journal_mode"))

    for round_number in range(120):
        url = f"sqlite+aiosqlite:///{tmp_path / f'store-{round_number}.db'}"
        engines = [engine_mod.make_engine(url) for _ in range(16)]
        try:
            # Every open is awaited before the engines are disposed, a refused one included.
            modes = await asyncio.gather(
                *(journal_mode(engine) for engine in engines), return_exceptions=True
            )
        finally:
            await asyncio.gather(*(engine.dispose() for engine in engines))
        assert [str(mode) for mode in modes] == ["wal"] * 16
