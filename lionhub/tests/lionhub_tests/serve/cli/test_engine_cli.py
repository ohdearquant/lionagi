# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Tests for `li engine run` CLI subcommand: subparser, dispatch, DB persistence, and error paths."""

from __future__ import annotations

import argparse
import asyncio
import importlib
import json
import re
from typing import Any
from unittest.mock import MagicMock

import pytest

from tests._state_path_fixtures import temp_db_path_without_url as temp_db_path_without_url
from tests._state_seed import seed_progression_session

from ._import_guard import (
    ORCHESTRATION_COMMAND_IMPORT_PROBES,
    command_module_imports,
    resolved_imports,
    source_with_line,
)

# Fixtures


def _build_args(**kwargs) -> argparse.Namespace:
    """Build a minimal argparse.Namespace for engine run tests."""
    defaults = {
        "command": "engine",
        "engine_command": "run",
        "kind": "research",
        "spec": "What is GQA?",
        "test_cmd": None,
        "export_dir": None,
        "model": None,
        "max_depth": None,
        "max_agents": None,
        "session_id": None,
        "no_persist": True,  # skip DB by default in unit tests
    }
    defaults.update(kwargs)
    return argparse.Namespace(**defaults)


class _SignalSessionRows:
    """Keep session create/readback facts in the persistence test doubles."""

    def __init__(self):
        self._signal_sessions: dict[str, dict] = {}

    async def get_session(self, session_id):
        row = self._signal_sessions.get(session_id)
        return dict(row) if row is not None else None

    async def create_session(self, session):
        self._signal_sessions.setdefault(session["id"], dict(session))


# Subparser registration


def test_add_engine_subparser_registers_engine_command():
    """add_engine_subparser must register 'engine' as a valid subcommand."""
    from lionhub.serve.cli.engine import add_engine_subparser

    top = argparse.ArgumentParser(prog="li")
    sub = top.add_subparsers(dest="command")
    add_engine_subparser(sub)

    # Should parse without error.
    args = top.parse_args(["engine", "run", "research", "What is GQA?"])
    assert args.command == "engine"
    assert args.kind == "research"
    assert args.spec == "What is GQA?"


def test_all_engine_kinds_are_valid():
    """Every expected kind is accepted by the parser."""
    from lionhub.orchestration.engine_definitions import KIND_META
    from lionhub.serve.cli.engine import add_engine_subparser

    top = argparse.ArgumentParser(prog="li")
    sub = top.add_subparsers(dest="command")
    add_engine_subparser(sub)

    for kind in KIND_META:
        args = top.parse_args(["engine", "run", kind, f"input for {kind}"])
        assert args.kind == kind, f"kind={kind} was not parsed correctly"


def test_invalid_kind_raises_parser_error():
    """An unknown kind must cause argparse to exit (SystemExit)."""
    from lionhub.serve.cli.engine import add_engine_subparser

    top = argparse.ArgumentParser(prog="li")
    sub = top.add_subparsers(dest="command")
    add_engine_subparser(sub)

    with pytest.raises(SystemExit):
        top.parse_args(["engine", "run", "nonexistent-kind", "some input"])


def test_coding_kind_accepts_test_cmd():
    """--test-cmd is stored correctly on the parsed args."""
    from lionhub.serve.cli.engine import add_engine_subparser

    top = argparse.ArgumentParser(prog="li")
    sub = top.add_subparsers(dest="command")
    add_engine_subparser(sub)

    args = top.parse_args(["engine", "run", "coding", "impl BFS", "--test-cmd", "pytest tests/"])
    assert args.kind == "coding"
    assert args.test_cmd == "pytest tests/"


def test_engine_run_accepts_model_and_depth_flags():
    """--model and --max-depth are stored correctly."""
    from lionhub.serve.cli.engine import add_engine_subparser

    top = argparse.ArgumentParser(prog="li")
    sub = top.add_subparsers(dest="command")
    add_engine_subparser(sub)

    args = top.parse_args(
        [
            "engine",
            "run",
            "planning",
            "Build a REST API",
            "--model",
            "claude/sonnet",
            "--max-depth",
            "5",
        ]
    )
    assert args.model == "claude/sonnet"
    assert args.max_depth == 5


# Coding kind: missing --test-cmd → exit 1


async def test_coding_without_test_cmd_returns_1(monkeypatch):
    """'coding' kind without --test-cmd must return exit code 1."""
    import lionhub.orchestration.console as log_mod

    monkeypatch.setattr(log_mod, "log_error", lambda *a, **kw: None)

    from lionhub.serve.cli.engine import _do_engine_run

    args = _build_args(kind="coding", spec="impl BFS", test_cmd=None, no_persist=True)
    result = await _do_engine_run(args)
    assert result == 1


# Successful engine run (mocked engine)


