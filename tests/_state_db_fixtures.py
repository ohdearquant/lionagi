# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""SQLite handles for state tests. Import the fixture matching the desired lifetime."""

from pathlib import Path

import pytest_asyncio

from lionhub.state.db import StateDB


@pytest_asyncio.fixture
async def db():
    state = StateDB(":memory:")
    await state.open()
    yield state
    await state.close()


@pytest_asyncio.fixture
async def file_db(tmp_path):
    state = StateDB(tmp_path / "state.db")
    await state.open()
    yield state
    await state.close()


@pytest_asyncio.fixture
async def managed_memory_db():
    state = StateDB(":memory:")
    await state.open()
    try:
        yield state
    finally:
        await state.close()


@pytest_asyncio.fixture
async def url_db(tmp_path: Path):
    state = StateDB(f"sqlite+aiosqlite:///{tmp_path / 'state.db'}")
    async with state:
        yield state
