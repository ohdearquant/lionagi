# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""A DataLogger writes nothing unless it is given a directory.

Used as a library, lionagi keeps its logs in memory. A service that wants log
files passes its directory, through the logger config or the LOG_* settings.
"""

from __future__ import annotations

import gc
import json
import weakref
from pathlib import Path

import pytest

from lionagi.protocols.generic.log import DataLogger, DataLoggerConfig, Log


def _events(logger: DataLogger) -> list:
    return [entry.content["event"] for entry in logger.logs]


def _records(directory: Path) -> list[dict]:
    return [
        json.loads(line)
        for path in directory.rglob("*.json")
        for line in path.read_text().splitlines()
        if line
    ]


def test_default_config_names_no_directory_and_no_exit_save():
    config = DataLoggerConfig()
    assert config.persist_dir is None
    assert config.auto_save_on_exit is False


def test_without_a_directory_capacity_keeps_the_newest_entries(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    logger = DataLogger(capacity=3)
    for event in range(5):
        logger.log(Log(content={"event": event}))
    assert _events(logger) == [2, 3, 4]
    assert list(tmp_path.iterdir()) == []


def test_dump_without_a_directory_raises_and_keeps_the_entries(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    logger = DataLogger()
    logger.log(Log(content={"event": "kept"}))
    with pytest.raises(ValueError, match="persist_path"):
        logger.dump()
    assert _events(logger) == ["kept"]
    assert list(tmp_path.iterdir()) == []

    target = tmp_path / "explicit.json"
    logger.dump(persist_path=target)
    assert [record["content"]["event"] for record in _records(tmp_path)] == ["kept"]


@pytest.mark.asyncio
async def test_adump_without_a_directory_raises_and_keeps_the_entries(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    logger = DataLogger()
    logger.log(Log(content={"event": "kept"}))
    with pytest.raises(ValueError, match="persist_path"):
        await logger.adump()
    assert _events(logger) == ["kept"]
    assert list(tmp_path.iterdir()) == []


def test_exit_save_requested_without_a_directory_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    logger = DataLogger(auto_save_on_exit=True)
    logger.log(Log(content={"event": "pending"}))
    logger.save_at_exit()
    assert _events(logger) == ["pending"]
    ref = weakref.ref(logger)
    del logger
    gc.collect()
    assert ref() is None
    assert list(tmp_path.iterdir()) == []


def test_the_settings_a_branch_logs_with_name_no_directory():
    # Given no log_config, a Branch builds its logger from settings.LOG_CONFIG.
    # The library runs below construct the Branch itself in a child process.
    from lionagi.config import settings

    config = DataLogger(**settings.LOG_CONFIG)._config
    assert config.persist_dir is None
    assert config.auto_save_on_exit is False