async def test_successful_engine_run_returns_0(monkeypatch, capsys):
    """A mocked engine that returns a string → exit 0 + JSON on stdout."""
    import lionhub.orchestration.console as log_mod
    import lionhub.serve.cli.engine as engine_mod

    monkeypatch.setattr(log_mod, "progress", lambda *a, **kw: None)
    monkeypatch.setattr(log_mod, "warn", lambda *a, **kw: None)

    # Patch import_engine_class to return a mock engine class.
    async def _mock_run(spec, *, on_event=None, **kwargs):
        if on_event:
            on_event({"type": "thinking", "detail": "deep dive"})
        return "This is the research result."

    mock_engine = MagicMock()
    mock_engine._total_agent_failure = False
    mock_engine.run = _mock_run
    MockEngineClass = MagicMock(return_value=mock_engine)
    monkeypatch.setattr(engine_mod, "import_engine_class", lambda m, n: MockEngineClass)

    args = _build_args(kind="research", spec="What is GQA?", no_persist=True)
    result = await engine_mod._do_engine_run(args)

    assert result == 0
    captured = capsys.readouterr()
    output = json.loads(captured.out)
    assert output["result"] == "This is the research result."


async def test_engine_failure_returns_1(monkeypatch):
    """A mocked engine that raises → exit 1."""
    import lionhub.orchestration.console as log_mod
    import lionhub.serve.cli.engine as engine_mod

    monkeypatch.setattr(log_mod, "progress", lambda *a, **kw: None)
    monkeypatch.setattr(log_mod, "warn", lambda *a, **kw: None)
    monkeypatch.setattr(log_mod, "log_error", lambda *a, **kw: None)

    async def _mock_run_fail(spec, *, on_event=None, **kwargs):
        raise RuntimeError("LLM unavailable")

    mock_engine = MagicMock()
    mock_engine._total_agent_failure = False
    mock_engine.run = _mock_run_fail
    MockEngineClass = MagicMock(return_value=mock_engine)
    monkeypatch.setattr(engine_mod, "import_engine_class", lambda m, n: MockEngineClass)

    args = _build_args(kind="planning", spec="Build something", no_persist=True)
    result = await engine_mod._do_engine_run(args)
    assert result == 1


# Pydantic model result — CodeResultRecorded real shape


async def test_code_result_recorded_shape_serialized(monkeypatch, capsys):
    """CodingEngine's CodeResultRecorded shape is serialized correctly; no crash when export_dir is absent."""
    import lionhub.orchestration.console as log_mod
    import lionhub.serve.cli.engine as engine_mod

    monkeypatch.setattr(log_mod, "progress", lambda *a, **kw: None)
    monkeypatch.setattr(log_mod, "warn", lambda *a, **kw: None)

    # Simulate the real CodeResultRecorded.model_dump() output — no export_dir field.
    real_coding_dump = {
        "passed": True,
        "measurements": {"rounds": 1, "test_runs": 1, "returncode": 0},
        "caveats": [],
        "experiment_ref": "",
        "verdict_ref": "",
    }

    pydantic_result = MagicMock()
    pydantic_result.model_dump = MagicMock(return_value=real_coding_dump)

    async def _mock_run(spec, *, on_event=None, **kwargs):
        return pydantic_result

    mock_engine = MagicMock()
    mock_engine._total_agent_failure = False
    mock_engine.run = _mock_run
    MockEngineClass = MagicMock(return_value=mock_engine)
    monkeypatch.setattr(engine_mod, "import_engine_class", lambda m, n: MockEngineClass)

    args = _build_args(
        kind="coding",
        spec="impl BFS",
        test_cmd="pytest",
        no_persist=True,
    )
    result = await engine_mod._do_engine_run(args)

    assert result == 0
    captured = capsys.readouterr()
    output = json.loads(captured.out)
    assert output["passed"] is True
    assert "measurements" in output
    # No export_dir in CodeResultRecorded, no args.export_dir → None in DB (verified
    # in export_dir persistence tests below).


# export_dir persistence — sourced from args, not result model


async def test_export_dir_persisted_from_args_coding(monkeypatch, capsys):
    """--export-dir is written to the DB for 'coding' (CodeResultRecorded has no export_dir field)."""
    import lionhub.orchestration.console as log_mod
    import lionhub.serve.cli.engine as engine_mod
    import lionhub.state.db as db_mod

    monkeypatch.setattr(log_mod, "progress", lambda *a, **kw: None)
    monkeypatch.setattr(log_mod, "warn", lambda *a, **kw: None)

    # Real CodeResultRecorded dump — NO export_dir key.
    real_coding_dump = {
        "passed": True,
        "measurements": {"rounds": 1},
        "caveats": [],
        "experiment_ref": "",
        "verdict_ref": "",
    }
    pydantic_result = MagicMock()
    pydantic_result.model_dump = MagicMock(return_value=real_coding_dump)

    async def _mock_run(spec, *, on_event=None, **kwargs):
        return pydantic_result

    mock_engine = MagicMock()
    mock_engine._total_agent_failure = False
    mock_engine.run = _mock_run
    MockEngineClass = MagicMock(return_value=mock_engine)
    monkeypatch.setattr(engine_mod, "import_engine_class", lambda m, n: MockEngineClass)

    update_calls: list[dict] = []

    class MockStateDB(_SignalSessionRows):
        async def open(self):
            pass

        async def close(self):
            pass

        async def create_progression(self, prog_id, collection=None):
            pass

        async def update_status(self, entity_type, entity_id, *, new_status, reason_code, **kw):
            pass

        async def insert_engine_run(self, *, run_id, kind, spec_json, started_at, session_id=None):
            pass

        async def update_engine_run(
            self, run_id, *, status, ended_at=None, export_dir=None, error=None
        ):
            update_calls.append({"status": status, "export_dir": export_dir})

    monkeypatch.setattr(db_mod, "StateDB", MockStateDB)

    args = _build_args(
        kind="coding",
        spec="impl BFS",
        test_cmd="pytest tests/",
        export_dir="/tmp/real-export",
        no_persist=False,
    )
    rc = await engine_mod._do_engine_run(args)

    assert rc == 0
    completed = [c for c in update_calls if c["status"] == "completed"]
    assert completed, "no completed update call"
    assert completed[0]["export_dir"] == "/tmp/real-export", (
        f"expected /tmp/real-export, got {completed[0]['export_dir']!r}"
    )


