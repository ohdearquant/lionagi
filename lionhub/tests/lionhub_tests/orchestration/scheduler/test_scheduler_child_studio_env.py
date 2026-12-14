# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""A scheduled command and a queued resume start without the daemon's Studio tokens.

With the daemon's bearer, or a remote Studio's token, a child could call a daemon's write
routes and launch further runs. The probe prints what it can see; a variable that is no
credential passes through beside them, so an empty probe cannot read as a pass.
"""

from __future__ import annotations

import contextlib
import os
import stat

import pytest

from lionhub.orchestration.scheduler.subprocess import spawn_and_wait

ALLOWLIST_ENV = "LIONAGI_SCHEDULER_COMMAND_ALLOWLIST"
PROBE = "studioprobe"
NAMES = (
    "LIONAGI_STUDIO_AUTH_TOKEN",
    "lionagi_studio_auth_token",
    "LIONAGI_REMOTE_WORK",
    "lionagi_remote_home",
    "PROBE_KEEP",
)
WITHHELD = ["<absent>"] * 4 + ["kept"]


@pytest.fixture
def probe(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / PROBE
    shown = " ".join(f'"${{{name}-<absent>}}"' for name in NAMES)
    script.write_text(f'#!/bin/sh\nprintf "%s\\n" {shown} > "$1"\n')
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv(ALLOWLIST_ENV, PROBE)
    for name in NAMES[:-1]:
        monkeypatch.setenv(name, "secret-value")
    monkeypatch.setenv("PROBE_KEEP", "kept")
    return script


@pytest.mark.asyncio
async def test_a_command_child_is_not_handed_a_studio_token(probe, tmp_path):
    out = tmp_path / "command.txt"
    exit_code, tail = await spawn_and_wait(
        [PROBE, str(out)], "inv-studio-env", action_kind="command", deadline_seconds=30
    )
    assert exit_code == 0, tail
    assert out.read_text().splitlines() == WITHHELD
    # The daemon keeps its own.
    assert os.environ["LIONAGI_STUDIO_AUTH_TOKEN"] == "secret-value"


@pytest.mark.asyncio
async def test_a_command_child_is_not_handed_a_studio_token_its_caller_passed(probe, tmp_path):
    out = tmp_path / "command-env.txt"
    exit_code, tail = await spawn_and_wait(
        [PROBE, str(out)],
        "inv-studio-env",
        action_kind="command",
        deadline_seconds=30,
        env=dict(os.environ),
    )
    assert exit_code == 0, tail
    assert out.read_text().splitlines() == WITHHELD


@pytest.mark.asyncio
async def test_a_queued_resume_child_is_not_handed_a_studio_token(probe, tmp_path, monkeypatch):
    from lionhub.serve.daemon.services import run_resume, run_resume_worker

    out = tmp_path / "resume.txt"

    async def _ready(*args, **kwargs):
        return None

    monkeypatch.setattr(run_resume_worker, "_wait_for_terminal", _ready)
    monkeypatch.setattr(
        run_resume_worker, "_branch_resume_lock", lambda branch_id: contextlib.nullcontext()
    )
    monkeypatch.setattr(run_resume, "_ensure_branch_snapshot_available", _ready)
    monkeypatch.setattr(run_resume, "_validate_resume_inputs", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        run_resume, "_build_resume_argv", lambda prefix, **kwargs: [str(probe), str(out)]
    )
    config = {
        "run_id": "run-1",
        "branch_id": "branch-1",
        "instruction": "go on",
        "model": None,
        "executable_prefix": ["li"],
    }
    assert await run_resume_worker.run_worker(config) == 0
    assert out.read_text().splitlines() == WITHHELD
    assert os.environ["LIONAGI_REMOTE_WORK"] == "secret-value"
