# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Catalog reads use bound keyset queries and leave each row's JSON undecoded."""

from __future__ import annotations

import sqlite3
import uuid
from contextlib import asynccontextmanager, closing

import pytest
from sqlalchemy import text

from lionhub.state.db import (
    StateDB,
    _get_engine_catalog_row,
    _get_engine_def_for_update_in_tx,
    _list_engine_catalog_rows,
)


async def _insert(db: StateDB, *, def_id, name: str, kind: str, options) -> None:
    option_value = (
        "CAST(CAST(:options AS TEXT) AS JSON)" if db.dialect == "postgresql" else ":options"
    )
    statement = (
        "INSERT INTO engine_defs "
        "(id, name, kind, model, max_depth, max_agents, options, description, created_at, updated_at) "
        "VALUES (:id, :name, :kind, :model, :max_depth, :max_agents, "
        + option_value
        + ", :description, :created_at, :updated_at)"
    )
    async with db._tx() as conn:
        await conn.execute(
            text(statement),
            {
                "id": def_id,
                "name": name,
                "kind": kind,
                "model": "test-model",
                "max_depth": 3,
                "max_agents": 4,
                "options": options,
                "description": "preserved",
                "created_at": 10.0,
                "updated_at": 20.0,
            },
        )


async def _raw_rows(db: StateDB):
    async with db._read() as conn:
        rows = (
            (await conn.execute(text("SELECT * FROM engine_defs ORDER BY name"))).mappings().all()
        )
    return [dict(row) for row in rows]


async def test_sqlite_catalog_keysets_are_bounded_filtered_and_read_only(tmp_path):
    special = "quote' / % _ ? 雪"
    long_id = "z" * 5000
    async with StateDB(tmp_path / "catalog.db") as db:
        for def_id, name, kind in [
            ("", "empty", "alpha"),
            ("a", "first", "alpha"),
            (special, "special", "beta"),
            (long_id, "long", "alpha"),
        ]:
            await _insert(db, def_id=def_id, name=name, kind=kind, options='{"ok": true}')
        before = await _raw_rows(db)
        async with db._read() as conn:
            schema_version = (await conn.execute(text("PRAGMA schema_version"))).scalar_one()

        first = await _list_engine_catalog_rows(db, kind=None, after=None, limit=1)
        assert [row["id"] for row in first] == [""]
        after_empty = await _list_engine_catalog_rows(db, kind=None, after="", limit=2)
        assert [row["id"] for row in after_empty] == ["a", special]
        last = await _list_engine_catalog_rows(db, kind=None, after=special, limit=2)
        assert [row["id"] for row in last] == [long_id]
        assert [
            row["id"]
            for row in await _list_engine_catalog_rows(db, kind="alpha", after="", limit=10)
        ] == ["a", long_id]
        assert (
            await _list_engine_catalog_rows(db, kind="alpha' OR 1=1 --", after=None, limit=9) == []
        )
        assert await _list_engine_catalog_rows(db, kind=None, after=long_id, limit=1) == []
        assert (await _get_engine_catalog_row(db, ""))["name"] == "empty"
        assert (await _get_engine_catalog_row(db, special))["name"] == "special"
        assert (await _get_engine_catalog_row(db, long_id))["name"] == "long"
        assert await _get_engine_catalog_row(db, "missing' OR 1=1 --") is None
        assert await _raw_rows(db) == before
        async with db._read() as conn:
            assert (
                await conn.execute(text("PRAGMA schema_version"))
            ).scalar_one() == schema_version


async def test_sqlite_raw_options_preserve_malformed_deep_and_binary_values(tmp_path):
    malformed = '{"private": broken'
    deep = "[" * 1200 + "0" + "]" * 1200
    binary = b"\x00\xffbad"
    async with StateDB(tmp_path / "raw.db") as db:
        for def_id, raw in [("a", malformed), ("b", deep), ("c", binary)]:
            await _insert(db, def_id=def_id, name=def_id, kind="raw", options=raw)
        before = await _raw_rows(db)
        rows = await _list_engine_catalog_rows(db, kind="raw", after=None, limit=10)
        assert [(row["id"], row["options"]) for row in rows] == [
            ("a", malformed),
            ("b", deep),
            ("c", binary),
        ]
        assert (await _get_engine_catalog_row(db, "b"))["options"] == deep
        assert await _raw_rows(db) == before