async def test_export_dir_persisted_from_args_hypothesis(monkeypatch, capsys):
    """--export-dir is written to the DB for 'hypothesis' (engine returns a plain string)."""
    import lionhub.orchestration.console as log_mod
    import lionhub.serve.cli.engine as engine_mod
    import lionhub.state.db as db_mod

    monkeypatch.setattr(log_mod, "progress", lambda *a, **kw: None)
    monkeypatch.setattr(log_mod, "warn", lambda *a, **kw: None)

    async def _mock_run(spec, *, on_event=None, **kwargs):
        # Hypothesis engine returns a plain string report.
        return "Hypothesis: X causes Y because Z."

    mock_engine = MagicMock()
    mock_engine._total_agent_failure = False
    mock_engine.run = _mock_run
    MockEngineClass = MagicMock(return_value=mock_engine)
    monkeypatch.setattr(engine_mod, "import_engine_class", lambda m, n: MockEngineClass)

    update_calls: list[dict] = []

    class MockStateDB(_SignalSessionRows):
        async def open(self):
            pass

        async def close(self):
            pass

        async def create_progression(self, prog_id, collection=None):
            pass

        async def update_status(self, entity_type, entity_id, *, new_status, reason_code, **kw):
            pass

        async def insert_engine_run(self, *, run_id, kind, spec_json, started_at, session_id=None):
            pass

        async def update_engine_run(
            self, run_id, *, status, ended_at=None, export_dir=None, error=None
        ):
            update_calls.append({"status": status, "export_dir": export_dir})

    monkeypatch.setattr(db_mod, "StateDB", MockStateDB)

    args = _build_args(
        kind="hypothesis",
        spec="Finding: X causes Y",
        export_dir="/tmp/hypo-export",
        no_persist=False,
    )
    rc = await engine_mod._do_engine_run(args)

    assert rc == 0
    completed = [c for c in update_calls if c["status"] == "completed"]
    assert completed, "no completed update call"
    assert completed[0]["export_dir"] == "/tmp/hypo-export", (
        f"expected /tmp/hypo-export, got {completed[0]['export_dir']!r}"
    )


async def test_export_dir_none_when_not_passed(monkeypatch, capsys):
    """No --export-dir → export_dir=None in the DB update (not a stale string)."""
    import lionhub.orchestration.console as log_mod
    import lionhub.serve.cli.engine as engine_mod
    import lionhub.state.db as db_mod

    monkeypatch.setattr(log_mod, "progress", lambda *a, **kw: None)
    monkeypatch.setattr(log_mod, "warn", lambda *a, **kw: None)

    async def _mock_run(spec, *, on_event=None, **kwargs):
        return "Research findings."

    mock_engine = MagicMock()
    mock_engine._total_agent_failure = False
    mock_engine.run = _mock_run
    MockEngineClass = MagicMock(return_value=mock_engine)
    monkeypatch.setattr(engine_mod, "import_engine_class", lambda m, n: MockEngineClass)

    update_calls: list[dict] = []
    created_sessions: list[dict] = []

    class MockStateDB(_SignalSessionRows):
        async def open(self):
            pass

        async def close(self):
            pass

        async def create_progression(self, prog_id, collection=None):
            pass

        async def create_session(self, session):
            await super().create_session(session)
            created_sessions.append(session)

        async def update_status(self, entity_type, entity_id, *, new_status, reason_code, **kw):
            pass

        async def insert_engine_run(self, *, run_id, kind, spec_json, started_at, session_id=None):
            pass

        async def update_engine_run(
            self, run_id, *, status, ended_at=None, export_dir=None, error=None
        ):
            update_calls.append({"status": status, "export_dir": export_dir})

    monkeypatch.setattr(db_mod, "StateDB", MockStateDB)

    args = _build_args(kind="research", spec="GQA", no_persist=False, export_dir=None)
    rc = await engine_mod._do_engine_run(args)

    assert rc == 0
    completed = [c for c in update_calls if c["status"] == "completed"]
    assert completed[0]["export_dir"] is None
    markers = created_sessions[0]["node_metadata"]
    assert markers["pid"] > 0
    assert markers["pid_create_time"] > 0
    assert markers["process_identity_mode"] == "local"


# Cancellation handling — BaseException paths


