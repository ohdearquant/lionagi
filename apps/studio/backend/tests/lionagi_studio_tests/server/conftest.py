"""Shared fixtures for the Studio application server tests."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _disable_claude_mirror(monkeypatch):
    """Keep studio's in-process Claude mirror tail off in tests.

    Enabled by default in production, it would read the real ~/.claude/projects
    and spin a background task that leaks writes into the temp DB and slows tests.
    """
    import lionagi_studio.config as config_mod
    import lionhub.serve.daemon.settings as daemon_settings

    monkeypatch.setattr(daemon_settings, "MIRROR_CLAUDE_ENABLED", False)


@pytest.fixture()
def studio_client():
    """Return a TestClient wired to the studio app with no additional patching."""
    fastapi = pytest.importorskip("fastapi", reason="studio extra not installed")
    from fastapi.testclient import TestClient

    from lionagi_studio.app import app

    return TestClient(
        app,
        base_url="http://127.0.0.1:8765",
        headers={"Content-Type": "application/json"},
    )


@pytest.fixture
def seed_v7_engine_presets(monkeypatch, request):
    """Serve historical SQLite rows through Studio with a physically read-only StateDB."""
    import sqlite3
    from contextlib import closing
    from functools import partial

    from lionagi_studio.services import engine_defs
    from lionhub.state.db import StateDB

    def seed(path, rows):
        with closing(sqlite3.connect(path)) as conn, conn:
            # Schema 7 admitted NULL primary keys and binary values in TEXT columns.
            conn.executescript(
                "CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
                "INSERT INTO schema_meta VALUES ('version', '7');"
                "CREATE TABLE engine_defs (id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, "
                "kind TEXT NOT NULL, model TEXT, max_depth INTEGER, max_agents INTEGER, "
                "options JSON, description TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL);"
                "CREATE INDEX idx_engine_defs_name ON engine_defs(name);"
                "CREATE INDEX idx_engine_defs_kind ON engine_defs(kind);"
                "CREATE INDEX idx_engine_defs_updated ON engine_defs(updated_at DESC);"
            )
            conn.executemany(
                "INSERT INTO engine_defs (id, name, kind, options, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, 1, 1)",
                rows,
            )
            original_rows = conn.execute("SELECT * FROM engine_defs ORDER BY rowid").fetchall()
        monkeypatch.setattr(engine_defs, "StateDB", partial(StateDB, path, readonly=True))

        def check_unchanged():
            with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as conn:
                assert conn.execute(
                    "SELECT value FROM schema_meta WHERE key='version'"
                ).fetchone() == ("7",)
                assert (
                    conn.execute("SELECT * FROM engine_defs ORDER BY rowid").fetchall()
                    == original_rows
                )

        request.addfinalizer(check_unchanged)

    return seed