async def test_sqlite_http_catalog_depth_and_number_boundaries(tmp_path, monkeypatch):
    """A decodable invalid mapping and undecodable rows leave a valid neighbor readable."""
    pytest.importorskip("fastapi", reason="studio extra not installed")
    httpx = pytest.importorskip("httpx", reason="httpx not installed")

    import lionagi_studio.services.engine_defs as engine_defs
    from lionagi_studio.app import create_app

    db_path = tmp_path / "catalog-http.db"
    monkeypatch.setattr(engine_defs, "StateDB", lambda: StateDB(db_path))
    monkeypatch.setattr(engine_defs, "state_db_known_absent", lambda: False)
    async with StateDB(db_path) as db:
        for row_id, raw in [
            ("a-depth32", '{"nested":' + "[" * 31 + "0" + "]" * 31 + "}"),
            ("b-depth33", '{"nested":' + "[" * 32 + "0" + "]" * 32 + "}"),
            ("c-992nested", '{"nested":' + "[" * 992 + "0" + "]" * 992 + "}"),
            ("d-huge-number", '{"nested":1e1000}'),
            ("e-valid", '{"export_dir":"safe"}'),
        ]:
            await _insert(db, def_id=row_id, name=row_id, kind="research", options=raw)
        before = await _raw_rows(db)
        transport = httpx.ASGITransport(app=create_app())
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8765"
        ) as client:
            response = await client.get("/api/engine-catalog/presets", params={"kind": "research"})
            assert response.status_code == 200, response.text
            rows = {row["id"]: row for row in response.json()["items"]}
            assert set(rows) == {
                "a-depth32",
                "b-depth33",
                "c-992nested",
                "d-huge-number",
                "e-valid",
            }

            at_bound = rows["a-depth32"]
            assert at_bound["availability"] == "unavailable"
            assert at_bound["reasons"] == ["options_invalid"]
            assert at_bound["options"] is None
            assert at_bound["stored_option_keys"] == ["nested"]
            assert at_bound["unused_option_keys"] == ["nested"]
            assert at_bound["missing_option_keys"] == []
            assert at_bound["invalid_option_keys"] == ["nested"]

            for row_id in ("b-depth33", "c-992nested", "d-huge-number"):
                row = rows[row_id]
                assert row["availability"] == "unavailable"
                assert row["reasons"] == ["options_undecodable"]
                assert row["options"] is None
                for key in (
                    "stored_option_keys",
                    "unused_option_keys",
                    "missing_option_keys",
                    "invalid_option_keys",
                ):
                    assert row[key] is None

            valid = rows["e-valid"]
            assert valid["availability"] == "available"
            assert valid["reasons"] == []
            assert valid["options"] == {"export_dir": "safe"}
            for row_id, row in rows.items():
                detail = await client.get("/api/engine-catalog/preset", params={"id": row_id})
                assert detail.status_code == 200, detail.text
                assert detail.json() == {**row, "recent_session_ids": []}
        assert await _raw_rows(db) == before


async def test_sqlite_catalog_excludes_null_ids_from_legacy_table(tmp_path):
    path = tmp_path / "legacy.db"
    # Version 7's SQLite TEXT PRIMARY KEY accepted both NULL and a BLOB.
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executescript(
            "CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
            "INSERT INTO schema_meta VALUES ('version', '7');"
            "CREATE TABLE engine_defs (id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, "
            "kind TEXT NOT NULL, model TEXT, max_depth INTEGER, max_agents INTEGER, options JSON, "
            "description TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL);"
        )
        conn.executemany(
            "INSERT INTO engine_defs (id,name,kind,created_at,updated_at) VALUES (?,?,'k',1,2)",
            [(None, "null"), (b"between", "blob"), ("a", "a")],
        )
    async with StateDB(path, readonly=True) as db:
        before = await _raw_rows(db)
        async with db._read() as conn:
            assert (
                await conn.scalar(text("SELECT typeof(id) FROM engine_defs WHERE name='blob'"))
            ) == "blob"
        rows = await _list_engine_catalog_rows(db, kind="k", after=None, limit=5)
        assert [row["id"] for row in rows] == ["a"]
        assert await _list_engine_catalog_rows(db, kind=None, after="a", limit=5) == []
        assert (await _get_engine_catalog_row(db, "a"))["name"] == "a"
        assert await _get_engine_catalog_row(db, "between") is None
        assert await _get_engine_catalog_row(db, b"between") is None
        assert await db.schema_version() == "7"
        assert len(before) == 3
        assert await _raw_rows(db) == before


