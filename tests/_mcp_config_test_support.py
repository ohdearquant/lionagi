# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Shared temporary MCP configuration data and writer for tests."""

from __future__ import annotations

import json

import pytest

SERVERS = {"example": {"command": "example-mcp", "args": ["mcp"]}}


def _write_config(directory, servers=SERVERS):
    path = directory / ".mcp.json"
    path.write_text(json.dumps({"mcpServers": servers}))
    return path


@pytest.fixture
def submit_dir(monkeypatch, tmp_path):
    """Run from a fresh submit directory beneath this test's temporary root."""
    d = tmp_path / "submit"
    d.mkdir()
    monkeypatch.chdir(d)
    return d


@pytest.fixture
def sandbox(monkeypatch, tmp_path):
    from lionhub.serve.mcp import config, jobs

    monkeypatch.setattr(config, "JOBS_DIR", tmp_path / "jobs")
    monkeypatch.setattr("lionhub.orchestration.runs.RUNS_ROOT", tmp_path / "runs")
    monkeypatch.setattr(config, "li_command", lambda: ["echo"])
    monkeypatch.setattr(jobs, "_read_lifecycle", lambda run_id: None)
    return tmp_path
