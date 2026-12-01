# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""The direct service fallbacks each own a small part of the SQLite schema."""

import sqlite3
from contextlib import closing
from importlib.resources import files

import pytest

from lionagi_studio.services import approvals, attention, projects, run_tags

_SCRIPTS = {
    "projects": (projects._ENSURE_TABLE_SQL, "idx_projects_source", "idx_projects_updated"),
    "run_tags": (run_tags._ENSURE_TABLE_SQL, "idx_run_tags_tag"),
    "approvals": (approvals._ENSURE_TABLE_SQL, "idx_approvals_status", "idx_approvals_session"),
    "approval_evidence": (
        approvals._ENSURE_EVIDENCE_TABLE_SQL,
        "idx_approval_evidence_sequence",
        "idx_approval_evidence_approval",
    ),
    "attention_dispositions": (
        attention._ENSURE_TABLES_SQL,
        "attention_disposition_revisions",
        "attention_disposition_history",
        "idx_attention_disposition_history_item",
        "idx_attention_disposition_history_sequence",
    ),
}


def test_service_sections_are_individually_delimited_in_file_order():
    schema = files("lionhub.state").joinpath("schema.sql").read_text(encoding="utf-8")
    assert [line for line in schema.splitlines() if line.startswith("-- service-bootstrap ")] == [
        f"-- service-bootstrap {edge} {name}" for name in _SCRIPTS for edge in ("begin", "end")
    ]


@pytest.mark.parametrize("name", _SCRIPTS)
def test_service_bootstrap_creates_only_its_objects_on_first_use_and_replay(name):
    sql, *following = _SCRIPTS[name]
    expected = [name, *following]
    with closing(sqlite3.connect(":memory:")) as db:
        executed = []
        db.set_trace_callback(executed.append)
        db.executescript(sql)
        db.executescript(sql)
        assert len(executed) == 2 * len(expected)
        objects = db.execute(
            "SELECT name FROM sqlite_schema WHERE name NOT GLOB 'sqlite_*' ORDER BY rowid"
        )
        assert [row[0] for row in objects] == expected


def test_bootstrap_index_failure_preserves_existing_project_rows():
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE projects (name TEXT PRIMARY KEY, source TEXT)")
        db.execute("INSERT INTO projects VALUES ('existing', 'studio')")
        with pytest.raises(sqlite3.OperationalError, match="no such column: updated_at"):
            db.executescript(projects._ENSURE_TABLE_SQL)
        assert db.execute("SELECT rowid, name, source FROM projects").fetchall() == [
            (1, "existing", "studio")
        ]
        assert db.execute("SELECT name FROM sqlite_schema WHERE name GLOB 'idx_*'").fetchall() == [
            ("idx_projects_source",)
        ]