async def test_cancelled_error_marks_row_cancelled(monkeypatch):
    """asyncio.CancelledError → row status='cancelled', db closed, error re-raised."""
    import lionhub.orchestration.console as log_mod
    import lionhub.serve.cli.engine as engine_mod
    import lionhub.state.db as db_mod

    monkeypatch.setattr(log_mod, "progress", lambda *a, **kw: None)
    monkeypatch.setattr(log_mod, "warn", lambda *a, **kw: None)
    monkeypatch.setattr(log_mod, "log_error", lambda *a, **kw: None)

    async def _mock_run_cancel(spec, *, on_event=None, **kwargs):
        raise asyncio.CancelledError("test cancel")

    mock_engine = MagicMock()
    mock_engine._total_agent_failure = False
    mock_engine.run = _mock_run_cancel
    MockEngineClass = MagicMock(return_value=mock_engine)
    monkeypatch.setattr(engine_mod, "import_engine_class", lambda m, n: MockEngineClass)

    insert_calls: list[dict] = []
    update_calls: list[dict] = []
    close_count = [0]

    class MockStateDB(_SignalSessionRows):
        async def open(self):
            pass

        async def close(self):
            close_count[0] += 1

        async def create_progression(self, prog_id, collection=None):
            pass

        async def update_status(self, entity_type, entity_id, *, new_status, reason_code, **kw):
            pass

        async def insert_engine_run(self, *, run_id, kind, spec_json, started_at, session_id=None):
            insert_calls.append({"run_id": run_id, "kind": kind})

        async def update_engine_run(
            self, run_id, *, status, ended_at=None, export_dir=None, error=None
        ):
            update_calls.append({"run_id": run_id, "status": status, "error": error})

    monkeypatch.setattr(db_mod, "StateDB", MockStateDB)

    args = _build_args(kind="research", spec="test", no_persist=False)
    with pytest.raises(asyncio.CancelledError):
        await engine_mod._do_engine_run(args)

    # Row must be marked 'cancelled', not left as 'running'.
    assert len(insert_calls) == 1
    cancelled_updates = [c for c in update_calls if c["status"] == "cancelled"]
    assert cancelled_updates, f"expected a 'cancelled' update; got {update_calls}"
    assert cancelled_updates[0]["error"] is not None
    # DB must be closed.
    assert close_count[0] == 1


async def test_keyboard_interrupt_marks_row_cancelled(monkeypatch):
    """KeyboardInterrupt → row status='cancelled', db closed, re-raised."""
    import lionhub.orchestration.console as log_mod
    import lionhub.serve.cli.engine as engine_mod
    import lionhub.state.db as db_mod

    monkeypatch.setattr(log_mod, "progress", lambda *a, **kw: None)
    monkeypatch.setattr(log_mod, "warn", lambda *a, **kw: None)
    monkeypatch.setattr(log_mod, "log_error", lambda *a, **kw: None)

    async def _mock_run_interrupt(spec, *, on_event=None, **kwargs):
        raise KeyboardInterrupt("SIGINT simulation")

    mock_engine = MagicMock()
    mock_engine._total_agent_failure = False
    mock_engine.run = _mock_run_interrupt
    MockEngineClass = MagicMock(return_value=mock_engine)
    monkeypatch.setattr(engine_mod, "import_engine_class", lambda m, n: MockEngineClass)

    update_calls: list[dict] = []
    close_count = [0]

    class MockStateDB(_SignalSessionRows):
        async def open(self):
            pass

        async def close(self):
            close_count[0] += 1

        async def create_progression(self, prog_id, collection=None):
            pass

        async def update_status(self, entity_type, entity_id, *, new_status, reason_code, **kw):
            pass

        async def insert_engine_run(self, *, run_id, kind, spec_json, started_at, session_id=None):
            pass

        async def update_engine_run(
            self, run_id, *, status, ended_at=None, export_dir=None, error=None
        ):
            update_calls.append({"status": status})

    monkeypatch.setattr(db_mod, "StateDB", MockStateDB)

    args = _build_args(kind="planning", spec="test", no_persist=False)
    with pytest.raises(KeyboardInterrupt):
        await engine_mod._do_engine_run(args)

    cancelled = [c for c in update_calls if c["status"] == "cancelled"]
    assert cancelled, f"expected 'cancelled' update; got {update_calls}"
    assert close_count[0] == 1


# StateDB persistence paths


async def test_db_insert_called_on_success(monkeypatch, capsys):
    """With no_persist=False, insert_engine_run and update_engine_run are called."""
    import lionhub.orchestration.console as log_mod
    import lionhub.serve.cli.engine as engine_mod
    import lionhub.state.db as db_mod

    monkeypatch.setattr(log_mod, "progress", lambda *a, **kw: None)
    monkeypatch.setattr(log_mod, "warn", lambda *a, **kw: None)

    async def _mock_run(spec, *, on_event=None, **kwargs):
        return "done"

    mock_engine = MagicMock()
    mock_engine._total_agent_failure = False
    mock_engine.run = _mock_run
    MockEngineClass = MagicMock(return_value=mock_engine)
    monkeypatch.setattr(engine_mod, "import_engine_class", lambda m, n: MockEngineClass)

    insert_calls: list[dict] = []
    update_calls: list[dict] = []

    class MockStateDB(_SignalSessionRows):
        async def open(self):
            pass

        async def close(self):
            pass

        async def create_progression(self, prog_id, collection=None):
            pass

        async def update_status(self, entity_type, entity_id, *, new_status, reason_code, **kw):
            pass

        async def insert_engine_run(self, *, run_id, kind, spec_json, started_at, session_id=None):
            insert_calls.append({"run_id": run_id, "kind": kind})

        async def update_engine_run(
            self, run_id, *, status, ended_at=None, export_dir=None, error=None
        ):
            update_calls.append({"run_id": run_id, "status": status})

    # Patch StateDB in the db module so the `from lionhub.state.db import StateDB`
    # inside _do_engine_run picks up the mock.
    monkeypatch.setattr(db_mod, "StateDB", MockStateDB)

    args = _build_args(kind="research", spec="test topic", no_persist=False)
    rc = await engine_mod._do_engine_run(args)

    assert rc == 0
    assert len(insert_calls) == 1
    assert insert_calls[0]["kind"] == "research"
    assert any(c["status"] == "completed" for c in update_calls)