async def test_sqlite_catalog_nul_id_detail_helper_returns_no_row(tmp_path):
    async with StateDB(tmp_path / "nul-detail.db") as db:
        await _insert(db, def_id="b\x00x", name="nul", kind="research", options="{}")
        before = await _raw_rows(db)
        assert await _get_engine_catalog_row(db, "b\x00x") is None
        assert await _raw_rows(db) == before


async def test_sqlite_http_catalog_pages_past_nul_ids(tmp_path, monkeypatch):
    pytest.importorskip("fastapi", reason="studio extra not installed")
    httpx = pytest.importorskip("httpx", reason="httpx not installed")

    import lionagi_studio.services.engine_defs as engine_defs
    from lionagi_studio.app import create_app

    db_path = tmp_path / "nul-pages.db"
    monkeypatch.setattr(engine_defs, "StateDB", lambda: StateDB(db_path))
    monkeypatch.setattr(engine_defs, "state_db_known_absent", lambda: False)
    async with StateDB(db_path) as db:
        for def_id, name in (("a", "first"), ("b\x00x", "nul"), ("c", "last")):
            await _insert(db, def_id=def_id, name=name, kind="research", options="{}")
        before = await _raw_rows(db)
        assert [
            row["id"] for row in await _list_engine_catalog_rows(db, kind=None, after=None, limit=5)
        ] == ["a", "c"]
        transport = httpx.ASGITransport(app=create_app())
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8765"
        ) as client:
            first = await client.get("/api/engine-catalog/presets", params={"limit": 1})
            assert first.status_code == 200, first.text
            assert [row["id"] for row in first.json()["items"]] == ["a"]
            assert first.json()["next_cursor"] is not None
            second = await client.get(
                "/api/engine-catalog/presets",
                params={"limit": 1, "cursor": first.json()["next_cursor"]},
            )
            assert second.status_code == 200, second.text
            assert [row["id"] for row in second.json()["items"]] == ["c"]
            assert second.json()["next_cursor"] is None
            detail = await client.get("/api/engine-catalog/preset", params={"id": "b\x00x"})
            assert detail.status_code == 404
        assert await _raw_rows(db) == before


@pytest.mark.parametrize("field", ["name", "model", "description", "max_depth", "max_agents"])
async def test_sqlite_http_catalog_invalid_utf8_blob_keeps_neighbor_readable(
    tmp_path, monkeypatch, field
):
    pytest.importorskip("fastapi", reason="studio extra not installed")
    httpx = pytest.importorskip("httpx", reason="httpx not installed")

    import lionagi_studio.services.engine_defs as engine_defs
    from lionagi_studio.app import create_app

    db_path = tmp_path / "blob-field.db"
    monkeypatch.setattr(engine_defs, "StateDB", lambda: StateDB(db_path))
    monkeypatch.setattr(engine_defs, "state_db_known_absent", lambda: False)
    async with StateDB(db_path) as db:
        await _insert(db, def_id="a-bad", name="bad", kind="research", options="{}")
        await _insert(db, def_id="b-good", name="good", kind="research", options="{}")
        await _insert(db, def_id="c-utf8", name="utf8", kind="research", options="{}")
        async with db._tx() as conn:
            await conn.execute(
                text(f"UPDATE engine_defs SET {field} = :value WHERE id = 'a-bad'"),
                {"value": b"\xff"},
            )
            await conn.execute(
                text(f"UPDATE engine_defs SET {field} = :value WHERE id = 'c-utf8'"),
                {"value": b"utf8"},
            )
        before = await _raw_rows(db)
        transport = httpx.ASGITransport(app=create_app(), raise_app_exceptions=False)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8765"
        ) as client:
            page = await client.get("/api/engine-catalog/presets")
            detail = await client.get("/api/engine-catalog/preset", params={"id": "a-bad"})
            neighbor = await client.get("/api/engine-catalog/preset", params={"id": "b-good"})
            safe_blob = await client.get("/api/engine-catalog/preset", params={"id": "c-utf8"})
            assert page.status_code == 200, page.text
            assert detail.status_code == 200, detail.text
            assert neighbor.status_code == 200, neighbor.text
            assert safe_blob.status_code == 200, safe_blob.text
            items = {row["id"]: row for row in page.json()["items"]}
            assert set(items) == {"a-bad", "b-good", "c-utf8"}
            assert detail.json() == {**items["a-bad"], "recent_session_ids": []}
            assert items["a-bad"][field] is None
            assert ("budget_invalid" in items["a-bad"]["reasons"]) == field.startswith("max_")
            assert neighbor.json() == {**items["b-good"], "recent_session_ids": []}
            assert items["b-good"]["availability"] == "available"
            assert safe_blob.json() == {**items["c-utf8"], "recent_session_ids": []}
            assert items["c-utf8"][field] == (None if field.startswith("max_") else "utf8")
            assert ("budget_invalid" in items["c-utf8"]["reasons"]) == field.startswith("max_")
        assert await _raw_rows(db) == before


