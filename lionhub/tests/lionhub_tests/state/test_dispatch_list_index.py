# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""The dispatch list reads its newest rows through an index instead of sorting the outbox."""

from __future__ import annotations

import json
import sqlite3

import pytest
from sqlalchemy import event, text
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.schema import CreateIndex

from lionhub.state import db as db_mod
from lionhub.state._dispatch_reads import dispatch_rows
from lionhub.state.db import _SCHEMA_PATH, StateDB
from lionhub.state.schema_meta import dispatch_outbox
from lionhub.state.schema_migrations import MIGRATION_INDEXES

_INDEX = "idx_dispatch_outbox_created"
_SHAPE = "dispatch_outbox(created_at DESC, id)"
_ROWS = 2000
_LIMIT = 50
# Later than any wall-clock row another test leaves in a shared PostgreSQL database, so the
# newest rows the list returns are the ones this test wrote.
_FIRST_CREATED_AT = 4_000_000_000.0


def _flat_sql(sql: str) -> str:
    """Collapse whitespace and drop the space before an opening parenthesis."""
    return " ".join(sql.split()).replace(" (", "(")


def test_the_list_order_index_is_declared_alike_on_every_schema_path():
    (declared,) = (index for index in dispatch_outbox.indexes if index.name == _INDEX)
    for dialect in (sqlite.dialect(), postgresql.dialect()):
        rendered = _flat_sql(str(CreateIndex(declared).compile(dialect=dialect)))
        assert _SHAPE in rendered, (dialect.name, rendered)
    for name in ("sqlite", "postgresql"):
        statements = [_flat_sql(sql) for sql in MIGRATION_INDEXES[name] if _INDEX in sql]
        assert len(statements) == 1 and _SHAPE in statements[0], (name, statements)
    mirrored = [_flat_sql(sql) for sql in _SCHEMA_PATH.read_text().split(";") if _INDEX in sql]
    assert len(mirrored) == 1 and _SHAPE in mirrored[0], mirrored


@pytest.mark.asyncio
async def test_a_store_without_the_list_order_index_gains_it_when_opened(tmp_path):
    db_path = tmp_path / "state.db"
    async with StateDB(db_path):
        pass
    with sqlite3.connect(db_path) as conn:
        conn.execute(f"DROP INDEX {_INDEX}")
        conn.commit()

    async with StateDB(db_path):
        pass
    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = ?", (_INDEX,)
        ).fetchone()
    assert row is not None and _SHAPE in _flat_sql(row[0])


def _outer_nodes(node):
    """The plan nodes of the outer query, leaving out subqueries the plan runs per row."""
    yield node
    for child in node.get("Plans", ()):
        if child.get("Parent Relationship") not in ("SubPlan", "InitPlan"):
            yield from _outer_nodes(child)


def _assert_list_reads_the_index(conn, statement, parameters):
    if conn.dialect.name == "sqlite":
        plan = conn.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters).all()
        # Rows whose parent is 0 belong to the outer query; a subquery's steps nest under it.
        top_level = [row[3] for row in plan if row[1] == 0]
        assert any(detail.startswith("SCAN d ") and _INDEX in detail for detail in top_level), plan
        assert not any("USE TEMP B-TREE" in detail for detail in top_level), plan
        return
    raw = conn.exec_driver_sql("EXPLAIN (FORMAT JSON) " + statement, parameters).scalar_one()
    plan = json.loads(raw) if isinstance(raw, str) else raw
    outer = list(_outer_nodes(plan[0]["Plan"]))
    scans = [node for node in outer if node.get("Relation Name") == "dispatch_outbox"]
    assert [node.get("Index Name") for node in scans] == [_INDEX], json.dumps(plan, indent=2)
    assert not any(node["Node Type"] in ("Sort", "Incremental Sort") for node in outer), json.dumps(
        plan, indent=2
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["sqlite", "postgresql"])
async def test_the_unfiltered_dispatch_list_reads_the_index_without_sorting(
    backend, tmp_path, request, monkeypatch
):
    target = (
        str(tmp_path / "state.db") if backend == "sqlite" else request.getfixturevalue("pg_url")
    )
    monkeypatch.setattr(
        db_mod, "settings", db_mod.settings.model_copy(update={"LIONAGI_STATE_DB_URL": str(target)})
    )
    seeded = [
        {"id": f"list-order-{n:05d}", "created_at": _FIRST_CREATED_AT + n} for n in range(_ROWS)
    ]
    planned = []

    def plan_the_list(conn, _cursor, statement, parameters, _context, _executemany):
        if statement.startswith("SELECT d.*"):
            _assert_list_reads_the_index(conn, statement, parameters)
            planned.append(statement)

    async with StateDB() as db:
        try:
            async with db._tx() as conn:
                await conn.execute(
                    text(
                        "INSERT INTO dispatch_outbox "
                        "(id, kind, deliver_to, payload, status, next_attempt_at, created_at) "
                        "VALUES (:id, 'probe', 'test', '{}', 'delivered', :created_at, :created_at)"
                    ),
                    seeded,
                )
            async with db._tx() as conn:
                await conn.execute(text("ANALYZE dispatch_outbox"))
            event.listen(db._engine.sync_engine, "before_cursor_execute", plan_the_list)
            try:
                async with db._tx() as conn:
                    rows = await dispatch_rows(conn, limit=_LIMIT)
            finally:
                event.remove(db._engine.sync_engine, "before_cursor_execute", plan_the_list)
        finally:
            async with db._tx() as conn:
                await conn.execute(text("DELETE FROM dispatch_outbox WHERE id LIKE 'list-order-%'"))

    assert len(planned) == 1
    newest = sorted(seeded, key=lambda row: row["created_at"], reverse=True)[:_LIMIT]
    assert [row["id"] for row in rows] == [row["id"] for row in newest]