async def test_no_persist_skips_db(monkeypatch, capsys):
    """--no-persist flag means no DB calls are made."""
    import lionhub.orchestration.console as log_mod
    import lionhub.serve.cli.engine as engine_mod
    import lionhub.state.db as db_mod

    monkeypatch.setattr(log_mod, "progress", lambda *a, **kw: None)
    monkeypatch.setattr(log_mod, "warn", lambda *a, **kw: None)

    async def _mock_run(spec, *, on_event=None, **kwargs):
        return "no persist result"

    mock_engine = MagicMock()
    mock_engine._total_agent_failure = False
    mock_engine.run = _mock_run
    MockEngineClass = MagicMock(return_value=mock_engine)
    monkeypatch.setattr(engine_mod, "import_engine_class", lambda m, n: MockEngineClass)

    db_opened = []

    class FailingStateDB:
        async def open(self):
            db_opened.append(True)
            raise AssertionError("StateDB should not be opened with --no-persist")

    monkeypatch.setattr(db_mod, "StateDB", FailingStateDB)

    args = _build_args(kind="research", spec="test", no_persist=True)
    rc = await engine_mod._do_engine_run(args)

    assert rc == 0
    assert not db_opened, "StateDB.open() was called despite --no-persist"


# Import-failure closes the DB


async def test_import_failure_closes_db(monkeypatch):
    """When import_engine_class raises, the open DB handle must still be closed."""
    import lionhub.orchestration.console as log_mod
    import lionhub.serve.cli.engine as engine_mod
    import lionhub.state.db as db_mod

    monkeypatch.setattr(log_mod, "progress", lambda *a, **kw: None)
    monkeypatch.setattr(log_mod, "warn", lambda *a, **kw: None)
    monkeypatch.setattr(log_mod, "log_error", lambda *a, **kw: None)

    def _failing_import(module, name):
        raise ImportError(f"cannot import {name} from {module}")

    monkeypatch.setattr(engine_mod, "import_engine_class", _failing_import)

    close_count = [0]
    update_calls: list[dict] = []

    class MockStateDB(_SignalSessionRows):
        async def open(self):
            pass

        async def close(self):
            close_count[0] += 1

        async def create_progression(self, prog_id, collection=None):
            pass

        async def update_status(self, entity_type, entity_id, *, new_status, reason_code, **kw):
            pass

        async def insert_engine_run(self, *, run_id, kind, spec_json, started_at, session_id=None):
            pass

        async def update_engine_run(
            self, run_id, *, status, ended_at=None, export_dir=None, error=None
        ):
            update_calls.append({"status": status})

    monkeypatch.setattr(db_mod, "StateDB", MockStateDB)

    args = _build_args(kind="research", spec="test", no_persist=False)
    rc = await engine_mod._do_engine_run(args)

    assert rc == 1
    assert close_count[0] == 1, "DB was not closed after import failure"
    assert any(c["status"] == "failed" for c in update_calls)


# run_engine dispatch (synchronous entry point)


def test_run_engine_dispatches_run_subcommand(monkeypatch):
    """run_engine with engine_command='run' calls _do_engine_run via run_async."""
    import lionhub.orchestration.console as log_mod
    import lionhub.serve.cli.engine as engine_mod

    called_with = []

    async def _mock_do_engine_run(args):
        called_with.append(args)
        return 0

    monkeypatch.setattr(engine_mod, "_do_engine_run", _mock_do_engine_run)
    monkeypatch.setattr(log_mod, "log_error", lambda *a, **kw: None)

    # Patch run_async to execute the coroutine synchronously in a fresh event loop.
    import lionagi.ln.concurrency as conc_mod

    monkeypatch.setattr(conc_mod, "run_async", lambda coro: asyncio.run(coro))

    from lionhub.serve.cli.engine import run_engine

    args = _build_args(kind="research", spec="test", no_persist=True)
    rc = run_engine(args)
    assert rc == 0
    assert len(called_with) == 1


def test_run_engine_unknown_subcommand_returns_1(monkeypatch):
    """Unknown engine subcommand → exit 1."""
    import lionhub.orchestration.console as log_mod

    monkeypatch.setattr(log_mod, "log_error", lambda *a, **kw: None)

    from lionhub.serve.cli.engine import run_engine

    args = _build_args()
    args.engine_command = "unknown-cmd"

    rc = run_engine(args)
    assert rc == 1


# Main entrypoint: 'engine' command is routed in main()


