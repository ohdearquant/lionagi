# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Durable replay uses global notification settings, never project settings."""

from __future__ import annotations

import os
import sys
import types
import uuid
from pathlib import Path

import pytest

from lionhub.orchestration.scheduler import terminal_reconciliation as terminal
from lionhub.state.db import StateDB
from lionhub.state.lifecycle.deliveries import is_acknowledged
from lionhub.state.lifecycle.reconciler import TerminalReconciler
from tests._state_seed import seed_progression_session


@pytest.mark.parametrize("global_enabled", [False, True], ids=["project-only", "global-control"])
@pytest.mark.asyncio
async def test_replay_uses_global_settings_only(
    terminal_callbacks, tmp_path, monkeypatch, global_enabled
):
    home = tmp_path / "home"
    daemon = tmp_path / "daemon"
    project = daemon / "project"
    for directory in (home / ".lionagi", daemon / ".lionagi", project / ".lionagi"):
        directory.mkdir(parents=True)
    global_file = home / ".lionagi" / "settings.yaml"
    daemon_file = daemon / ".lionagi" / "settings.yaml"
    project_file = project / ".lionagi" / "settings.yaml"
    for file, name in ((project_file, "project"), (daemon_file, "daemon")):
        file.write_text(
            "notify:\n  on_terminal:\n    enabled: true\n    adapter:\n"
            f"      kind: python\n      ref: terminal_path_{name}:handle\n",
            encoding="utf-8",
        )
    if global_enabled:
        global_file.write_text(
            "notify:\n  on_terminal:\n    enabled: true\n    adapter:\n"
            "      kind: python\n      ref: terminal_path_global:handle\n",
            encoding="utf-8",
        )
    else:
        global_file.write_text("{}\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LIONAGI_HOME", str(home / ".lionagi"))
    monkeypatch.chdir(daemon)
    seen = []
    for name in ("global", "project", "daemon"):
        adapter = types.ModuleType(f"terminal_path_{name}")
        adapter.handle = lambda envelope, name=name: seen.append((name, envelope.event_id))
        monkeypatch.setitem(sys.modules, adapter.__name__, adapter)

    opened = []
    real_open = os.open
    settings_files = {global_file, project_file, daemon_file}

    def recording_open(path, *args, **kwargs):
        if isinstance(path, (str, bytes, os.PathLike)):
            candidate = Path(os.fsdecode(path))
            if candidate in settings_files:
                opened.append(candidate)
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", recording_open)
    consumer = "global-settings-test"
    async with StateDB(tmp_path / "state.db") as db:
        await db.create_project("alpha", path=str(project))
        session_id, progression_id = str(uuid.uuid4()), str(uuid.uuid4())
        await seed_progression_session(
            db, id=session_id, progression_id=progression_id, status="running", project="alpha"
        )
        assert await db.update_status(
            "session", session_id, new_status="failed", reason_code="session.stale.no_heartbeat"
        )
        row = await db.fetch_one(
            "SELECT id FROM status_transitions WHERE entity_type = ? AND entity_id = ? AND status = ?",
            ("session", session_id, "failed"),
        )
        assert row is not None
        reconciler = TerminalReconciler(consumer, terminal.prepare_global_settings_delivery)
        summary = await reconciler.run_pass(db)
        assert summary["attempted"] == summary["acknowledged"] == 1
        assert summary["not_applicable"] == (0 if global_enabled else 1)
        assert await is_acknowledged(db, row["id"], consumer)

    assert opened == [global_file.resolve()]
    assert seen == ([("global", row["id"])] if global_enabled else [])
