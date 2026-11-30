# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Temporary default paths for tests that open the configured state store."""

from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def temp_db_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "state.db"
    monkeypatch.setattr("lionhub.state.db.DEFAULT_DB_PATH", path)
    return path


@pytest.fixture
def temp_db_path_without_url(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Also clear the configured URL, which would otherwise take precedence over the path."""
    path = tmp_path / "state.db"
    monkeypatch.setattr("lionhub.state.db.DEFAULT_DB_PATH", path)
    monkeypatch.setattr("lionhub.state.db.settings", SimpleNamespace(LIONAGI_STATE_DB_URL=None))
    return path