@pytest.mark.parametrize("field", ["created_at", "updated_at", "max_depth", "max_agents"])
@pytest.mark.parametrize("value", [float("inf"), float("-inf")])
async def test_sqlite_http_catalog_nonfinite_number_serializes_as_null(
    tmp_path, monkeypatch, field, value
):
    pytest.importorskip("fastapi", reason="studio extra not installed")
    httpx = pytest.importorskip("httpx", reason="httpx not installed")

    import lionagi_studio.services.engine_defs as engine_defs
    from lionagi_studio.app import create_app

    db_path = tmp_path / "infinite-timestamp.db"
    monkeypatch.setattr(engine_defs, "StateDB", lambda: StateDB(db_path))
    monkeypatch.setattr(engine_defs, "state_db_known_absent", lambda: False)
    async with StateDB(db_path) as db:
        await _insert(db, def_id="a-bad", name="bad", kind="research", options="{}")
        await _insert(db, def_id="b-good", name="good", kind="research", options="{}")
        async with db._tx() as conn:
            await conn.execute(
                text(f"UPDATE engine_defs SET {field} = :value WHERE id = 'a-bad'"),
                {"value": value},
            )
        before = await _raw_rows(db)
        transport = httpx.ASGITransport(app=create_app(), raise_app_exceptions=False)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8765"
        ) as client:
            page = await client.get("/api/engine-catalog/presets")
            detail = await client.get("/api/engine-catalog/preset", params={"id": "a-bad"})
            neighbor = await client.get("/api/engine-catalog/preset", params={"id": "b-good"})
            assert page.status_code == detail.status_code == neighbor.status_code == 200
            items = {row["id"]: row for row in page.json()["items"]}
            assert set(items) == {"a-bad", "b-good"}
            assert detail.json() == {**items["a-bad"], "recent_session_ids": []}
            assert items["a-bad"][field] is None
            assert ("budget_invalid" in items["a-bad"]["reasons"]) == field.startswith("max_")
            assert neighbor.json() == {**items["b-good"], "recent_session_ids": []}
            assert items["b-good"]["availability"] == "available"
        assert await _raw_rows(db) == before


async def test_postgres_catalog_queries_do_not_use_sqlite_typeof():
    """Exercise both generated PG statements even when a PG server is unavailable."""

    class Recorder:
        def __init__(self):
            self.statements = []

        async def execute(self, statement, params):
            self.statements.append((str(statement), dict(params)))
            return self

        def mappings(self):
            return self

        def all(self):
            return []

        def first(self):
            return None

    recorder = Recorder()

    class PostgresHandle:
        dialect = "postgresql"

        @asynccontextmanager
        async def _read(self):
            yield recorder

    db = PostgresHandle()
    assert await _list_engine_catalog_rows(db, kind="k", after="", limit=2) == []
    assert await _get_engine_catalog_row(db, "id") is None
    assert len(recorder.statements) == 2
    for statement, _ in recorder.statements:
        assert "typeof(" not in statement.lower()
        assert "instr(" not in statement.lower()
        assert "THEN CAST(options AS TEXT) END AS options" in statement
        assert "id IS NOT NULL" in statement
    assert recorder.statements[0][1] == {"kind": "k", "after": "", "limit": 2}
    assert recorder.statements[1][1] == {"id": "id"}