def test_main_routes_engine_command(monkeypatch):
    """main() routes 'engine run ...' to run_engine."""
    import lionhub.orchestration.console as log_mod

    monkeypatch.setattr(log_mod, "configure_cli_logging", lambda *a: None)

    # Get the actual main.py module (not the main() function exported via __init__)
    main_module = importlib.import_module("lionhub.serve.cli.main")
    engine_mod = importlib.import_module("lionhub.serve.cli.engine")

    from lionhub.serve.cli import catalog
    from lionhub.serve.cli.registration import _MARKER_ATTR

    run_engine_calls = []

    def _mock_run_engine(args):
        run_engine_calls.append(args)
        return 0

    # The real `run_engine` carries the auto-registration marker as a property
    # of the function object itself (not the module attribute); copy it onto
    # the mock, and claim the seed module's `__module__` too, so the typed CLI
    # seam still finds exactly one matching `engine` marker.
    setattr(_mock_run_engine, _MARKER_ATTR, getattr(engine_mod.run_engine, _MARKER_ATTR))
    _mock_run_engine.__module__ = engine_mod.__name__
    monkeypatch.setattr(engine_mod, "run_engine", _mock_run_engine)

    # 'engine run research <spec>' — must be routed to run_engine. The seed
    # registry is isolated so this test's monkeypatch is what gets discovered,
    # regardless of whether another test already realized the "engine" seed.
    monkeypatch.setattr(catalog, "_cli_realized", {})
    rc = main_module.main(["engine", "run", "research", "test topic"])
    assert rc == 0
    assert len(run_engine_calls) == 1
    assert run_engine_calls[0].command == "engine"


@pytest.mark.parametrize(
    ("mode", "expected_status", "expected_reason", "exit_code"),
    [
        pytest.param("persist", "completed", "run.completed.ok", 0, id="completed"),
        pytest.param("fail", "failed", "run.failed.exception", 1, id="failed"),
        pytest.param("no-persist", None, None, 0, id="no-persist"),
    ],
)
def test_engine_run_terminal_notice_uses_cli_sender(
    monkeypatch, tmp_path, mode, expected_status, expected_reason, exit_code
):
    pytest.importorskip("aiosqlite", reason="aiosqlite not installed")

    import lionhub.serve.cli.engine as engine_mod
    import lionhub.state.db as db_mod
    from lionhub.serve.cli.main import main
    from lionhub.state.lifecycle import notify_settings
    from lionhub.state.lifecycle.callbacks import DEFAULT_TERMINAL_CALLBACKS

    db_path = tmp_path / "state.db"
    output_dir = tmp_path / "export"
    state_db = db_mod.StateDB
    monkeypatch.setattr(db_mod, "StateDB", lambda: state_db(db_path))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(DEFAULT_TERMINAL_CALLBACKS, "_registrations", {})
    settings = {
        "notify": {
            "on_terminal": {
                "enabled": True,
                "adapter": {"kind": "exec", "argv": ["capture-notice"]},
            },
        },
    }
    from pathlib import Path

    monkeypatch.setattr(
        notify_settings,
        "settings_layers",
        lambda *args, **kwargs: [(Path("settings.yaml"), settings)],
    )
    notices = []

    class FakeNotifier:
        returncode = 0

        async def communicate(self, payload):
            notices.append(json.loads(payload))
            return b"", b""

    async def fake_spawn(argv, _env, _group_marker):
        assert argv == ("capture-notice",)
        return FakeNotifier(), None

    monkeypatch.setattr(notify_settings, "_spawn_in_group", fake_spawn)

    class FakeEngine:
        async def run(self, spec, *, on_event, session, export_dir):
            assert export_dir == str(output_dir)
            settings.clear()  # The process-wide handler owns the startup settings snapshot.
            if mode == "fail":
                raise RuntimeError("engine failed")
            return "done"

    monkeypatch.setattr(engine_mod, "import_engine_class", lambda *_: FakeEngine)
    argv = [
        "engine",
        "run",
        "hypothesis",
        "Finding: X causes Y",
        "--notify-sender",
        "Review desk",
        "--export-dir",
        str(output_dir),
    ]
    if mode == "no-persist":
        argv.append("--no-persist")

    assert main(argv) == exit_code
    if mode == "no-persist":
        assert notices == []
        assert not db_path.exists()
        return

    async def persisted_run():
        async with state_db(db_path) as db:
            (row,) = await db.list_engine_runs()
            return row, await db.get_session(row["id"])

    engine_row, session_row = asyncio.run(persisted_run())
    run_id = engine_row["id"]
    assert engine_row["status"] == session_row["status"] == expected_status
    (notice,) = notices
    assert notice["schema_version"] == 1
    assert notice["run_id"] == run_id
    assert notice["entity"] == {"kind": "session", "id": session_row["id"]}
    assert notice["status"] == expected_status
    assert notice["reason_code"] == expected_reason
    assert notice["label"] is None
    assert notice["sender"] == "Review desk"
    assert notice["cwd"] == str(tmp_path.resolve())
    assert notice["output_dir"] == (str(output_dir) if mode == "persist" else None)
    assert f"notify.settings.on_terminal.session.{run_id}" not in DEFAULT_TERMINAL_CALLBACKS


# Signal persistence integration: engine run → session_signals table


