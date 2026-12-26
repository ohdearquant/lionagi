# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""A session prune with no archive directory against a lock another transaction really holds."""

from __future__ import annotations

import asyncio
import os

import pytest
from sqlalchemy import text

from lionhub.orchestration.scheduler import db_maintenance as maintenance
from lionhub.orchestration.scheduler import settings
from lionhub.state.db import StateDB

from .test_run_archive_links_postgres import _record_retry_waits
from .test_terminal_delivery_retention_postgres import _fresh_store

pytestmark = pytest.mark.skipif(
    not os.environ.get("LIONAGI_TEST_PG_URL"), reason="requires an explicit PostgreSQL test URL"
)


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("released", [True, False])
async def test_a_held_consumer_table_delays_the_session_chunk(pg_url, monkeypatch, released):
    """An enrollment in progress conflicts with the lock the prune takes on the consumers. When it
    ends during the first wait the chunk is pruned in the same pass; held through every wait it
    ends the pass, and the session stays."""
    async with _fresh_store(pg_url, monkeypatch) as (url, _):
        monkeypatch.setattr(settings, "PRUNE_ARCHIVE_DIR", None)
        async with StateDB(url=url) as writer:
            await writer.create_progression("p", [])
            await writer.create_session(
                {"id": "old", "status": "completed", "progression_id": "p", "updated_at": 1}
            )
            held, release = asyncio.Event(), asyncio.Event()

            async def hold():
                async with writer.transaction() as holder:
                    await holder.execute(
                        text("LOCK TABLE terminal_consumers IN ROW EXCLUSIVE MODE")
                    )
                    held.set()
                    await release.wait()

            holding = asyncio.create_task(hold())

            async def let_go():
                release.set()
                await holding

            waits = _record_retry_waits(monkeypatch, on_wait=let_go if released else None)
            await asyncio.wait_for(held.wait(), timeout=20)
            work = asyncio.wait_for(maintenance.prune_old_data(keep_days=30), timeout=20)
            try:
                if released:
                    assert (await work)["sessions_pruned"] == 1
                else:
                    with pytest.raises(
                        maintenance.PruneArchiveRetryExhaustedError, match="3 attempts"
                    ):
                        await work
            finally:
                await let_go()
            taken = maintenance._ARCHIVE_RETRY_WAITS
            assert waits == list(taken[:1] if released else taken)
            left = await writer.fetch_one("SELECT id FROM sessions WHERE id = 'old'")
            assert (left is None) == released
