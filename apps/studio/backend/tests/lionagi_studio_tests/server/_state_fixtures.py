# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""State-store fixtures for Studio server tests."""

from pathlib import Path
from typing import Any

import pytest

import lionhub.state.db as state_db_mod


@pytest.fixture
def db_path(tmp_path: Path, monkeypatch: Any) -> Path:
    path = tmp_path / "state.db"
    monkeypatch.setattr(state_db_mod, "DEFAULT_DB_PATH", path)
    return path


@pytest.fixture
def patched_runs_svc(tmp_path: Path, monkeypatch: Any):

    db_path = tmp_path / "state.db"
    monkeypatch.setattr(state_db_mod, "DEFAULT_DB_PATH", db_path)

    import lionhub.serve.daemon.services.runs as runs_svc

    return runs_svc, db_path