async def test_current_cli_engine_events_use_a_separate_id_from_the_running_row(
    temp_db_path_without_url, monkeypatch
):
    """ADR-0123 A1 row 2. Exercise both allocations through a controlled no-work engine."""
    import lionhub.serve.cli.engine as engine_cli
    from lionhub.orchestration.engines.engine import Engine
    from lionhub.state.db import StateDB

    events = []
    running_rows = []
    instance_ids = []

    class LocalEngine(Engine):
        async def _run(self, run, spec):
            async with StateDB(temp_db_path_without_url) as reader:
                running_rows.extend(await reader.list_engine_runs())
            instance_ids.append(run.run_id)
            callback = MagicMock(wraps=run.on_event)
            monkeypatch.setattr(run, "on_event", callback)
            run.notify("phase", step="one")
            run.notify("phase", step="two")
            events.extend(call.args[0] for call in callback.call_args_list)
            return "done"

    monkeypatch.setattr(engine_cli, "import_engine_class", lambda *_: LocalEngine)
    args = _build_args(no_persist=False)
    assert await engine_cli._do_engine_run(args) == 0

    (row,) = running_rows
    (instance_id,) = instance_ids
    assert re.fullmatch(r"[0-9a-f]{12}", instance_id)
    assert re.fullmatch(r"[0-9a-f]{32}", row["id"])
    assert instance_id != row["id"]
    assert (row["kind"], row["status"], row["session_id"]) == ("research", "running", None)
    assert isinstance(row["started_at"], float) and row["ended_at"] is None
    assert events == [
        {"type": "phase", "engine_instance_id": instance_id, "step": "one"},
        {"type": "phase", "engine_instance_id": instance_id, "step": "two"},
    ]
    async with StateDB(temp_db_path_without_url) as reader:
        terminal = await reader.get_engine_run(row["id"])
        assert terminal["status"] == "completed"
        assert isinstance(terminal["ended_at"], float)
        assert await reader.get_engine_run(instance_id) is None


async def test_engine_run_signals_land_in_session_signals(tmp_path):
    """Signals emitted via the engine session observer land in session_signals with correct kinds and monotone seq."""
    aiosqlite = pytest.importorskip("aiosqlite", reason="aiosqlite not installed")  # noqa: F841

    from lionagi.session.session import Session
    from lionagi.session.signal import NodeCompleted, NodeStarted, RunStart
    from lionhub.state.db import StateDB

    db_path = tmp_path / "state.db"
    run_id = "engine-sig-test-001"

    async with StateDB(db_path) as db:
        # Replicate the sessions/progressions row creation done by _do_engine_run.
        prog_id = f"{run_id}-prog"
        await seed_progression_session(
            db,
            id=run_id,
            created_at=100.0,
            progression_id=prog_id,
            name="engine:research",
            status="running",
            invocation_kind=None,
        )

        # Bind persistence the same way _do_engine_run does.
        session = Session()
        session.observer.bind_db_persistence(run_id, db=db)

        # Emit signals the way the engine's EngineRun.emit() would.
        await session.observer.emit(RunStart())
        await session.observer.emit(NodeStarted(op_id="node-1", name="step1"))
        await session.observer.emit(NodeCompleted(op_id="node-1", name="step1", elapsed=0.3))

        rows = await db.get_session_signals_after(run_id, 0)

    assert len(rows) == 3
    assert rows[0]["kind"] == "RunStart"
    assert rows[1]["kind"] == "NodeStarted"
    assert rows[2]["kind"] == "NodeCompleted"
    assert rows[1]["op_id"] == "node-1"
    assert rows[2]["payload"]["elapsed"] == pytest.approx(0.3)
    # seq must be monotone starting at 1.
    assert [r["seq"] for r in rows] == [1, 2, 3]


async def test_engine_run_skips_signal_binding_on_session_id_collision(
    monkeypatch, tmp_path, capsys
):
    """An existing sessions row under the run's id must not be hijacked; signal binding is disabled."""
    pytest.importorskip("aiosqlite", reason="aiosqlite not installed")

    import functools
    import uuid as uuid_mod

    import lionhub.orchestration.console as log_mod
    import lionhub.serve.cli.engine as engine_mod
    import lionhub.state.db as db_mod
    from lionhub.state.db import StateDB

    monkeypatch.setattr(log_mod, "progress", lambda *a, **kw: None)
    # warn is imported into engine.py's namespace; patch it there.
    warns: list[str] = []
    monkeypatch.setattr(engine_mod, "warn", warns.append)

    db_path = tmp_path / "state.db"
    fixed = uuid_mod.uuid4()
    monkeypatch.setattr(engine_mod.uuid, "uuid4", lambda: fixed)
    run_id = fixed.hex

    # Pre-seed an unrelated, already-terminal session under the colliding id.
    async with StateDB(db_path) as db:
        await seed_progression_session(
            db,
            id=run_id,
            created_at=50.0,
            progression_id="other-prog",
            name="unrelated-session",
            status="completed",
            invocation_kind=None,
        )

    monkeypatch.setattr(db_mod, "StateDB", functools.partial(StateDB, db_path))

    captured: dict = {}

    async def _mock_run(spec, *, on_event=None, session=None, **kwargs):
        captured["session"] = session
        if session is not None:
            from lionagi.session.signal import NodeStarted

            await session.observer.emit(NodeStarted(op_id="n1", name="step"))
        return "done"

    mock_engine = MagicMock()
    mock_engine._total_agent_failure = False
    mock_engine.run = _mock_run
    monkeypatch.setattr(
        engine_mod, "import_engine_class", lambda m, n: MagicMock(return_value=mock_engine)
    )

    args = _build_args(kind="research", spec="GQA", no_persist=False)
    rc = await engine_mod._do_engine_run(args)
    assert rc == 0

    # Collision detected → no session passed to the engine, warn emitted.
    assert captured["session"] is None
    assert any("already exists" in w for w in warns)

    async with StateDB(db_path) as db:
        # The unrelated row is untouched (status NOT mirrored).
        row = await db.get_session(run_id)
        assert row["name"] == "unrelated-session"
        assert row["status"] == "completed"
        # No signals were appended under the hijacked id.
        assert await db.get_session_signals_after(run_id, 0) == []
        # The engine_runs record itself still persisted.
        runs = await db.get_engine_run(run_id)
        assert runs is not None


