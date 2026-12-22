# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Shared fixtures for state-backend tests."""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import os
import re
from concurrent.futures import ThreadPoolExecutor
from types import ModuleType
from typing import NoReturn

import pytest
import pytest_asyncio

# The CI setup action checks this capability in the test checkout before provisioning.
RUNNER_POSTGRES_PER_WORKER = True


def _runner_database_url(url, run_token, worker):
    """Give each worker using the runner-local server its own database."""
    if not run_token:
        return url

    from sqlalchemy.engine import make_url

    worker = worker or "main"
    if not re.fullmatch(r"[0-9a-f]{16}", run_token) or not re.fullmatch(r"main|gw[0-9]+", worker):
        raise ValueError("invalid PostgreSQL test run or worker identifier")
    parsed = make_url(url)
    name = f"{parsed.database}_{run_token}_{worker}"
    if not parsed.database or not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", name):
        raise ValueError("invalid PostgreSQL test database name")
    return parsed.set(database=name).render_as_string(hide_password=False)


async def _manage_runner_database(admin_url, worker_url, *, create):
    """Create or drop the worker database; on create, return whether it was new.

    A test module outside this directory imports ``pg_url`` to use it, which
    gives pytest a second session-scoped definition of the same fixture. Both
    resolve to the same worker database, so the second set-up finds it already
    there and shares it instead of failing, and only the set-up that created it
    drops it.
    """
    from sqlalchemy import text
    from sqlalchemy.engine import make_url
    from sqlalchemy.ext.asyncio import create_async_engine

    from ._pg_cleanup import drop_test_database

    name = make_url(worker_url).database
    engine = create_async_engine(admin_url, isolation_level="AUTOCOMMIT")
    try:
        async with engine.connect() as conn:
            if not create:
                await drop_test_database(conn, name)
                return False
            exists = await conn.scalar(
                text("SELECT 1 FROM pg_database WHERE datname = :name"), {"name": name}
            )
            if exists:
                return False
            identifier = conn.dialect.identifier_preparer.quote_identifier(name)
            await conn.exec_driver_sql(f"CREATE DATABASE {identifier}")
            return True
    finally:
        await engine.dispose()


def _set_up_runner_database(admin_url, worker_url, *, create):
    """Create or drop the worker database on a thread with its own event loop.

    ``pg_url`` can be set up while an async test's event loop is already
    running, where ``asyncio.run`` refuses to start a second loop.
    """
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(
            asyncio.run, _manage_runner_database(admin_url, worker_url, create=create)
        ).result()


def postgres_unavailable(msg: str) -> NoReturn:
    """Skip the calling test on a developer machine and fail it under CI.

    A skipped test does not fail a CI run, so a PostgreSQL test that skips on
    the runner would let the Postgres leg pass without testing anything.
    """
    if os.environ.get("CI"):
        pytest.fail(f"Postgres backend unavailable in CI: {msg}")
    pytest.skip(msg)


def require_postgres_driver(driver: str) -> ModuleType:
    """Import and return a Postgres driver, or end the test as ``postgres_unavailable`` does.

    A URL alone does not make Postgres reachable; the driver has to import.

    This is the guard that was missing. The fixture checked that the container
    could start and never that the driver existed, so the import fired inside
    SQLAlchemy in the test body instead: these tests skipped when Docker was
    busy and failed with a bare `ModuleNotFoundError` when it was free.
    Whether the suite reported a skip or a failure came down to whether a port
    happened to be available, which makes every "was this failure already
    here?" judgment against this suite unsound.

    A test that opens a driver connection of its own calls this rather than
    ``pytest.importorskip``, which skips under CI as well.
    """
    try:
        return importlib.import_module(driver)
    except ImportError as exc:
        postgres_unavailable(f"{driver} not installed: {exc}")


