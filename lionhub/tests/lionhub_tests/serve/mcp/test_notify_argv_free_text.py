# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""A delivery command's argv carries no text the server did not choose.

The run's label (a caller's text) and its reason detail (the run's own) reach the
notifier as fields of the JSON on stdin. A template naming either in its argv is
refused where it is loaded, from every source, and a notify_seat that cannot
stand as one plain argument is refused at submit, before anything is recorded.
"""

from __future__ import annotations

import json

import pytest

from lionhub.serve.mcp import _notify_hook, config, jobs
from lionhub.state.lifecycle.notify_settings import (
    NotifyConfigResolution,
    ResolvedNotifyHandler,
)


@pytest.fixture
def job(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "JOBS_DIR", tmp_path / "jobs")
    monkeypatch.setattr("lionhub.orchestration.runs.RUNS_ROOT", tmp_path / "runs")
    for name in (
        "LIONAGI_MCP_NOTIFY_COMMAND",
        "LIONAGI_MCP_NOTIFY_TARGET",
        "LIONAGI_MCP_NOTIFY_SENDER",
        "LIONAGI_MCP_NOTIFY_CWD",
        "LIONAGI_NOTIFY_PAYLOAD",
    ):
        monkeypatch.delenv(name, raising=False)
    rid = jobs.new_run_id()
    jobs._write_job(
        {
            "run_id": rid,
            "pid": 4242,
            "kind": "flow",
            "label": "--title=caller text",
            "cwd": None,
            "status": "running",
            "log": None,
        }
    )
    return rid


class _Delivery:
    """Popen-shaped stand-in for a delivery that exits 0."""

    def __init__(self) -> None:
        self.returncode = 0
        self.pid = -1
        self.input: str | None = None

    def communicate(self, input: str | None = None, timeout: float | None = None):
        if input is not None:
            self.input = input
        return "", ""


def _refused(named: str) -> dict:
    return {
        "attempted": False,
        "ok": False,
        "exit_code": None,
        "error": f"delivery_command_takes_free_text_in_argv:{named}",
        "command": None,
    }


_FREE_TEXT_TEMPLATES = [
    (["notify", "{label}"], "{label}"),
    (["notify", "{reason_detail}"], "{reason_detail}"),
    (["notify", "--title={label}"], "{label}"),
    (["notify", "{reason_detail}", "{status}", "{label}"], "{label},{reason_detail}"),
]
_FREE_TEXT_IDS = ["label", "reason-detail", "inside-a-token", "both"]


@pytest.mark.parametrize(("template", "named"), _FREE_TEXT_TEMPLATES, ids=_FREE_TEXT_IDS)
def test_a_per_submit_command_naming_free_text_runs_nothing(job, monkeypatch, template, named):
    spawned: list = []
    monkeypatch.setattr(_notify_hook.subprocess, "Popen", lambda *a, **k: spawned.append(a))

    outcome = _notify_hook.deliver_terminal_notice(
        job,
        jobs._read_job(job),
        "completed",
        command=json.dumps(template),
        reason_detail="persistence_degraded",
    )

    assert spawned == []
    assert outcome == _refused(named)


def test_the_server_wide_command_naming_free_text_runs_nothing(job, monkeypatch):
    spawned: list = []
    monkeypatch.setattr(_notify_hook.subprocess, "Popen", lambda *a, **k: spawned.append(a))
    monkeypatch.setenv("LIONAGI_MCP_NOTIFY_COMMAND", json.dumps(["notify", "{label}"]))

    outcome = _notify_hook.deliver_terminal_notice(job, jobs._read_job(job), "completed")

    assert spawned == []
    assert outcome == _refused("{label}")


def test_a_settings_command_naming_free_text_runs_nothing(job, monkeypatch):
    spawned: list = []
    monkeypatch.setattr(_notify_hook.subprocess, "Popen", lambda *a, **k: spawned.append(a))
    monkeypatch.setattr(
        "lionhub.state.lifecycle.notify_settings.resolve_notify_config",
        lambda **_kw: NotifyConfigResolution(
            handler=ResolvedNotifyHandler(argv=("notify", "{run_id}", "{reason_detail}"))
        ),
    )

    outcome = _notify_hook.deliver_terminal_notice(
        job, jobs._read_job(job), "exited", reason_detail="persistence_degraded"
    )

    assert spawned == []
    assert outcome == _refused("{reason_detail}")


def test_the_refusal_reaches_the_record_and_the_run_s_log(job, monkeypatch):
    monkeypatch.setattr(_notify_hook.subprocess, "Popen", lambda *a, **k: _Delivery())
    config.job_dir(job).mkdir(parents=True, exist_ok=True)
    command = json.dumps(["notify", "{label}"])

    rc = _notify_hook.main(["--run-id", job, "--status", "completed", "--command", command])

    assert rc == 0
    assert jobs._read_job(job)["notify_delivery"] == _refused("{label}")
    log = (config.job_dir(job) / "console.log").read_text(encoding="utf-8")
    assert "delivery_command_takes_free_text_in_argv:{label}" in log


def test_free_text_still_reaches_the_notifier_on_stdin(job, monkeypatch):
    """The control: the same run with only server-chosen placeholders is delivered."""
    seen: dict = {}

    def fake_popen(argv, **kw):
        seen["argv"] = argv
        seen["proc"] = _Delivery()
        return seen["proc"]

    monkeypatch.setattr(_notify_hook.subprocess, "Popen", fake_popen)
    template = ["notify", "{run_id}", "{status}", "{target}", "{sender}", "{reason_code}"]

    outcome = _notify_hook.deliver_terminal_notice(
        job,
        jobs._read_job(job),
        "exited",
        target="recipient-b",
        sender="sender-a",
        command=json.dumps(template),
        reason_code="process_gone_without_outcome",
        reason_detail="persistence_degraded",
    )

    assert outcome["ok"] is True
    assert seen["argv"] == [
        "notify",
        job,
        "exited",
        "recipient-b",
        "sender-a",
        "process_gone_without_outcome",
    ]
    payload = json.loads(seen["proc"].input)
    assert payload["label"] == "--title=caller text"
    assert payload["reason_detail"] == "persistence_degraded"


def test_the_free_text_placeholders_are_not_substituted():
    assert _notify_hook._substitute(
        ["{label}", "{reason_detail}", "{status}"],
        {"label": "x", "reason_detail": "y", "status": "completed"},
    ) == ["{label}", "{reason_detail}", "completed"]


def test_a_submit_naming_free_text_is_warned_that_nothing_will_be_sent(monkeypatch, tmp_path):
    monkeypatch.delenv("LIONAGI_MCP_NOTIFY_COMMAND", raising=False)

    warning = jobs._notify_warning(
        "recipient-b", json.dumps(["notify", "{reason_detail}"]), None, str(tmp_path)
    )

    assert warning is not None
    assert "delivery_command_takes_free_text_in_argv:{reason_detail}" in warning


class _Reached(Exception):
    """Raised by the step after the notify_seat check, so no run is ever started."""


def _stop_after_the_check():
    raise _Reached


_UNSAFE_TARGETS = [
    " ",
    "two words",
    "tab\there",
    "line\n",
    "nbsp\u00a0x",
    "line-separator\u2028x",
    "zero-width\u200bx",
    "nul\x00x",
    "esc\x1bx",
    "it's",
    'say"x"',
    "back`tick",
    "back\\slash",
    "-flag",
    "--to=x",
]


@pytest.mark.parametrize("value", _UNSAFE_TARGETS)
def test_a_notify_seat_that_is_not_one_plain_argument_is_refused_at_submit(
    value, monkeypatch, tmp_path
):
    monkeypatch.setattr(config, "JOBS_DIR", tmp_path / "jobs")
    monkeypatch.setattr(jobs, "refuse_nested_agent", _stop_after_the_check)

    with pytest.raises(jobs.SubmitInputError, match="notify_seat"):
        jobs.submit("agent", ["m"], prompt="x", notify_target=value)

    assert not (tmp_path / "jobs").exists()  # refused before a run directory was reserved


@pytest.mark.parametrize("value", [None, "", "recipient-b", "team:alpha", "team/a.b_c", "名前"])
def test_a_plain_notify_seat_passes_the_check(value, monkeypatch, tmp_path):
    """The control: an ordinary value goes on to the next step of the submit."""
    monkeypatch.setattr(config, "JOBS_DIR", tmp_path / "jobs")
    monkeypatch.setattr(jobs, "refuse_nested_agent", _stop_after_the_check)

    with pytest.raises(_Reached):
        jobs.submit("agent", ["m"], prompt="x", notify_target=value)


def test_an_empty_notify_seat_means_no_target(monkeypatch, tmp_path):
    """An empty notify_seat names no target and asks for no notice, as an absent one."""
    monkeypatch.delenv("LIONAGI_MCP_NOTIFY_COMMAND", raising=False)

    template = jobs._notify_template("run-1", "", None, None)
    assert "--target" not in template
    assert template == jobs._notify_template("run-1", None, None, None)
    assert jobs._notify_warning("", None, None, str(tmp_path)) is None


def test_a_notify_seat_that_is_not_a_string_is_refused():
    with pytest.raises(jobs.SubmitInputError, match="notify_seat must be a string"):
        jobs._refuse_unsafe_notify_target(3)