async def test_maybe_update_db_mirrors_engines_ended_at_onto_the_session(tmp_path):
    """_maybe_update_db's engine_runs write and its mirrored session
    update_status() call must agree on ended_at -- the caller-supplied
    timestamp, not whatever time.time() the centralizer stamps on its own."""
    pytest.importorskip("aiosqlite", reason="aiosqlite not installed")

    from lionhub.serve.cli.engine import _maybe_update_db
    from lionhub.state.db import StateDB

    db_path = tmp_path / "state.db"
    run_id = "engine-ended-at-test-001"

    async with StateDB(db_path) as db:
        prog_id = f"{run_id}-prog"
        await seed_progression_session(
            db,
            id=run_id,
            created_at=100.0,
            progression_id=prog_id,
            name="engine:research",
            status="running",
            started_at=100.0,
            invocation_kind=None,
        )
        await db.insert_engine_run(
            run_id=run_id,
            kind="research",
            spec_json={"spec": "GQA"},
            started_at=100.0,
            session_id=run_id,
        )

        await _maybe_update_db(
            db,
            run_id,
            "completed",
            ended_at=130.0,
            signal_session_id=run_id,
        )

        session_row = await db.get_session(run_id)
        engine_row = await db.get_engine_run(run_id)

    assert engine_row["ended_at"] == 130.0
    assert session_row["ended_at"] == 130.0
    assert session_row["duration_ms"] == pytest.approx(30000.0)


@pytest.mark.parametrize("failure", ["broken", "missing"])
async def test_actual_engine_import_failure_is_logged_stored_and_closed(
    engine_import_package, monkeypatch, failure
):
    import lionhub.serve.cli.engine as engine_module
    import lionhub.state.db as db_module

    package, _ = engine_import_package
    (package / "engine.py").write_text(f"from . import {failure}\nraise {failure}\n")
    monkeypatch.setitem(
        engine_module.KIND_META,
        "research",
        {"cls_path": ("_engine_loader_fixture.engine", "SelectedEngine"), "pos_arg": "topic"},
    )
    errors, updates, outcomes, closed = [], [], [], []
    monkeypatch.setattr(engine_module, "log_error", errors.append)
    monkeypatch.setattr(engine_module, "warn", lambda *args, **kwargs: None)

    class RecordingDB(_SignalSessionRows):
        async def open(self):
            pass

        async def close(self):
            closed.append(True)

        async def insert_engine_run(self, **kwargs):
            pass

        async def create_progression(self, progression_id):
            pass

        async def update_status(self, *args, **kwargs):
            pass

        async def update_engine_run(self, run_id, **kwargs):
            updates.append(kwargs)

        async def record_engine_run_outcome(self, run_id, outcome):
            outcomes.append(outcome)

    monkeypatch.setattr(db_module, "StateDB", RecordingDB)
    assert await engine_module._do_engine_run(_build_args(no_persist=False)) == 1
    expected = (
        "Failed to import module _engine_loader_fixture.engine: engine module broke"
        if failure == "broken"
        else "missing engine dependency"
    )
    assert errors == [f"failed to import engine class for kind 'research': {expected}"]
    assert len(updates) == 1
    assert updates[0]["status"] == "failed"
    assert updates[0]["error"] == expected
    assert len(outcomes) == 1
    assert outcomes[0]["reason_code"] == "import_failure"
    assert closed == [True]


def test_engine_definitions_live_in_a_private_module_without_command_imports() -> None:
    """The engine kind registry and class loader live in the shared definitions module,
    which sits under the engine command and Studio, so it must not import any
    command module."""
    definitions = importlib.import_module("lionhub.orchestration.engine_definitions")
    engine_module = importlib.import_module("lionhub.serve.cli.engine")

    assert isinstance(definitions.KIND_META, dict)
    assert callable(definitions.import_engine_class)
    assert not hasattr(engine_module, "_KIND_META")
    assert not hasattr(engine_module, "_import_engine_class")

    assert (
        command_module_imports(resolved_imports(definitions.__file__, "lionhub.orchestration"))
        == set()
    )


@pytest.mark.parametrize(
    "probe",
    ORCHESTRATION_COMMAND_IMPORT_PROBES,
)
def test_engine_definitions_guard_rejects_a_command_import(
    probe: str, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The layering guard rejects CLI command imports from the shared module's package,
    whether the command is named by its module or imported from its parent."""
    definitions = importlib.import_module("lionhub.orchestration.engine_definitions")

    patched = source_with_line(definitions.__file__, probe, tmp_path)
    monkeypatch.setattr(definitions, "__file__", str(patched))
    with pytest.raises(AssertionError):
        test_engine_definitions_live_in_a_private_module_without_command_imports()