@pytest.fixture(scope="session")
def pg_url():
    """A live Postgres URL: env override, else a testcontainers-provisioned PG.

    Skipped locally when neither is available; a hard failure under CI so the
    Postgres leg can never silently no-op on the runner.
    """

    env_url = os.environ.get("LIONAGI_TEST_PG_URL")
    if env_url:
        # Normalised with the project's own function, then guarded on whatever
        # driver the normalised URL names. Deriving the driver from the raw string
        # would guard the wrong one: `normalize_state_db_url` rewrites a bare
        # `postgres://` or `postgresql://` to `postgresql+asyncpg://`, so a bare
        # alias needs asyncpg here even though SQLAlchemy's own default for that
        # scheme is psycopg2. Guarding on psycopg2 would admit the override on a
        # machine that has it and asyncpg missing, and the tests would fail later
        # on the driver that is actually used.
        #
        # Normalising the yielded URL rather than only inspecting it also settles a
        # disagreement between this fixture's two kinds of consumer: StateBD-backed
        # tests normalise the URL themselves, while others hand it straight to
        # `create_async_engine`, where a bare `postgres://` is not a dialect at all
        # and raises `NoSuchModuleError`. Both now receive the same fully qualified
        # async URL.
        from lionhub.state.engine import normalize_state_db_url

        url = normalize_state_db_url(env_url)
        scheme = url.split("://", 1)[0]
        # The dialect is checked as well as the driver, so a URL for some other
        # database is refused as one rather than sent to import whatever driver it
        # names: `mysql+aiomysql://` would otherwise skip on a missing aiomysql and
        # read as a Postgres availability problem.
        if not scheme.startswith("postgresql+"):
            postgres_unavailable(f"not a Postgres URL this suite can drive: {env_url!r}")
        require_postgres_driver(scheme.split("+", 1)[1])
        worker_url = _runner_database_url(
            url, os.environ.get("LIONAGI_TEST_PG_RUNNER"), os.environ.get("PYTEST_XDIST_WORKER")
        )
        if worker_url == url:
            yield url
            return
        created = _set_up_runner_database(url, worker_url, create=True)
        try:
            yield worker_url
        finally:
            if created:
                _set_up_runner_database(url, worker_url, create=False)
        return

    try:
        from testcontainers.postgres import PostgresContainer
    except ImportError as exc:
        postgres_unavailable(f"testcontainers not installed: {exc}")

    # Checked before the container starts rather than after: pulling an image and
    # waiting for readiness only to skip on a missing import wastes the slowest
    # part of the run.
    require_postgres_driver("asyncpg")

    pg = None
    try:
        pg = PostgresContainer("postgres:16-alpine", driver="asyncpg")
        pg.start()
    except Exception as exc:  # Docker down / image pull / readiness failure
        if pg is not None:  # container may have started before readiness failed
            with contextlib.suppress(Exception):
                pg.stop()
        postgres_unavailable(f"could not start Postgres container: {exc}")

    try:
        yield pg.get_connection_url()
    finally:
        pg.stop()


@pytest.fixture
def patient_prune(monkeypatch):
    """Let a PostgreSQL prune wait 10 s for a lock instead of 250 ms.

    For a test that has to see the prune waiting before it commits the writer the
    prune waits on. On a loaded runner that can take longer than 250 ms, and the
    prune then ends with SQLSTATE 55P03 before the test has let it go on.
    """
    from sqlalchemy import text

    import lionhub.state.db as state_db
    from lionhub.orchestration.scheduler import db_maintenance

    lock_candidates = state_db._locked_cli_worker_prune_candidates

    async def lock_then_wait_longer(conn, session_ids, *, dialect):
        locked = await lock_candidates(conn, session_ids, dialect=dialect)
        if dialect == "postgresql":
            await conn.execute(text("SET LOCAL lock_timeout = '10s'"))
        return locked

    # The scheduler holds the function by name; the command line imports it when it runs.
    for module in (state_db, db_maintenance):
        monkeypatch.setattr(module, "_locked_cli_worker_prune_candidates", lock_then_wait_longer)


@pytest_asyncio.fixture(params=["sqlite", "postgresql"])
async def prune_store(request, tmp_path, monkeypatch):
    import uuid

    from sqlalchemy import event, text

    from lionhub.state import db as db_mod

    if request.param == "sqlite":
        monkeypatch.setattr(db_mod, "DEFAULT_DB_PATH", tmp_path / "state.db")
        monkeypatch.setattr(
            db_mod, "settings", db_mod.settings.model_copy(update={"LIONAGI_STATE_DB_URL": None})
        )
        yield
        return

    # CLI prune selects from the whole store. Use a private schema even when
    # the session's PostgreSQL URL is shared with other tests.
    pg_url = request.getfixturevalue("pg_url")
    schema = "cli_prune_" + uuid.uuid4().hex
    make_engine = db_mod.make_engine
    admin = make_engine(pg_url)

    def scoped_engine(url, **kwargs):
        engine = make_engine(url, **kwargs)

        @event.listens_for(engine.sync_engine, "connect")
        def set_schema(connection, _record):
            cursor = connection.cursor()
            try:
                cursor.execute(f'SET search_path TO "{schema}"')  # noqa: S608
            finally:
                cursor.close()
            connection.commit()

        return engine

    try:
        async with admin.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{schema}"'))  # noqa: S608
        try:
            monkeypatch.setattr(db_mod, "make_engine", scoped_engine)
            monkeypatch.setattr(
                db_mod,
                "settings",
                db_mod.settings.model_copy(update={"LIONAGI_STATE_DB_URL": pg_url}),
            )
            yield
        finally:
            async with admin.begin() as conn:
                await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))  # noqa: S608
    finally:
        await admin.dispose()
