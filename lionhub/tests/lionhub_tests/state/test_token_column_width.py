# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Token counts and token budgets hold values above 2**31 - 1 on both backends."""

from __future__ import annotations

from contextlib import AsyncExitStack
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.engine import make_url

from lionhub.state.db import StateDB
from lionhub.state.schema_meta import metadata
from lionhub.state.schema_migrations import BIGINT_COLUMNS

from .conftest import _manage_runner_database

_TOKEN_COLUMNS = {
    ("sessions", "input_tokens"),
    ("sessions", "output_tokens"),
    ("schedules", "budget_tokens"),
}
# Integer columns of the same tables that stay 32-bit on PostgreSQL.
_NARROW_COLUMNS = {("sessions", "num_turns"), ("schedules", "max_runs")}
_ABOVE_INT4 = 5_000_000_000


def _declared_types(dialect) -> dict[tuple[str, str], str]:
    return {
        (table, column): metadata.tables[table].c[column].type.compile(dialect=dialect)
        for table, column in _TOKEN_COLUMNS | _NARROW_COLUMNS
    }


def test_token_columns_are_bigint_on_postgresql_and_integer_on_sqlite():
    pg = _declared_types(postgresql.dialect())
    lite = _declared_types(sqlite.dialect())
    for key in _TOKEN_COLUMNS:
        assert pg[key] == "BIGINT", key
        assert lite[key] == "INTEGER", key
    for key in _NARROW_COLUMNS:
        assert pg[key] == "INTEGER", key
        assert lite[key] == "INTEGER", key


def test_every_column_wider_on_postgresql_is_widened_on_an_existing_store():
    """The open widens only the columns named in BIGINT_COLUMNS, so a column declared
    BIGINT on PostgreSQL but left out would stay 32-bit on a store that predates it."""
    pg, lite = postgresql.dialect(), sqlite.dialect()
    declared = {
        (table.name, column.name)
        for table in metadata.sorted_tables
        for column in table.columns
        if column.type.compile(dialect=pg) == "BIGINT"
        and column.type.compile(dialect=lite) == "INTEGER"
    }
    widened = {(table, column) for table, columns in BIGINT_COLUMNS.items() for column in columns}
    assert declared == widened


async def _postgres_column_types(db: StateDB) -> dict[tuple[str, str], str]:
    async with db.transaction() as conn:
        rows = await conn.execute(
            text(
                "SELECT table_name, column_name, udt_name FROM information_schema.columns "
                "WHERE table_schema = current_schema() "
                "AND table_name IN ('sessions', 'schedules') "
                "AND column_name IN ('input_tokens', 'output_tokens', 'budget_tokens', "
                "'num_turns', 'max_runs')"
            )
        )
        return {(table, column): udt for table, column, udt in rows}


_POSTGRES_TYPES = {key: "int8" for key in _TOKEN_COLUMNS} | {key: "int4" for key in _NARROW_COLUMNS}


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["sqlite", "postgresql"])
async def test_an_existing_store_holds_token_counts_above_32_bits(backend, tmp_path, request):
    async with AsyncExitStack() as cleanup:
        if backend == "postgresql":
            admin = request.getfixturevalue("pg_url")
            database = make_url(admin).set(database=f"token_width_{uuid4().hex}")
            target = database.render_as_string(hide_password=False)
            assert await _manage_runner_database(admin, target, create=True)
            cleanup.push_async_callback(_manage_runner_database, admin, target, create=False)
        else:
            target = f"sqlite+aiosqlite:///{tmp_path / 'tokens.db'}"

        created = StateDB(url=target)
        async with created:
            if backend == "postgresql":
                assert await _postgres_column_types(created) == _POSTGRES_TYPES
                # Stand in for a store created while these columns were 32-bit.
                async with created.transaction() as conn:
                    await conn.execute(
                        text(
                            "ALTER TABLE sessions ALTER COLUMN input_tokens TYPE integer, "
                            "ALTER COLUMN output_tokens TYPE integer"
                        )
                    )
                    await conn.execute(
                        text("ALTER TABLE schedules ALTER COLUMN budget_tokens TYPE integer")
                    )
                narrowed = await _postgres_column_types(created)
                assert {narrowed[key] for key in _TOKEN_COLUMNS} == {"int4"}

        # The next writable open widens the store again, before any write.
        reopened = StateDB(url=target)
        async with reopened:
            if backend == "postgresql":
                assert await _postgres_column_types(reopened) == _POSTGRES_TYPES
            async with reopened.transaction() as conn:
                await conn.execute(
                    text("INSERT INTO progressions (id, created_at) VALUES ('p', 1.0)")
                )
                await conn.execute(
                    text(
                        "INSERT INTO sessions "
                        "(id, created_at, updated_at, progression_id, input_tokens, output_tokens) "
                        "VALUES ('s', 1.0, 1.0, 'p', :tokens, :tokens)"
                    ),
                    {"tokens": _ABOVE_INT4},
                )
            async with reopened.transaction() as conn:
                stored = (
                    await conn.execute(
                        text("SELECT input_tokens, output_tokens FROM sessions WHERE id = 's'")
                    )
                ).one()
        assert tuple(stored) == (_ABOVE_INT4, _ABOVE_INT4)

        # A widened store is left alone by the open after it.
        again = StateDB(url=target)
        async with again:
            if backend == "postgresql":
                assert await _postgres_column_types(again) == _POSTGRES_TYPES
