# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""job.wait takes its wait window as ``max_wait``; a ``timeout`` argument is refused by name.

A client that guesses ``timeout`` learns the accepted name from the refusal itself, and the
short wait it then sends returns at once for a run that has already ended.
"""

from __future__ import annotations

import asyncio

import pytest

from lionhub.serve.mcp import config, dispatch, jobs


class _FakeProc:
    pid = 4242

    def wait(self, timeout: float | None = None) -> int:
        return 0


@pytest.fixture
def sandbox(monkeypatch, tmp_path):
    """Job state under tmp; the run's own spawn is recorded, not started."""
    monkeypatch.setattr(config, "JOBS_DIR", tmp_path / "jobs")
    monkeypatch.setattr("lionhub.orchestration.runs.RUNS_ROOT", tmp_path / "runs")
    monkeypatch.setattr(config, "li_command", lambda: ["echo"])
    monkeypatch.setattr(jobs, "_read_lifecycle", lambda run_id: None)
    monkeypatch.delenv(config.CHILD_ACTOR_SUFFIX_ENV_VAR, raising=False)
    monkeypatch.chdir(tmp_path)
    real_popen = jobs.subprocess.Popen

    def fake_popen(argv, **kw):
        if argv[0] != "echo":
            return real_popen(argv, **kw)
        return _FakeProc()

    monkeypatch.setattr(jobs.subprocess, "Popen", fake_popen)


def _wait(args: dict) -> dict:
    return asyncio.run(dispatch.request(ops=[{"op": "job.wait", "args": args}]))["ops"][0]


def test_a_timeout_argument_is_refused_naming_max_wait():
    result = _wait({"run_ids": ["abcdef12"], "timeout": 5})

    assert result["ok"] is False
    assert result["error"]["kind"] == "invalid_input"
    message = result["error"]["message"]
    assert "'timeout' is not accepted" in message
    assert "'max_wait'" in message


def test_a_short_max_wait_on_an_ended_job_returns_it_terminal(sandbox):
    run_id = jobs.submit("agent", [], prompt="work", no_mcp_config=True)["run_id"]
    jobs.mark_terminal(run_id, "completed")

    result = _wait({"run_ids": [run_id], "max_wait": 1})

    assert result["ok"] is True, result
    observed = result["result"]
    assert observed["all_terminal"] is True
    assert observed["timed_out"] is False
    assert observed["max_wait"] == 1
    assert [run["run_id"] for run in observed["runs"]] == [run_id]
