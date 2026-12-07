# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""A run whose final message reports its task incomplete does not end as a success.

A profile opts in with ``completion_status: true`` (ADR-0064).
"""

from __future__ import annotations

import json

import pytest

from lionhub.orchestration.job import EXIT_CODE_BY_STATUS
from lionhub.orchestration.runs import resolve_run_reason
from lionhub.orchestration.spawn import _parse_profile

from .test_agent_completion_marker import _manifest, _wire

_ENDED_INCOMPLETE = "run.failed.ended_incomplete"
_UNFINISHED = (
    "I read the configuration, but the read of src/app.py was denied, so the change is "
    "not made yet.\n\nCompletion: incomplete"
)


def _profile(opt_in: str | None):
    head = "model: claude_code/sonnet\n"
    if opt_in is not None:
        head += f"completion_status: {opt_in}\n"
    return _parse_profile("role", f"---\n{head}---\nDo the task.\n")


def _snapshot(calls) -> str:
    (snapshot,) = calls["runs"][0].branches_dir.glob("*.json")
    return snapshot.read_text()


# The run


@pytest.mark.asyncio
async def test_an_opted_in_run_that_reports_its_task_incomplete_fails_and_exits_1(
    monkeypatch, tmp_path
):
    from lionhub.serve.cli.agent import _run_agent

    calls, _i, _t, teardowns, errors, work = _wire(
        monkeypatch, tmp_path, lambda i: _UNFINISHED, _profile("true")
    )

    result, _p, _b, status, _s = await _run_agent(
        None, "change src/app.py", agent_name="role", cwd=str(work)
    )

    assert calls["n"] == 1
    assert result == _UNFINISHED
    assert status == "failed"
    assert EXIT_CODE_BY_STATUS[status] == 1
    sent = teardowns[-1]
    assert sent["status"] == "failed"
    code, summary, _ = resolve_run_reason(status=sent["status"], exception=sent["exception"])
    assert code == _ENDED_INCOMPLETE
    assert "Completion: incomplete" in summary
    manifest = _manifest(calls)
    assert manifest["status"] == "failed"
    assert "Completion: incomplete" in manifest["error"]
    assert any(_ENDED_INCOMPLETE in line for line in errors), errors


@pytest.mark.asyncio
async def test_an_opted_in_run_whose_final_message_has_no_status_line_succeeds(
    monkeypatch, tmp_path
):
    from lionhub.serve.cli.agent import _run_agent

    calls, _i, _t, teardowns, _e, work = _wire(
        monkeypatch, tmp_path, lambda i: "The change is made.", _profile("true")
    )

    *_, status, _s = await _run_agent(None, "change src/app.py", agent_name="role", cwd=str(work))

    assert status == "completed"
    assert EXIT_CODE_BY_STATUS[status] == 0
    assert teardowns[-1]["status"] == "completed"
    assert teardowns[-1]["exception"] is None


@pytest.mark.asyncio
async def test_an_opted_in_run_that_reports_its_task_done_succeeds(monkeypatch, tmp_path):
    from lionhub.serve.cli.agent import _run_agent

    calls, _i, _t, _td, _e, work = _wire(
        monkeypatch, tmp_path, lambda i: "The change is made.\nCompletion: done", _profile("true")
    )

    *_, status, _s = await _run_agent(None, "change src/app.py", agent_name="role", cwd=str(work))

    assert status == "completed"


@pytest.mark.asyncio
@pytest.mark.parametrize("opt_in", [None, "false"])
async def test_a_profile_that_does_not_opt_in_is_neither_asked_nor_checked(
    monkeypatch, tmp_path, opt_in
):
    from lionhub.serve.cli.agent import _run_agent

    calls, _i, _t, teardowns, _e, work = _wire(
        monkeypatch, tmp_path, lambda i: _UNFINISHED, _profile(opt_in)
    )

    *_, status, _s = await _run_agent(None, "change src/app.py", agent_name="role", cwd=str(work))

    assert status == "completed"
    assert teardowns[-1]["exception"] is None
    assert "Completion: done" not in _snapshot(calls)


@pytest.mark.asyncio
async def test_an_opted_in_run_asks_for_the_status_line_in_its_system_prompt(monkeypatch, tmp_path):
    from lionhub.serve.cli.agent import _run_agent

    calls, _i, _t, _td, _e, work = _wire(
        monkeypatch, tmp_path, lambda i: "The change is made.", _profile("true")
    )

    await _run_agent(None, "change src/app.py", agent_name="role", cwd=str(work))

    saved = json.loads(_snapshot(calls))
    text = json.dumps(saved)
    assert "Completion: done" in text and "Completion: incomplete" in text
    assert "Do the task." in text


@pytest.mark.asyncio
async def test_a_marker_present_end_is_not_overridden_by_the_status_line(monkeypatch, tmp_path):
    from lionhub.serve.cli.agent import _run_agent

    profile = _parse_profile(
        "role",
        "---\nmodel: claude_code/sonnet\ncompletion_status: true\ncompletion_marker:\n"
        "  file: report.md\n  text: 'STATUS: PENDING'\n  max_continuations: 0\n---\nWork.\n",
    )
    calls, _i, _t, teardowns, _e, work = _wire(
        monkeypatch, tmp_path, lambda i: _UNFINISHED, profile
    )
    (work / "report.md").write_text("STATUS: PENDING\n")

    *_, status, _s = await _run_agent(None, "write", agent_name="role", cwd=str(work))

    assert status == "completed_empty"
    code, _, _ = resolve_run_reason(
        status=teardowns[-1]["status"], exception=teardowns[-1]["exception"]
    )
    assert code == "run.completed_empty.marker_present"


# The profile and the line


def test_the_profile_key_is_off_unless_set_true_and_stays_out_of_extra():
    from lionhub.orchestration.spawn import profile_config

    assert _profile(None).completion_status is False
    assert _profile("false").completion_status is False
    on = _profile("true")
    assert on.completion_status is True
    assert "completion_status" not in on.extra
    assert profile_config(on)["completion_status"] is True
    assert "completion_status" not in profile_config(_profile(None))


def test_a_value_other_than_true_or_false_warns_and_leaves_the_key_off(monkeypatch):
    import lionhub.orchestration.console as console

    warned: list[str] = []
    monkeypatch.setattr(console, "warn", lambda message, *a, **kw: warned.append(message))

    assert _profile("'sometimes'").completion_status is False
    assert len(warned) == 1 and "completion_status" in warned[0]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Work is done.\nCompletion: done", "done"),
        ("Stopped early.\n\nCompletion: incomplete\n\n", "incomplete"),
        ("**Completion: incomplete**", "incomplete"),
        ("`completion: INCOMPLETE`", "incomplete"),
        ("Completion: incomplete.", "incomplete"),
        ("completion:done", "done"),
        ("Completion: incomplete\nThen I finished it after all.", None),
        ("The last run said Completion: incomplete, so I resumed.", None),
        ("Completion: partial", None),
        ("", None),
        (None, None),
    ],
)
def test_only_the_last_line_reports_the_status(text, expected):
    from lionhub.orchestration.completion_status import read_completion_status

    assert read_completion_status(text) == expected


def test_the_reason_names_the_early_end_only_for_that_exception():
    from lionhub.orchestration.completion_status import RunEndedIncompleteError

    code, _, _ = resolve_run_reason(status="failed", exception=RunEndedIncompleteError())
    assert code == _ENDED_INCOMPLETE
    code, _, _ = resolve_run_reason(status="failed", exception=RuntimeError("boom"))
    assert code == "run.failed.exception"
