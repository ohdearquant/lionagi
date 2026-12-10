# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""The lease report compares completed calls and still-open reservations."""

import sqlite3
from pathlib import Path


def test_account_lease_measurements(tmp_path):
    query = (
        Path(__file__).resolve().parents[2] / "scripts/account_lease_measurements.sql"
    ).read_text()
    path = tmp_path / "ledger.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE attempt(provider, month_utc, state, outcome, created_at, settled_at)"
        )
        db.executemany(
            "INSERT INTO attempt VALUES ('anthropic', '2026-01', 'settled', 'complete', "
            "'2026-01-01T00:00:00Z', datetime('2026-01-01', ?))",
            [(f"+{n} seconds",) for n in range(1, 1002)],
        )
        db.executemany(
            "INSERT INTO attempt VALUES ('anthropic', '2026-01', ?, ?, ?, ?)",
            [
                ("open", None, "2026-01-01T01:00:00Z", None),
                ("open", "cancelled", "2026-01-01T00:59:59Z", None),
                ("open", None, "2026-01-01T04:00:00Z", None),
                ("open", None, "bad", None),
                ("settled", "reconciled", "2025-01-01", "2026-01-01"),
            ],
        )
    with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as db:
        params = {"as_of": "2026-01-01T03:00:00Z", "month": "2026-01"}
        assert db.execute(query, params).fetchall() == [
            ("complete", 1001, 0, 1, 1000, 1001, None),
            ("open", 2, 2, 7200, 7201, 7201, 1),
        ]
        params["month"] = "2026-02"
        assert db.execute(query, params).fetchall() == [
            ("complete", 0, 0, None, None, None, None),
            ("open", 0, 0, None, None, None, 0),
        ]