@pytest.mark.integration
async def test_postgres_catalog_keyset_keeps_json_raw_and_reads_only(pg_url):
    # A unique kind confines queries and cleanup to this test's own rows even with an env URL.
    prefix = uuid.uuid4().hex
    kind = f"catalog-{prefix}"
    ids = [f"{prefix}-a", f"{prefix}-b", f"{prefix}-雪"]
    inserted = []
    deep = "[" * 33 + "0" + "]" * 33
    async with StateDB(url=pg_url) as db:
        try:
            for def_id, options in zip(ids, ['{"ok": true}', deep, "null"], strict=True):
                await _insert(db, def_id=def_id, name=def_id, kind=kind, options=options)
                inserted.append(def_id)
            async with db._read() as conn:
                ordered = list(
                    (
                        await conn.execute(
                            text("SELECT id FROM engine_defs WHERE kind = :kind ORDER BY id ASC"),
                            {"kind": kind},
                        )
                    ).scalars()
                )
            assert len(ordered) == len(ids) and set(ordered) == set(ids)
            first = await _list_engine_catalog_rows(db, kind=kind, after=None, limit=2)
            assert [row["id"] for row in first] == ordered[:2]
            last = await _list_engine_catalog_rows(db, kind=kind, after=ordered[1], limit=2)
            assert [row["id"] for row in last] == ordered[2:]
            options_by_id = {row["id"]: row["options"] for row in first + last}
            assert options_by_id == dict(zip(ids, ['{"ok": true}', deep, "null"], strict=True))
            assert (await _get_engine_catalog_row(db, ids[1]))["options"] == deep
            assert await _get_engine_catalog_row(db, f"{prefix}-missing") is None
            assert (
                await _list_engine_catalog_rows(db, kind=f"{kind}' OR 1=1 --", after=None, limit=5)
                == []
            )
            assert (
                await _list_engine_catalog_rows(db, kind=kind, after=None, limit=10) == first + last
            )
        finally:
            async with db._tx() as conn:
                for def_id in inserted:
                    await conn.execute(
                        text("DELETE FROM engine_defs WHERE id = :id"), {"id": def_id}
                    )


