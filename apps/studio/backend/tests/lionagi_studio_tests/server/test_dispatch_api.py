# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import sqlite3
from contextlib import closing

import httpx
import pytest
from sqlalchemy import text

from lionhub.orchestration.dispatch import enqueue_dispatch
from lionhub.serve.daemon.app import create_daemon_app
from lionhub.state import db as db_mod
from lionhub.state.db import StateDB
from lionhub.state.reasons import DispatchReasons


@pytest.fixture
def dispatch_store(tmp_path, monkeypatch):
    path = tmp_path / "state.db"
    monkeypatch.setattr(
        db_mod, "settings", db_mod.settings.model_copy(update={"LIONAGI_STATE_DB_URL": str(path)})
    )
    monkeypatch.setenv("LIONAGI_STUDIO_AUTH_TOKEN", "dispatch-test")
    return path


@pytest.mark.asyncio
async def test_durable_dispatch_routes_use_daemon_auth_and_preserve_missing_store(dispatch_store):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_daemon_app()), base_url="http://127.0.0.1"
    ) as client:
        for url in ("/api/dispatch/", "/api/dispatch/missing"):
            assert (await client.get(url)).status_code == 401
        client.headers["Authorization"] = "Bearer dispatch-test"
        assert (await client.get("/api/dispatch/")).json() == {"dispatches": []}
        assert (await client.get("/api/dispatch/missing")).status_code == 404
        assert (await client.get("/api/dispatch/", params={"limit": 0})).status_code == 422
        assert not dispatch_store.exists()


@pytest.mark.asyncio
async def test_durable_dispatch_reads_existing_schema_less_sqlite_store(dispatch_store):
    with closing(sqlite3.connect(dispatch_store)) as connection:
        # Materialize a valid database file without creating any tables.
        connection.execute("PRAGMA user_version = 1")
        connection.commit()
    before = dispatch_store.read_bytes()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_daemon_app()),
        base_url="http://127.0.0.1",
        headers={"Authorization": "Bearer dispatch-test"},
    ) as client:
        listing = await client.get("/api/dispatch/")
        assert listing.status_code == 200
        assert listing.json() == {"dispatches": []}
        detail = await client.get("/api/dispatch/missing")
        assert detail.status_code == 404
        assert detail.json() == {"detail": "Dispatch not found"}

    assert dispatch_store.read_bytes() == before


@pytest.mark.asyncio
@pytest.mark.parametrize("has_partial_schema", [False, True])
async def test_durable_dispatch_reads_preserve_sqlite_errors(dispatch_store, has_partial_schema):
    if has_partial_schema:
        with closing(sqlite3.connect(dispatch_store)) as connection:
            connection.execute("CREATE TABLE dispatch_outbox (id TEXT)")
            connection.commit()
    else:
        dispatch_store.write_bytes(b"invalid SQLite file" * 32)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_daemon_app(), raise_app_exceptions=False),
        base_url="http://127.0.0.1",
        headers={"Authorization": "Bearer dispatch-test"},
    ) as client:
        for url in ("/api/dispatch/", "/api/dispatch/missing"):
            assert (await client.get(url)).status_code == 500


@pytest.mark.asyncio
async def test_durable_dispatch_responses_project_current_reason_and_history(dispatch_store):
    async with StateDB() as db:
        key = await enqueue_dispatch(db, kind="notice", deliver_to="operator", ack_required=True)
        legacy = await enqueue_dispatch(db, kind="notice", deliver_to="operator")
        async with db._tx() as conn:
            # Legacy durable row whose transition history is unavailable.
            await conn.execute(
                text(
                    "DELETE FROM status_transitions WHERE entity_type='dispatch' AND entity_id=:id"
                ),
                {"id": legacy},
            )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_daemon_app()),
        base_url="http://127.0.0.1",
        headers={"Authorization": "Bearer dispatch-test"},
    ) as client:
        response = await client.get(
            "/api/dispatch/",
            params={"status": "pending", "reason": DispatchReasons.PENDING_ENQUEUED, "limit": 1},
        )
        assert response.status_code == 200
        (row,) = response.json()["dispatches"]
        assert (row["id"], row["attempt"], row["ack_required"], row["current_reason"]) == (
            key,
            0,
            True,
            DispatchReasons.PENDING_ENQUEUED,
        )
        assert {"ack_token", "payload", "transitions"}.isdisjoint(row)
        detail = (await client.get(f"/api/dispatch/{key}")).json()
        history = detail.pop("transitions")
        assert detail == row
        assert [(entry["entity_id"], entry["reason_code"]) for entry in history] == [
            (key, row["current_reason"])
        ]
        unknown = (await client.get(f"/api/dispatch/{legacy}")).json()
        assert unknown["current_reason"] is None and unknown["transitions"] == []
        assert (await client.get("/api/dispatch/", params={"status": "dead_letter"})).json() == {
            "dispatches": []
        }
