# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""A schedule's run cap and intervals are bounded to what both backends store.

``max_runs``, ``interval_sec`` and ``poll_interval_sec`` are ``integer`` columns: 64-bit on
SQLite, 32-bit on PostgreSQL. A value above 2,147,483,647 is refused before the write on
either backend, so no schedule is kept by one backend and refused by the other.
"""

from __future__ import annotations

from contextlib import AsyncExitStack, asynccontextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy.engine import make_url

pytest.importorskip("fastapi", reason="studio extra not installed")
pytest.importorskip("croniter", reason="studio extra not installed")

from lionhub.orchestration.schedule.declaration import Policies  # noqa: E402
from lionhub.orchestration.scheduler.engine import scheduler  # noqa: E402
from lionhub.orchestration.scheduler.scheduler_state import (  # noqa: E402
    _DBSchedulerStateService,
)
from lionhub.serve.daemon.services.schedules import create_schedule, update_schedule  # noqa: E402
from lionhub.state.db import StateDB  # noqa: E402

from .conftest import _manage_runner_database  # noqa: E402

_INT4_MAX = 2**31 - 1
_CRON = {"trigger_type": "cron", "cron_expr": "0 18 * * *"}
_INTERVAL = {"trigger_type": "interval", "interval_sec": 60}
# Each bounded field with a trigger it is written under. interval_sec is also stored on a
# row of another trigger, so it is driven under both.
_CASES = (
    ("max_runs", _CRON),
    ("poll_interval_sec", _CRON),
    ("interval_sec", _INTERVAL),
    ("interval_sec", _CRON),
)


def _schedule(name: str, trigger: dict, **fields) -> dict:
    return {
        "name": name,
        **trigger,
        "action_kind": "agent",
        "action_prompt": "ping",
        **fields,
    }


@asynccontextmanager
async def _store(backend: str, tmp_path, request, monkeypatch):
    """Point every store the schedule service opens at a fresh store of *backend*."""
    async with AsyncExitStack() as cleanup:
        if backend == "postgresql":
            admin = request.getfixturevalue("pg_url")
            database = make_url(admin).set(database=f"schedule_bounds_{uuid4().hex}")
            target = database.render_as_string(hide_password=False)
            assert await _manage_runner_database(admin, target, create=True)
            cleanup.push_async_callback(_manage_runner_database, admin, target, create=False)
        else:
            target = f"sqlite+aiosqlite:///{tmp_path / 'schedules.db'}"
        monkeypatch.setattr(
            "lionhub.state.db.settings", SimpleNamespace(LIONAGI_STATE_DB_URL=target)
        )
        # Updating a cron row recomputes its next fire through the scheduler, whose service
        # keeps one store open for the daemon's life. The test gives it a service of its own
        # and closes it before the database is dropped.
        service = _DBSchedulerStateService(persistent=True)
        monkeypatch.setattr(scheduler, "_svc", service)
        cleanup.push_async_callback(service.close)
        yield target


async def _stored(target: str, name: str) -> dict | None:
    async with StateDB(url=target) as db:
        return await db.get_schedule_by_name(name)


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["sqlite", "postgresql"])
async def test_create_stores_the_largest_value_and_refuses_the_next(
    backend, tmp_path, request, monkeypatch
):
    async with _store(backend, tmp_path, request, monkeypatch) as target:
        for field, trigger in _CASES:
            label = f"{field}-{trigger['trigger_type']}"
            with pytest.raises(ValueError, match=field):
                await create_schedule(_schedule(f"over-{label}", trigger, **{field: _INT4_MAX + 1}))
            assert await _stored(target, f"over-{label}") is None

            await create_schedule(_schedule(f"at-{label}", trigger, **{field: _INT4_MAX}))
            stored = await _stored(target, f"at-{label}")
            assert stored is not None
            assert stored[field] == _INT4_MAX


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["sqlite", "postgresql"])
async def test_update_stores_the_largest_value_and_refuses_the_next(
    backend, tmp_path, request, monkeypatch
):
    async with _store(backend, tmp_path, request, monkeypatch) as target:
        for field, trigger in _CASES:
            name = f"update-{field}-{trigger['trigger_type']}"
            created = await create_schedule(_schedule(name, trigger))
            before = (await _stored(target, name))[field]

            with pytest.raises(ValueError, match=field):
                await update_schedule(created["id"], {field: _INT4_MAX + 1})
            assert (await _stored(target, name))[field] == before

            assert await update_schedule(created["id"], {field: _INT4_MAX}) is True
            assert (await _stored(target, name))[field] == _INT4_MAX


def test_a_declared_run_cap_above_the_largest_stored_value_is_refused():
    assert Policies(maxRuns=_INT4_MAX).maxRuns == _INT4_MAX
    with pytest.raises(ValueError, match="maxRuns"):
        Policies(maxRuns=_INT4_MAX + 1)
