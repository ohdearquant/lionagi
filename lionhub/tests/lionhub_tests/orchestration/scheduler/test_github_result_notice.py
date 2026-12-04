# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""The notice a GitHub schedule with ``notify`` sends once a head's result file is written."""

from __future__ import annotations

import json
import shlex
import sys
import textwrap

import pytest

from lionhub.orchestration.scheduler import result_notice as result_notice_module
from lionhub.orchestration.scheduler.result_file import ResultTarget
from lionhub.orchestration.scheduler.result_notice import NoticeOutcome, send_result_notice
from lionhub.state.lifecycle.notify_settings import NotifyConfigResolution

_A = "a" * 40

_RECORDER = textwrap.dedent(
    """
    import json
    import sys

    out, code = sys.argv[1], int(sys.argv[2])
    with open(out, "w", encoding="utf-8") as handle:
        json.dump({"argv": sys.argv[3:], "stdin": json.load(sys.stdin)}, handle)
    sys.exit(code)
    """
)


@pytest.fixture
def result(tmp_path):
    return ResultTarget.build(str(tmp_path / "results"), "owner/repo", 7, _A)


@pytest.fixture
def recorder(tmp_path):
    script = tmp_path / "recorder.py"
    script.write_text(_RECORDER, encoding="utf-8")

    def command(code=0):
        out = tmp_path / "delivered.json"
        argv = [
            sys.executable,
            str(script),
            str(out),
            str(code),
            "{target}",
            "{run_id}",
            "{status}",
        ]
        return shlex.join(argv), out

    return command


@pytest.mark.asyncio
async def test_the_notice_carries_the_head_and_the_result_path(result, recorder):
    command, out = recorder()

    outcome = await send_result_notice(
        "team-inbox",
        result,
        run_id="run1",
        status="completed",
        ended_at=1.0,
        notify_command=command,
    )

    assert outcome == NoticeOutcome(delivered=True, reason=None, exit_code=0)
    delivered = json.loads(out.read_text(encoding="utf-8"))
    assert delivered["argv"] == ["team-inbox", "run1", "completed"]
    assert delivered["stdin"] == {
        "repo": "owner/repo",
        "pr": 7,
        "head": _A,
        "run_id": "run1",
        "status": "completed",
        "result_path": str(result.path),
        "target": "team-inbox",
    }


@pytest.mark.asyncio
async def test_a_target_holding_placeholder_text_is_passed_as_it_is(result, recorder):
    command, out = recorder()

    await send_result_notice(
        "{status}", result, run_id="run1", status="failed", ended_at=1.0, notify_command=command
    )

    assert json.loads(out.read_text(encoding="utf-8"))["argv"] == ["{status}", "run1", "failed"]


@pytest.mark.asyncio
async def test_a_command_that_exits_non_zero_is_not_delivered(result, recorder):
    command, _ = recorder(code=3)

    outcome = await send_result_notice(
        "t", result, run_id="run1", status="completed", ended_at=1.0, notify_command=command
    )

    assert outcome == NoticeOutcome(
        delivered=False, reason="delivery_command_exited_3", exit_code=3
    )


@pytest.mark.asyncio
async def test_a_command_that_cannot_start_is_not_delivered(result, tmp_path):
    outcome = await send_result_notice(
        "t",
        result,
        run_id="run1",
        status="completed",
        ended_at=1.0,
        notify_command=str(tmp_path / "missing-notifier"),
    )

    assert outcome == NoticeOutcome(delivered=False, reason="exec_adapter_launch_failed")


@pytest.mark.asyncio
async def test_a_command_that_needs_a_shell_is_refused(result):
    outcome = await send_result_notice(
        "t",
        result,
        run_id="run1",
        status="completed",
        ended_at=1.0,
        notify_command="notifier | tee log",
    )

    assert outcome == NoticeOutcome(
        delivered=False, reason="on_terminal_command_requires_shell_features"
    )


@pytest.mark.asyncio
async def test_no_configured_command_is_a_reason_and_not_silence(result, monkeypatch):
    monkeypatch.setattr(
        result_notice_module, "resolve_notify_config", lambda **kwargs: NotifyConfigResolution()
    )

    outcome = await send_result_notice(
        "t", result, run_id="run1", status="completed", ended_at=1.0, project_dir="/srv"
    )

    assert outcome == NoticeOutcome(delivered=False, reason="no_delivery_command")


@pytest.mark.asyncio
async def test_settings_that_cannot_be_read_are_a_reason(result, monkeypatch):
    def unreadable(**kwargs):
        raise PermissionError("settings")

    monkeypatch.setattr(result_notice_module, "resolve_notify_config", unreadable)

    outcome = await send_result_notice(
        "t", result, run_id="run1", status="completed", ended_at=1.0, project_dir="/srv"
    )

    assert outcome == NoticeOutcome(
        delivered=False, reason="notify_settings_unreadable:PermissionError"
    )
