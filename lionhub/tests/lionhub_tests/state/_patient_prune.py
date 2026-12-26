# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""A longer lock wait for the tests that hold a prune at a lock.

Not a fixture in ``conftest.py``: the compatibility job loads that file too, and its path filter
would then have to list the scheduler's prune modules.
"""

from __future__ import annotations

import pytest
from sqlalchemy import text

import lionhub.state.db as state_db
from lionhub.orchestration.scheduler import db_maintenance


def let_prune_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let a PostgreSQL prune wait 10 s for a lock instead of 250 ms.

    For a test that has to see the prune waiting before it commits the writer the
    prune waits on. On a loaded runner that can take longer than 250 ms, and the
    prune then ends with SQLSTATE 55P03 before the test has let it go on.
    """
    lock_candidates = state_db._locked_cli_worker_prune_candidates

    async def lock_then_wait_longer(conn, session_ids, *, dialect):
        locked = await lock_candidates(conn, session_ids, dialect=dialect)
        if dialect == "postgresql":
            await conn.execute(text("SET LOCAL lock_timeout = '10s'"))
        return locked

    # The scheduler holds the function by name; the command line imports it when it runs.
    for module in (state_db, db_maintenance):
        monkeypatch.setattr(module, "_locked_cli_worker_prune_candidates", lock_then_wait_longer)