@pytest.mark.integration
async def test_postgres_http_catalog_isolates_stored_options_and_default_create(
    pg_url, monkeypatch
):
    """An API-created default and corrupt legacy values coexist without leaking raw data."""
    pytest.importorskip("fastapi", reason="studio extra not installed")
    httpx = pytest.importorskip("httpx", reason="httpx not installed")

    import lionagi_studio.services.engine_defs as engine_defs
    from lionagi_studio.app import create_app

    prefix = f"catalog{uuid.uuid4().hex}"
    ids = [f"{prefix}-{suffix}" for suffix in ("valid", "array", "deep", "unknown")]
    inserted = []
    created_id = None
    marker = "CATALOG_PRIVATE_DEEP_SENTINEL"
    array_marker = "CATALOG_PRIVATE_ARRAY_SENTINEL"
    deep = '{"private":' + "[" * 32 + f'"{marker}"' + "]" * 32 + "}"
    raw_values = ['{"export_dir":"safe"}', f'["{array_marker}"]', deep, f'["{array_marker}"]']
    monkeypatch.setattr(engine_defs, "StateDB", lambda: StateDB(url=pg_url))
    monkeypatch.setattr(engine_defs, "state_db_known_absent", lambda: False)
    async with StateDB(url=pg_url) as db:
        try:
            for row_id, raw in zip(ids, raw_values, strict=True):
                kind = "future-kind" if row_id == ids[3] else "research"
                await _insert(db, def_id=row_id, name=row_id, kind=kind, options=raw)
                inserted.append(row_id)
            original = {row_id: await _get_engine_catalog_row(db, row_id) for row_id in ids}
            transport = httpx.ASGITransport(app=create_app())
            async with httpx.AsyncClient(
                transport=transport, base_url="http://127.0.0.1:8765"
            ) as client:
                # The existing create contract writes JSON null for omitted options on PostgreSQL.
                created = await client.post(
                    "/api/engine-defs/", json={"name": prefix, "kind": "research"}
                )
                assert created.status_code == 201, created.text
                created_id = created.json()["id"]
                expected = {created_id, *ids}
                observed = {}
                cursor = None
                for _ in range(1000):
                    params = {"limit": 200}
                    if cursor is not None:
                        params["cursor"] = cursor
                    response = await client.get("/api/engine-catalog/presets", params=params)
                    assert response.status_code == 200, response.text
                    assert marker not in response.text and array_marker not in response.text
                    body = response.json()
                    observed.update(
                        {row["id"]: row for row in body["items"] if row["id"] in expected}
                    )
                    cursor = body["next_cursor"]
                    if expected <= observed.keys() or cursor is None:
                        break
                assert set(observed) == expected
                assert observed[created_id]["availability"] == "available"
                assert observed[created_id]["options"] == {}
                assert observed[created_id]["reasons"] == []
                assert observed[ids[0]]["availability"] == "available"
                assert observed[ids[0]]["options"] == {"export_dir": "safe"}
                assert observed[ids[0]]["reasons"] == []
                assert observed[ids[1]]["availability"] == "unavailable"
                assert observed[ids[1]]["reasons"] == ["options_not_object"]
                assert observed[ids[1]]["options"] is None
                assert observed[ids[2]]["availability"] == "unavailable"
                assert observed[ids[2]]["reasons"] == ["options_undecodable"]
                assert observed[ids[2]]["options"] is None
                assert observed[ids[3]]["availability"] == "unavailable"
                assert observed[ids[3]]["reasons"] == ["kind_not_registered", "options_not_object"]
                assert observed[ids[3]]["options"] is None
                assert all("availability_reason" not in row for row in observed.values())
                for row_id in expected:
                    detail = await client.get("/api/engine-catalog/preset", params={"id": row_id})
                    assert detail.status_code == 200, detail.text
                    assert detail.json() == {**observed[row_id], "recent_session_ids": []}
                    assert marker not in detail.text and array_marker not in detail.text
            assert {row_id: await _get_engine_catalog_row(db, row_id) for row_id in ids} == original
        finally:
            async with db._tx() as conn:
                for row_id in [*inserted, created_id]:
                    if row_id is not None:
                        await conn.execute(
                            text("DELETE FROM engine_defs WHERE id = :id"), {"id": row_id}
                        )


@pytest.mark.integration
@pytest.mark.parametrize(
    ("case", "raw", "expected_reasons"),
    [
        ("depth32", '{"nested":' + "[" * 31 + "0" + "]" * 31 + "}", ["options_invalid"]),
        (
            "depth33",
            '{"nested":' + "[" * 32 + "0" + "]" * 32 + "}",
            ["options_undecodable"],
        ),
        (
            "992nested",
            '{"nested":' + "[" * 992 + "0" + "]" * 992 + "}",
            ["options_undecodable"],
        ),
        ("huge_number", '{"nested":1e1000}', ["options_undecodable"]),
    ],
)
async def test_postgres_http_catalog_json_depth_and_number_boundaries(
    pg_url, monkeypatch, case, raw, expected_reasons
):
    """Test SQL JSON through real list/detail; server input refusals fail the test."""
    pytest.importorskip("fastapi", reason="studio extra not installed")
    httpx = pytest.importorskip("httpx", reason="httpx not installed")

    import lionagi_studio.services.engine_defs as engine_defs
    from lionagi_studio.app import create_app

    row_id = f"catalog-{uuid.uuid4().hex}-{case}"
    monkeypatch.setattr(engine_defs, "StateDB", lambda: StateDB(url=pg_url))
    monkeypatch.setattr(engine_defs, "state_db_known_absent", lambda: False)
    async with StateDB(url=pg_url) as db:
        inserted = False
        try:
            await _insert(db, def_id=row_id, name=row_id, kind="research", options=raw)
            inserted = True
            original = await _get_engine_catalog_row(db, row_id)
            transport = httpx.ASGITransport(app=create_app())
            async with httpx.AsyncClient(
                transport=transport, base_url="http://127.0.0.1:8765"
            ) as client:
                cursor = None
                row = None
                for _ in range(1000):
                    params = {"kind": "research", "limit": 200}
                    if cursor is not None:
                        params["cursor"] = cursor
                    response = await client.get("/api/engine-catalog/presets", params=params)
                    assert response.status_code == 200, response.text
                    body = response.json()
                    row = next((item for item in body["items"] if item["id"] == row_id), None)
                    cursor = body["next_cursor"]
                    if row is not None or cursor is None:
                        break
                assert row is not None
                assert row["reasons"] == expected_reasons
                assert row["availability"] == ("unavailable" if expected_reasons else "available")
                assert "availability_reason" not in row
                assert row["options"] is None
                if expected_reasons == ["options_invalid"]:
                    assert row["stored_option_keys"] == ["nested"]
                    assert row["unused_option_keys"] == ["nested"]
                    assert row["missing_option_keys"] == []
                    assert row["invalid_option_keys"] == ["nested"]
                else:
                    assert row["stored_option_keys"] is None
                    assert row["unused_option_keys"] is None
                    assert row["missing_option_keys"] is None
                    assert row["invalid_option_keys"] is None
                detail = await client.get("/api/engine-catalog/preset", params={"id": row_id})
                assert detail.status_code == 200, detail.text
                assert detail.json() == {**row, "recent_session_ids": []}
            assert await _get_engine_catalog_row(db, row_id) == original
        finally:
            if inserted:
                async with db._tx() as conn:
                    await conn.execute(
                        text("DELETE FROM engine_defs WHERE id = :id"), {"id": row_id}
                    )


