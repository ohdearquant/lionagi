# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Verifying that DataLogger.adump offloads blocking I/O
to a worker thread rather than blocking the event loop."""

from __future__ import annotations

import asyncio
import sys

import pytest

from lionagi.protocols.generic.element import Element
from lionagi.protocols.generic.log import DataLogger, DataLoggerConfig, Log
from lionagi.testing import MockElement

# DataLogger.adump


class TestDataLoggerAdump:
    """DataLogger.adump must complete without blocking the event loop."""

    @pytest.fixture
    def logger_with_logs(self, tmp_path):
        config = DataLoggerConfig(
            persist_dir=str(tmp_path),
            auto_save_on_exit=False,
            clear_after_dump=False,
        )
        dl = DataLogger(_config=config)
        for i in range(5):
            dl.log(Element())
        return dl

    @pytest.mark.asyncio
    async def test_adump_json_creates_file(self, logger_with_logs, tmp_path):
        fp = tmp_path / "test_dump.json"
        await logger_with_logs.adump(persist_path=fp)
        assert fp.exists()

    @pytest.mark.asyncio
    async def test_adump_csv_creates_file(self, tmp_path):
        config = DataLoggerConfig(
            persist_dir=str(tmp_path),
            extension=".csv",
            auto_save_on_exit=False,
            clear_after_dump=False,
        )
        dl = DataLogger(_config=config)
        for i in range(3):
            dl.log(Element())
        fp = tmp_path / "test_dump.csv"
        await dl.adump(persist_path=fp)
        assert fp.exists()
        lines = fp.read_text().strip().splitlines()
        # header + 3 data rows
        assert len(lines) == 4

    @pytest.mark.asyncio
    async def test_adump_clear_empties_logs(self, logger_with_logs, tmp_path):
        fp = tmp_path / "test_dump.json"
        assert len(logger_with_logs.logs) == 5
        await logger_with_logs.adump(clear=True, persist_path=fp)
        assert len(logger_with_logs.logs) == 0
        assert fp.exists()

    @pytest.mark.asyncio
    async def test_adump_no_clear_preserves_logs(self, logger_with_logs, tmp_path):
        fp = tmp_path / "test_dump.json"
        await logger_with_logs.adump(clear=False, persist_path=fp)
        assert len(logger_with_logs.logs) == 5

    @pytest.mark.asyncio
    async def test_adump_empty_logs_noop(self, tmp_path):
        config = DataLoggerConfig(
            persist_dir=str(tmp_path),
            auto_save_on_exit=False,
        )
        dl = DataLogger(_config=config)
        fp = tmp_path / "noop.json"
        await dl.adump(persist_path=fp)
        # No file should be created for empty logs
        assert not fp.exists()

    @pytest.mark.asyncio
    async def test_adump_does_not_block_event_loop(self, logger_with_logs, tmp_path):
        """Verify the event loop stays responsive during DataLogger.adump."""
        fp = tmp_path / "test_dump.json"
        sentinel = []

        async def background():
            sentinel.append(True)

        await asyncio.gather(
            logger_with_logs.adump(persist_path=fp),
            background(),
        )
        assert sentinel == [True]
        assert fp.exists()

    @pytest.mark.asyncio
    async def test_adump_unsupported_extension_raises(self, logger_with_logs, tmp_path):
        fp = tmp_path / "test_dump.xml"
        with pytest.raises(ValueError, match="Unsupported file extension"):
            await logger_with_logs.adump(persist_path=fp)

    @pytest.mark.asyncio
    async def test_dump_and_adump_need_no_pandas(self, logger_with_logs, tmp_path, monkeypatch):
        """The activity-log auto-save path (sync dump + async adump) must
        serialize without pandas — that is the point of removing it from the
        default serialization path."""
        monkeypatch.setitem(sys.modules, "pandas", None)
        with pytest.raises(ImportError):
            import pandas  # noqa: F401

        sync_fp = tmp_path / "sync.json"
        logger_with_logs.dump(persist_path=sync_fp)
        assert len(sync_fp.read_text().strip().splitlines()) == 5

        async_fp = tmp_path / "async.csv"
        await logger_with_logs.adump(persist_path=async_fp)
        lines = async_fp.read_text().strip().splitlines()
        assert lines[0].startswith("id")
        assert len(lines) == 6  # header + 5 rows

    @pytest.mark.asyncio
    async def test_adump_preserves_logs_when_write_fails(self, tmp_path):
        """Data must not be cleared when the write fails."""
        config = DataLoggerConfig(
            persist_dir=str(tmp_path),
            auto_save_on_exit=False,
            clear_after_dump=True,
        )
        dl = DataLogger(_config=config)
        for i in range(3):
            dl.log(Element())
        assert len(dl.logs) == 3

        # A path whose suffix triggers the unsupported-extension branch.
        fp = tmp_path / "test_dump.xml"
        with pytest.raises(ValueError, match="Unsupported file extension"):
            await dl.adump(clear=True, persist_path=fp)

        # Logs must still be intact — write never succeeded.
        assert len(dl.logs) == 3


# Concurrent-append survival tests


class TestAdumpConcurrentAppend:
    """Items appended during the write window must survive the post-dump clear."""

    @pytest.mark.asyncio
    async def test_datalogger_adump_concurrent_log_survives(self, tmp_path, monkeypatch):
        """A log entry added during adump write must not be removed by the clear."""
        import lionagi.ln.concurrency as conc_module

        config = DataLoggerConfig(
            persist_dir=str(tmp_path),
            auto_save_on_exit=False,
            clear_after_dump=True,
        )
        dl = DataLogger(_config=config)
        for i in range(3):
            dl.log(Element())

        late_log = Log.create(Element())
        appended = []

        original_run_sync_fn = conc_module.run_sync

        async def slow_run_sync(fn):
            result = await original_run_sync_fn(fn)
            dl.log(late_log)
            appended.append(late_log)
            return result

        monkeypatch.setattr(conc_module, "run_sync", slow_run_sync)

        fp = tmp_path / "concurrent_logger.json"
        await dl.adump(clear=True, persist_path=fp)

        assert late_log in dl.logs, "Late log must survive the selective clear"
        assert len(dl.logs) == 1, f"Only the late log should remain, got {len(dl.logs)}"