@pytest.mark.parametrize(
    "backend",
    [
        "sqlite",
        "sqlite-fallback",
        "sqlite-utf16",
        pytest.param("postgresql", marks=pytest.mark.integration),
    ],
)
async def test_over_limit_options_do_not_cross_the_catalog_cursor(
    tmp_path, request, monkeypatch, backend
):
    import sqlite3

    from sqlalchemy import event

    if backend == "postgresql":
        db = StateDB(url=request.getfixturevalue("pg_url"))
    else:
        if backend == "sqlite-fallback":
            # Exercise the query used by SQLite releases before octet_length.
            monkeypatch.setattr(sqlite3, "sqlite_version_info", (3, 40, 1))
        path = tmp_path / "catalog-size.db"
        if backend == "sqlite-utf16":
            with sqlite3.connect(path) as conn:
                conn.executescript(
                    "PRAGMA encoding='UTF-16le'; CREATE TABLE encoding_seed(n); DROP TABLE encoding_seed;"
                )
        db = StateDB(path)
    kind = uuid.uuid4().hex
    # Each text reaches the boundary in UTF-8, independent of character count or file encoding.
    exact = '{"x":"' + "雪" * 21842 + 'ab"}'
    assert len(exact.encode()) == 65536
    oversized = exact + " "
    observed = []

    def record_rows(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("SELECT ") and " FROM engine_defs WHERE " in statement:
            # Observe the actual driver result before StateDB can discard or rewrite anything.
            replay = conn.connection.cursor()
            try:
                replay.execute(statement, parameters)
                options = [col[0] for col in replay.description].index("options")
                observed.append([row[options] for row in replay.fetchall()])
            finally:
                replay.close()

    async with db:
        try:
            for suffix, raw in [("a", exact), ("b", oversized), ("c", None)]:
                await _insert(db, def_id=kind + suffix, name=kind + suffix, kind=kind, options=raw)
            event.listen(db._engine.sync_engine, "after_cursor_execute", record_rows)
            try:
                rows = await _list_engine_catalog_rows(db, kind=kind, after=None, limit=3)
                detail = await _get_engine_catalog_row(db, kind + "b")
            finally:
                event.remove(db._engine.sync_engine, "after_cursor_execute", record_rows)
            assert [
                [len(v.encode()) if isinstance(v, str) else v for v in values]
                for values in observed
            ] == [[65536, None, None], [None]]
            assert [row["options"] for row in rows] == [exact, None, None]
            assert detail == rows[1]
            # Updates can inspect or preserve the original value of an unavailable preset.
            async with db._read() as conn:
                editing = await _get_engine_def_for_update_in_tx(
                    db, conn, kind + "b", for_update=False
                )
            assert editing["options"] == oversized
            assert "had_options" not in editing
        finally:
            async with db._tx() as conn:
                await conn.execute(
                    text("DELETE FROM engine_defs WHERE kind = :kind"), {"kind": kind}
                )
