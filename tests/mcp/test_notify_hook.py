# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Unit tests for the terminal notify hook.

The hook is best-effort: it always records the terminal status on the job, then
delivers a notice only through a *configured* command (never a hardcoded one),
substituting run fields into its argv. The delivery outcome is recorded on the
job so a dead notice is visible, not silently lost. subprocess.Popen is mocked so
no real command is spawned.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from lionhub.serve.mcp import _notify_hook, config, jobs
from lionhub.state.lifecycle.callbacks import HANDLER_BUDGET_SECONDS
from lionhub.state.lifecycle.notify_settings import (
    NotifyConfigResolution,
    ResolvedNotifyHandler,
)


@pytest.fixture
def job(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "JOBS_DIR", tmp_path / "jobs")
    monkeypatch.setattr("lionhub.orchestration.runs.RUNS_ROOT", tmp_path / "runs")
    monkeypatch.delenv("LIONAGI_MCP_NOTIFY_COMMAND", raising=False)
    monkeypatch.delenv("LIONAGI_MCP_NOTIFY_TARGET", raising=False)
    rid = jobs.new_run_id()
    jobs._write_job(
        {
            "run_id": rid,
            "pid": 4242,
            "kind": "agent",
            "label": "t1",
            "cwd": None,
            "status": "running",
            "log": None,
        }
    )
    return rid


class _FakeCompleted:
    """Stand-in for the delivery process.

    Popen-shaped rather than CompletedProcess-shaped: the hook starts the
    delivery in its own process group so a timeout can take the whole tree,
    which means it holds a handle and drives it through ``communicate``.
    """

    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.returncode = returncode
        # The hook reads both streams to classify a failure, so a stand-in for a
        # finished process has to carry them.
        self.stdout = stdout
        self.stderr = stderr
        self.pid = -1
        self.input: str | None = None
        self.killed = False

    def communicate(self, input: str | None = None, timeout: float | None = None):
        if input is not None:
            self.input = input
        return self.stdout, self.stderr

    def kill(self) -> None:
        self.killed = True


def test_delivery_timeout_passes_spawn_bound_witnesses(monkeypatch):
    """Synchronous notifier cleanup retains authority from its own spawn."""

    class _TimedOut(_FakeCompleted):
        def __init__(self) -> None:
            super().__init__()
            self.pid = 6161

        def communicate(self, input=None, timeout=None):
            raise subprocess.TimeoutExpired("notify", timeout)

    import subprocess

    proc = _TimedOut()
    witnesses = ((6161, 18.0),)
    seen: dict[str, object] = {}

    def _popen(*args, **kwargs):
        seen["env"] = kwargs["env"]
        return proc

    monkeypatch.setattr(_notify_hook.subprocess, "Popen", _popen)
    monkeypatch.setattr(
        _notify_hook,
        "prepare_process_group_env",
        lambda env=None: ({"MARKED": "notify-hook"}, "notify-hook-token"),
    )
    monkeypatch.setattr(
        _notify_hook,
        "observe_process_group_leader",
        lambda pid, *, expected_marker: (
            18.0 if (pid, expected_marker) == (6161, "notify-hook-token") else None
        ),
    )

    def _capture(child, *, expected_leader_created=None, expected_marker=None):
        seen["capture"] = (child, expected_leader_created, expected_marker)
        return witnesses

    def _terminate(child, **kwargs):
        seen["terminate"] = (child, kwargs)

    monkeypatch.setattr(_notify_hook, "capture_group_witnesses", _capture)
    monkeypatch.setattr(_notify_hook, "terminate_process_group", _terminate)
    monkeypatch.setattr(_notify_hook, "_group_has_members", lambda pid: False)

    outcome = _notify_hook._deliver(["notify"], {}, timeout=0.01)

    assert outcome["error"] == "TimeoutExpired"
    assert outcome["process_cleanup"] == "confirmed_empty"
    assert seen["env"] == {"MARKED": "notify-hook"}
    assert seen["capture"] == (proc, 18.0, "notify-hook-token")
    assert seen["terminate"] == (
        proc,
        {"grace": None, "group_witnesses": witnesses},
    )


@pytest.mark.parametrize(
    ("case", "expected", "probes"),
    [
        ("unbound", "unconfirmed", 0),
        ("live", "unconfirmed", 1),
        ("unreadable", "unconfirmed", 1),
        ("unavailable", "unconfirmed", 1),
        ("empty", "confirmed_empty", 1),
        ("spent", "unconfirmed", 0),
        ("expired-during-probe", "unconfirmed", 1),
    ],
)
def test_cleanup_evidence_is_bound_and_within_reap_window(monkeypatch, case, expected, probes):
    from types import SimpleNamespace

    now = 0.0
    events = []

    class Delivery(_FakeCompleted):
        def communicate(self, input=None, timeout=None):
            nonlocal now
            if input is not None:
                raise subprocess.TimeoutExpired("notify", timeout)
            events.append("reap")
            if case == "spent":
                now += timeout
            return "", ""

    child = Delivery()
    child.pid = 6161

    def observe(pid, **kwargs):
        return None if case == "unbound" else 18.0

    def capture(proc, **kwargs):
        assert case != "unbound"
        return ((child.pid, 18.0),)

    def terminate(proc, *, grace, group_witnesses):
        assert proc is child and grace is None
        assert group_witnesses == (() if case == "unbound" else ((child.pid, 18.0),))
        events.append("terminate")

    def has_members(pid):
        nonlocal now
        assert pid == child.pid
        events.append("probe")
        if case == "unreadable":
            raise PermissionError
        if case == "unavailable":
            raise AttributeError
        if case == "expired-during-probe":
            now += _notify_hook._REAP_TIMEOUT_S
        return case == "live"

    monkeypatch.setattr(_notify_hook, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(_notify_hook.subprocess, "Popen", lambda *args, **kwargs: child)
    monkeypatch.setattr(_notify_hook, "observe_process_group_leader", observe)
    monkeypatch.setattr(_notify_hook, "capture_group_witnesses", capture)
    monkeypatch.setattr(_notify_hook, "terminate_process_group", terminate)
    monkeypatch.setattr(_notify_hook, "_group_has_members", has_members)
    outcome = _notify_hook._deliver(["notify"], {}, timeout=1)
    assert events == ["terminate", "reap"] + ["probe"] * probes
    assert outcome["process_cleanup"] == expected
    assert outcome["ok"] is False and outcome["delivery_verified"] is False
    assert outcome["unverified_reason"] == "delivery_timed_out"
    assert jobs._notify_delivery_state(outcome) == "unknown"


def test_launcher_timeout_has_no_delivery_cleanup_observation(monkeypatch):
    def before_exec(self, timeout):
        raise TimeoutError

    child = _FakeCompleted()
    monkeypatch.setattr(_notify_hook.subprocess, "Popen", lambda *args, **kwargs: child)
    monkeypatch.setattr(_notify_hook.GroupLaunch, "wait_exec_error", before_exec)
    monkeypatch.setattr(_notify_hook, "terminate_process_group", lambda *args, **kwargs: None)
    outcome = _notify_hook._deliver(["notify"], {})
    assert outcome["failure_class"] == "timeout" and outcome["error"] == "TimeoutError"
    assert "process_cleanup" not in outcome
    assert "delivery_verified" not in outcome


def _command(argv):
    """The command a spawn starts, without the group launcher in front of it."""
    return list(argv[argv.index("--") + 1 :]) if "--" in argv else argv


def _no_settings_notifier(monkeypatch):
    monkeypatch.setattr(
        "lionhub.state.lifecycle.notify_settings.resolve_notify_config",
        lambda **_kw: NotifyConfigResolution(),
    )


def test_marks_terminal_without_delivery(job, monkeypatch):
    """No command configured: the status is recorded and nothing is spawned."""
    calls: list = []
    monkeypatch.setattr(_notify_hook.subprocess, "Popen", lambda *a, **k: calls.append((a, k)))
    _no_settings_notifier(monkeypatch)  # lionagi's notify.on_terminal resolves to nothing

    rc = _notify_hook.main(["--run-id", job, "--status", "completed"])
    assert rc == 0
    rec = jobs._read_job(job)
    assert rec["status"] == "completed"
    assert calls == []  # nothing delivered
    assert rec["notify_delivery"] == {"attempted": False}
    assert jobs.status(job)["notify_delivery"] == {"attempted": False}


_NO_DELIVERY_COMMAND = {
    "attempted": False,
    "ok": False,
    "exit_code": None,
    "error": "no_delivery_command",
    "command": None,
}


@pytest.mark.parametrize(
    "asked",
    [["--target", "recipient-a"], ["--sender", "sender-b"]],
    ids=["target", "sender"],
)
def test_a_requested_notice_with_no_delivery_command_is_recorded_as_a_failure(
    job, monkeypatch, asked
):
    """A run that asked for a notice and has nowhere to send it must say so.

    Recording the same bare ``attempted: False`` as a run that never asked would
    make a notice nobody can receive look like a notice nobody wanted.
    """
    calls: list = []
    monkeypatch.setattr(_notify_hook.subprocess, "Popen", lambda *a, **k: calls.append((a, k)))
    _no_settings_notifier(monkeypatch)

    rc = _notify_hook.main(["--run-id", job, "--status", "completed", *asked])

    assert rc == 0
    assert calls == []  # nothing to spawn
    assert jobs._read_job(job)["notify_delivery"] == _NO_DELIVERY_COMMAND
    assert jobs.status(job)["notify_delivery"] == _NO_DELIVERY_COMMAND


def test_a_requested_notice_with_no_delivery_command_reaches_the_log_once(job, monkeypatch):
    config.job_dir(job).mkdir(parents=True, exist_ok=True)
    (config.job_dir(job) / "console.log").write_text("work happened\n", encoding="utf-8")
    monkeypatch.setattr(_notify_hook.subprocess, "Popen", lambda *a, **k: _FakeCompleted(0))
    _no_settings_notifier(monkeypatch)

    _notify_hook.main(["--run-id", job, "--status", "completed", "--target", "recipient-a"])

    log = _console_log(job)
    assert "work happened" in log  # appended, never rewritten
    undelivered = [line for line in log.splitlines() if "NOT delivered" in line]
    assert len(undelivered) == 1
    assert "no_delivery_command" in undelivered[0]


def test_an_inherited_target_alone_does_not_count_as_asking_for_a_notice(job, monkeypatch):
    """The environment is a fallback for the address, not a request for a notice."""
    config.job_dir(job).mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("LIONAGI_MCP_NOTIFY_TARGET", "recipient-from-env")
    monkeypatch.setenv("LIONAGI_MCP_NOTIFY_SENDER", "sender-from-env")
    monkeypatch.setattr(_notify_hook.subprocess, "Popen", lambda *a, **k: _FakeCompleted(0))
    _no_settings_notifier(monkeypatch)

    _notify_hook.main(["--run-id", job, "--status", "completed"])

    assert jobs._read_job(job)["notify_delivery"] == {"attempted": False}
    assert "NOT delivered" not in _console_log(job)


def test_flow_terminal_reason_reaches_mcp_status_and_delivery(job, monkeypatch):
    """The nested MCP hook must retain the flow callback's degraded reason.

    The flow notify adapter supplies its versioned payload in the child env.
    Losing that reason here flattens ``completed + spawn_refused`` back to a
    clean MCP job and sends the downstream notice without the degradation.
    """
    captured: dict = {}

    def fake_popen(argv, **kw):
        captured["argv"] = _command(argv)
        captured["proc"] = _FakeCompleted(0)
        return captured["proc"]

    monkeypatch.setattr(_notify_hook.subprocess, "Popen", fake_popen)
    monkeypatch.setenv(
        "LIONAGI_NOTIFY_PAYLOAD",
        json.dumps(
            {
                "status": "completed",
                "reason_code": "run.completed.spawn_refused",
            }
        ),
    )
    command = json.dumps(["notify", "{reason_code}"])

    rc = _notify_hook.main(["--run-id", job, "--status", "completed", "--command", command])

    assert rc == 0
    rec = jobs._read_job(job)
    assert rec["reason_code"] == "run.completed.spawn_refused"
    assert jobs.status(job)["reason_code"] == "run.completed.spawn_refused"
    assert captured["argv"] == ["notify", "run.completed.spawn_refused"]
    assert json.loads(captured["proc"].input)["reason_code"] == "run.completed.spawn_refused"


@pytest.mark.parametrize(
    ("label_fields", "expected_label"),
    [
        ({"kind": "agent", "label": "t1"}, "t1"),
        ({"kind": "agent", "label": None}, "agent"),
        ({}, "run"),
    ],
    ids=["explicit-label", "kind-fallback", "run-fallback"],
)
def test_command_override_substitutes_and_delivers(job, monkeypatch, label_fields, expected_label):
    captured: dict = {}
    monkeypatch.delenv("LIONAGI_MCP_NOTIFY_SENDER", raising=False)
    monkeypatch.delenv("LIONAGI_NOTIFY_PAYLOAD", raising=False)

    def fake_popen(argv, **kw):
        captured["argv"] = _command(argv)
        captured["proc"] = _FakeCompleted(0)
        return captured["proc"]

    monkeypatch.setattr(_notify_hook.subprocess, "Popen", fake_popen)
    record = jobs._read_job(job)
    del record["kind"], record["label"]
    record.update(label_fields)
    jobs._write_job(record)

    command = json.dumps(["notify", "{run_id}", "{status}", "{target}"])
    rc = _notify_hook.main(
        ["--run-id", job, "--status", "failed", "--target", "downstream", "--command", command]
    )
    assert rc == 0
    rec = jobs._read_job(job)
    assert rec["status"] == "failed"
    assert captured["argv"] == ["notify", job, "failed", "downstream"]
    # The notifier receives the common fields and the MCP target on stdin, the
    # label among them: stdin is the only way the label reaches it.
    # Agent jobs also carry a null resume ID before they have a saved branch.
    payload = json.loads(captured["proc"].input)
    assert payload == {
        "schema_version": 1,
        "run_id": job,
        "status": "failed",
        "reason_code": None,
        "label": expected_label,
        "target": "downstream",
        "sender": None,
        "cwd": None,
        "output_dir": None,
        "correlation_id": None,
        "correlation": {
            "invocation_id": None,
            "session_id": None,
            "schedule_run_id": None,
            "run_id": None,
        },
        **({"resume_id": None} if label_fields.get("kind") == "agent" else {}),
    }
    assert rec["notify_delivery"] == {
        "attempted": True,
        "ok": True,
        "exit_code": 0,
        "error": None,
        # a delivery that succeeded has no failure to classify
        "failure_class": None,
        # named from the configured template, so the record says which notifier
        # this was without keeping anything the command itself printed
        "command": "notify",
    }
    assert jobs.status(job)["notify_delivery"]["ok"] is True


def test_reason_detail_reaches_the_notifier_on_stdin_only(job, monkeypatch):
    captured: dict = {}

    def fake_popen(argv, **kw):
        captured["argv"] = _command(argv)
        captured["proc"] = _FakeCompleted(0)
        return captured["proc"]

    monkeypatch.setattr(_notify_hook.subprocess, "Popen", fake_popen)

    outcome = _notify_hook.deliver_terminal_notice(
        job,
        jobs._read_job(job),
        "exited",
        command=json.dumps(["notify", "{reason_code}"]),
        reason_code="process_gone_without_outcome",
        reason_detail="persistence_degraded",
    )

    assert outcome["ok"] is True
    assert captured["argv"] == ["notify", "process_gone_without_outcome"]
    assert json.loads(captured["proc"].input)["reason_detail"] == "persistence_degraded"


def test_a_hook_reporting_after_the_reaper_names_the_reaper_s_reason_detail(monkeypatch, tmp_path):
    """The late hook's notice describes the end the record holds, detail included."""
    rid = _job_with(
        monkeypatch,
        tmp_path,
        status="exited",
        outcome=jobs.OUTCOME_INDETERMINATE,
        reason_code=jobs.LOST_REASON,
        reason_detail=jobs.REASON_DETAIL_PERSISTENCE_DEGRADED,
        finished_at="2026-10-18T00:00:00+00:00",
        terminal_source=jobs.TERMINAL_SOURCE_ORPHAN_REAPER,
        notify_delivery={"attempted": False},
    )
    captured: dict = {}

    def fake_popen(argv, **kw):
        captured["argv"] = _command(argv)
        captured["proc"] = _FakeCompleted(0)
        return captured["proc"]

    monkeypatch.setattr(_notify_hook.subprocess, "Popen", fake_popen)

    command = json.dumps(["notify", "{reason_code}"])
    rc = _notify_hook.main(["--run-id", rid, "--status", "completed", "--command", command])

    assert rc == 0
    assert captured["argv"] == ["notify", jobs.LOST_REASON]
    assert json.loads(captured["proc"].input)["reason_detail"] == "persistence_degraded"


def test_delivery_failure_is_recorded_not_silent(job, monkeypatch):
    """A dead completion notice surfaces on the record, never a silent drop."""
    monkeypatch.setattr(_notify_hook.subprocess, "Popen", lambda *a, **k: _FakeCompleted(7))

    command = json.dumps(["notify", "{status}"])
    rc = _notify_hook.main(["--run-id", job, "--status", "completed", "--command", command])
    assert rc == 0
    assert jobs._read_job(job)["notify_delivery"] == {
        "attempted": True,
        "ok": False,
        "exit_code": 7,
        # The command said nothing this hook's closed vocabulary recognises, so
        # the classification is `unknown` rather than a quote of what it said.
        "error": None,
        "failure_class": "unknown",
        "command": "notify",
    }
    assert jobs.status(job)["notify_delivery"]["ok"] is False


def test_delivery_spawn_error_is_recorded(job, monkeypatch):
    def boom(*_a, **_k):
        raise OSError("no such command")

    monkeypatch.setattr(_notify_hook.subprocess, "Popen", boom)

    command = json.dumps(["nonexistent-notifier", "{status}"])
    rc = _notify_hook.main(["--run-id", job, "--status", "completed", "--command", command])
    assert rc == 0
    outcome = jobs._read_job(job)["notify_delivery"]
    assert outcome["attempted"] is True and outcome["ok"] is False
    assert outcome["error"] == "OSError"


@pytest.mark.parametrize(
    ("override", "reason"),
    [
        ("not json [", "delivery_command_is_not_valid_json"),
        (json.dumps({"cmd": "notify"}), "delivery_command_is_not_a_list_of_strings"),
        (json.dumps(["notify", 7]), "delivery_command_is_not_a_list_of_strings"),
        (json.dumps([]), "delivery_command_is_empty"),
    ],
)
def test_unusable_command_override_is_recorded_as_a_failure(job, monkeypatch, override, reason):
    """A configured-but-unusable notifier must not read as an unconfigured one.

    Both deliver nothing, so the record is the only thing that tells them apart.
    A caller waiting on a completion notice that can never arrive has to be able
    to find out why, and the named reason is where it says so.
    """
    calls: list = []
    monkeypatch.setattr(_notify_hook.subprocess, "Popen", lambda *a, **k: calls.append(a))
    _no_settings_notifier(monkeypatch)

    rc = _notify_hook.main(["--run-id", job, "--status", "completed", "--command", override])
    assert rc == 0  # the terminal path still never fails
    assert calls == []  # and nothing is spawned
    outcome = jobs._read_job(job)["notify_delivery"]
    assert outcome["attempted"] is False
    assert outcome["ok"] is False
    assert outcome["error"] == reason
    # The distinction that matters: this is not the shape a silent default takes.
    assert outcome != {"attempted": False}


def test_configured_notifier_without_a_command_is_recorded_as_a_failure(job, monkeypatch):
    """A notifier this hook cannot run is configured, not absent."""
    calls: list = []
    monkeypatch.setattr(_notify_hook.subprocess, "Popen", lambda *a, **k: calls.append(a))
    monkeypatch.setattr(
        "lionhub.state.lifecycle.notify_settings.resolve_notify_config",
        lambda **_kw: NotifyConfigResolution(
            handler=ResolvedNotifyHandler(python_ref="os.path:join")
        ),
    )

    rc = _notify_hook.main(["--run-id", job, "--status", "completed"])
    assert rc == 0
    assert calls == []
    outcome = jobs._read_job(job)["notify_delivery"]
    assert outcome["error"] == "configured_notifier_has_no_delivery_command"


def test_unreadable_notify_settings_are_recorded_as_a_failure(job, monkeypatch):
    """Settings that raise must not be reported as no notifier configured."""
    calls: list = []
    monkeypatch.setattr(_notify_hook.subprocess, "Popen", lambda *a, **k: calls.append(a))

    def _boom(**_kw):
        raise RuntimeError("settings file is corrupt")

    monkeypatch.setattr("lionhub.state.lifecycle.notify_settings.resolve_notify_config", _boom)

    rc = _notify_hook.main(["--run-id", job, "--status", "completed"])
    assert rc == 0  # a broken settings file still cannot break the terminal path
    assert calls == []
    outcome = jobs._read_job(job)["notify_delivery"]
    assert outcome["error"] == "notify_settings_unreadable:RuntimeError"


def _settings_notifier(monkeypatch, on_terminal):
    """Drive the real resolver with *on_terminal* as lionagi's own setting."""
    monkeypatch.setattr(
        "lionhub.state.lifecycle.notify_settings.settings_layers",
        lambda project_dir, *, include_project: [
            (Path("settings.yaml"), {"notify": {"on_terminal": on_terminal}})
        ],
    )


@pytest.mark.parametrize(
    ("on_terminal", "reason"),
    [
        ("notify-hook | grep x", "on_terminal_command_requires_shell_features"),
        ('notify-hook "unbalanced', "on_terminal_command_not_parseable"),
        ("   ", "on_terminal_command_is_empty"),
        (12345, "on_terminal_not_string_or_mapping"),
        (
            {"enabled": True, "adapter": {"kind": "exec", "argv": []}},
            "on_terminal_command_is_empty",
        ),
        (
            {"enabled": True, "adapter": {"kind": "exec", "argv": "notify-hook"}},
            "exec_adapter_argv_not_a_list_of_strings",
        ),
        ({"enabled": True}, "enabled_without_adapter"),
        (
            {"enabled": True, "adapter": {"kind": "carrier-pigeon"}},
            "adapter_kind_unsupported",
        ),
        (
            {"enabled": True, "adapter": {"kind": "python", "ref": "no-colon"}},
            "python_adapter_ref_invalid",
        ),
        (
            {
                "enabled": True,
                "adapter": {"kind": "exec", "argv": ["notify-hook"]},
                "filter": "session",
            },
            "filter_not_a_mapping",
        ),
        (
            {
                "enabled": True,
                "adapter": {"kind": "exec", "argv": ["notify-hook"]},
                "filter": {"unexpected": True},
            },
            "filter_has_unknown_keys",
        ),
        (
            {
                "enabled": True,
                "adapter": {"kind": "exec", "argv": ["notify-hook"]},
                "filter": {"kinds": 0},
            },
            "filter_kinds_not_a_list_of_strings",
        ),
        (
            {
                "enabled": True,
                "adapter": {"kind": "exec", "argv": ["notify-hook"]},
                "filter": {"kinds": ["not-a-terminal-entity"]},
            },
            "filter_kinds_unsupported",
        ),
        (
            {
                "enabled": True,
                "adapter": {"kind": "exec", "argv": ["notify-hook"]},
                "filter": {"ids": 1},
            },
            "filter_ids_not_a_list_of_strings",
        ),
    ],
)
def test_rejected_settings_notifier_is_recorded_as_a_failure(job, monkeypatch, on_terminal, reason):
    """A notifier that was configured wrong is a failure, never the default silence.

    Every one of these settings shapes asked for a notice. None of them can
    deliver one. Reporting them the way an unconfigured notifier is reported
    would tell the operator they configured nothing, when what they actually
    have is a notice that will never arrive.
    """
    calls: list = []
    monkeypatch.setattr(_notify_hook.subprocess, "Popen", lambda *a, **k: calls.append(a))
    _settings_notifier(monkeypatch, on_terminal)

    rc = _notify_hook.main(["--run-id", job, "--status", "completed"])
    assert rc == 0  # the terminal path still never fails
    assert calls == []  # and nothing is spawned
    outcome = jobs._read_job(job)["notify_delivery"]
    assert outcome["error"] == reason
    assert outcome["ok"] is False
    assert outcome != {"attempted": False}  # not the shape a silent default takes


@pytest.mark.parametrize(
    "on_terminal",
    [
        None,  # notify.on_terminal absent entirely
        {"enabled": False, "adapter": {"kind": "exec", "argv": ["should-not-run"]}},
        {"adapter": None},  # a mapping that never asked to be enabled
    ],
)
def test_silence_by_choice_stays_silence(job, monkeypatch, on_terminal):
    """The chosen-silence shapes must not become failures: nothing was asked for."""
    calls: list = []
    monkeypatch.setattr(_notify_hook.subprocess, "Popen", lambda *a, **k: calls.append(a))
    _settings_notifier(monkeypatch, on_terminal)

    rc = _notify_hook.main(["--run-id", job, "--status", "completed"])
    assert rc == 0
    assert calls == []
    assert jobs._read_job(job)["notify_delivery"] == {"attempted": False}


def test_settings_notifier_resolves_and_delivers(job, monkeypatch):
    """The happy path still resolves through settings and delivers."""
    captured: dict = {}

    def fake_popen(argv, **kw):
        captured["argv"] = _command(argv)
        return _FakeCompleted(0)

    monkeypatch.setattr(_notify_hook.subprocess, "Popen", fake_popen)
    _settings_notifier(monkeypatch, "notify-hook {run_id} {status}")

    rc = _notify_hook.main(["--run-id", job, "--status", "completed"])
    assert rc == 0
    assert captured["argv"] == ["notify-hook", job, "completed"]
    assert jobs._read_job(job)["notify_delivery"]["ok"] is True


def test_unknown_run_id_is_noop(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "JOBS_DIR", tmp_path / "jobs")
    monkeypatch.delenv("LIONAGI_MCP_NOTIFY_COMMAND", raising=False)
    calls: list = []
    monkeypatch.setattr(_notify_hook.subprocess, "Popen", lambda *a, **k: calls.append(a))
    _no_settings_notifier(monkeypatch)
    # No job record on disk: mark_terminal reports an absent record, delivery
    # still resolves to nothing, and the hook exits cleanly.
    rc = _notify_hook.main(["--run-id", "nope", "--status", "completed"])
    assert rc == 0
    assert calls == []


def _console_log(run_id: str) -> str:
    path = config.job_dir(run_id) / "console.log"
    return path.read_text(encoding="utf-8") if path.exists() else ""


def test_failed_delivery_ends_the_leg_log_with_a_stated_failure(job, monkeypatch):
    """The log is the fallback for the notice, so it must say the notice died.

    Without this the log of a run whose notice never arrived is
    indistinguishable from the log of a run still working: it simply ends.
    """
    config.job_dir(job).mkdir(parents=True, exist_ok=True)
    (config.job_dir(job) / "console.log").write_text("work happened\n", encoding="utf-8")
    monkeypatch.setattr(_notify_hook.subprocess, "Popen", lambda *a, **k: _FakeCompleted(7))

    command = json.dumps(["notify", "{status}"])
    _notify_hook.main(["--run-id", job, "--status", "completed", "--command", command])

    log = _console_log(job)
    assert "work happened" in log  # appended, never rewritten
    assert "NOT delivered" in log
    assert "exit code 7" in log


def test_spawn_error_is_named_in_the_leg_log(job, monkeypatch):
    def boom(*_a, **_k):
        raise OSError("no such command")

    config.job_dir(job).mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(_notify_hook.subprocess, "Popen", boom)

    command = json.dumps(["nonexistent-notifier", "{status}"])
    _notify_hook.main(["--run-id", job, "--status", "completed", "--command", command])

    assert "OSError" in _console_log(job)


def test_a_configured_but_unusable_notifier_also_reaches_the_log(job, monkeypatch):
    """Recorded as a failure on the job, so it must read as one in the log too."""
    config.job_dir(job).mkdir(parents=True, exist_ok=True)
    _no_settings_notifier(monkeypatch)
    monkeypatch.setattr(_notify_hook.subprocess, "Popen", lambda *a, **k: _FakeCompleted(0))

    _notify_hook.main(["--run-id", job, "--status", "completed", "--command", "not json ["])

    assert "delivery_command_is_not_valid_json" in _console_log(job)


def test_successful_delivery_writes_nothing_to_the_log(job, monkeypatch):
    config.job_dir(job).mkdir(parents=True, exist_ok=True)
    (config.job_dir(job) / "console.log").write_text("work happened\n", encoding="utf-8")
    monkeypatch.setattr(_notify_hook.subprocess, "Popen", lambda *a, **k: _FakeCompleted(0))

    command = json.dumps(["notify", "{status}"])
    _notify_hook.main(["--run-id", job, "--status", "completed", "--command", command])

    assert _console_log(job) == "work happened\n"


def test_an_unverified_delivery_warns_in_the_log_instead_of_passing_silently(job, monkeypatch):
    """A degraded result only the record knows about is one nobody acts on.

    The command shape here exits zero when its send was refused, so the zero is
    not evidence. Recording that on the job was half the job: the log is where an
    operator actually looks, and an ordinary success there means they stop
    looking. The line has to say the notice is unconfirmed while not claiming a
    failure that probably did not happen.
    """
    config.job_dir(job).mkdir(parents=True, exist_ok=True)
    (config.job_dir(job) / "console.log").write_text("work happened\n", encoding="utf-8")
    monkeypatch.setattr(_notify_hook.subprocess, "Popen", lambda *a, **k: _FakeCompleted(0))

    command = json.dumps(["kkernel", "exec", "comm.send(to='recipient', content='{status}')"])
    _notify_hook.main(["--run-id", job, "--status", "completed", "--command", command])

    log = _console_log(job)
    assert "work happened" in log  # appended, never rewritten
    assert "WARNING" in log
    assert "kkernel_exec_without_strict_exits_zero_on_a_refused_op" in log
    # not reported as a failure: the notice most likely did arrive
    assert "NOT delivered" not in log
    # and the record still says the run's delivery did not fail
    assert jobs._read_job(job)["notify_delivery"]["ok"] is True
    assert jobs._read_job(job)["notify_delivery"]["delivery_verified"] is False


def test_the_same_command_with_strict_is_verified_and_stays_silent(job, monkeypatch):
    """The control: --strict makes the exit code mean what it says.

    Without this, a test asserting the warning fires proves only that the log can
    be written to, not that the marker is what decides it.
    """
    config.job_dir(job).mkdir(parents=True, exist_ok=True)
    (config.job_dir(job) / "console.log").write_text("work happened\n", encoding="utf-8")
    monkeypatch.setattr(_notify_hook.subprocess, "Popen", lambda *a, **k: _FakeCompleted(0))

    command = json.dumps(
        ["kkernel", "exec", "--strict", "comm.send(to='recipient', content='{status}')"]
    )
    _notify_hook.main(["--run-id", job, "--status", "completed", "--command", command])

    assert _console_log(job) == "work happened\n"
    assert "delivery_verified" not in jobs._read_job(job)["notify_delivery"]


def test_silence_by_choice_writes_nothing_to_the_log(job, monkeypatch):
    """Nothing configured is the documented default, not a delivery failure."""
    config.job_dir(job).mkdir(parents=True, exist_ok=True)
    (config.job_dir(job) / "console.log").write_text("work happened\n", encoding="utf-8")
    _no_settings_notifier(monkeypatch)

    _notify_hook.main(["--run-id", job, "--status", "completed"])

    assert _console_log(job) == "work happened\n"


def test_an_unwritable_log_does_not_break_the_terminal_path(job, monkeypatch):
    """The run already finished; a log that cannot be appended to is not fatal."""
    monkeypatch.setattr(_notify_hook.subprocess, "Popen", lambda *a, **k: _FakeCompleted(7))
    # A directory where the log file belongs: opening it for append raises an
    # OSError from the real filesystem rather than from a patched stand-in.
    (config.job_dir(job) / "console.log").mkdir(parents=True, exist_ok=True)

    command = json.dumps(["notify", "{status}"])
    rc = _notify_hook.main(["--run-id", job, "--status", "completed", "--command", command])

    assert rc == 0
    assert jobs._read_job(job)["notify_delivery"]["ok"] is False


def test_the_record_names_which_notifier_failed(job, monkeypatch):
    """A failed delivery says which notifier it was, without keeping its output.

    The exit code alone says a delivery failed; on a host with more than one
    notifier configured over time it does not say which. The program name is
    operator configuration, already readable by whoever wrote it, so naming it
    costs nothing the command's own output would have cost.
    """
    monkeypatch.setattr(_notify_hook.subprocess, "Popen", lambda *a, **k: _FakeCompleted(3))

    command = json.dumps(["notify-webhook", "--status", "{status}"])
    rc = _notify_hook.main(["--run-id", job, "--status", "completed", "--command", command])

    assert rc == 0
    outcome = jobs._read_job(job)["notify_delivery"]
    assert outcome["command"] == "notify-webhook"
    assert outcome["exit_code"] == 3 and outcome["error"] is None


def test_the_named_program_is_the_configured_token_not_the_substituted_one(job, monkeypatch):
    """The name comes from the template, so no run field can reach the record.

    Substitution puts run fields into the argv that is spawned. Taking the name
    from the template instead means what lands on the record is exactly the token
    an operator wrote in their settings, whatever the run was called.
    """
    spawned: list = []
    monkeypatch.setattr(
        _notify_hook.subprocess,
        "Popen",
        lambda argv, **_k: spawned.append(_command(argv)) or _FakeCompleted(1),
    )

    command = json.dumps(["notify-{status}"])
    rc = _notify_hook.main(["--run-id", job, "--status", "completed", "--command", command])

    assert rc == 0
    assert spawned == [["notify-completed"]]  # the run's field reached the argv
    assert jobs._read_job(job)["notify_delivery"]["command"] == "notify-{status}"


def test_a_notifier_that_never_started_stays_tellable_from_one_that_ran(job, monkeypatch):
    """Naming the program must not blur the two ways a delivery fails.

    "the notifier is not there" and "the notifier ran and rejected this" send an
    operator to different places, and the record has always told them apart by
    which of exit_code / error is filled in. Adding the name leaves that intact.
    """
    command = json.dumps(["notify-webhook", "{status}"])

    def _boom(*_a, **_k):
        raise OSError("no such command")

    monkeypatch.setattr(_notify_hook.subprocess, "Popen", _boom)
    _notify_hook.main(["--run-id", job, "--status", "completed", "--command", command])
    never_started = jobs._read_job(job)["notify_delivery"]

    monkeypatch.setattr(_notify_hook.subprocess, "Popen", lambda *a, **k: _FakeCompleted(3))
    _notify_hook.main(["--run-id", job, "--status", "completed", "--command", command])
    ran_and_failed = jobs._read_job(job)["notify_delivery"]

    assert never_started["command"] == ran_and_failed["command"] == "notify-webhook"
    assert never_started["exit_code"] is None and never_started["error"] == "OSError"
    assert ran_and_failed["exit_code"] == 3 and ran_and_failed["error"] is None


def test_a_configuration_with_no_program_in_it_names_none(job, monkeypatch):
    """An override that never parsed has no program, and none is invented."""
    monkeypatch.setattr(_notify_hook.subprocess, "Popen", lambda *a, **k: _FakeCompleted(0))
    _no_settings_notifier(monkeypatch)

    rc = _notify_hook.main(["--run-id", job, "--status", "completed", "--command", "not json ["])

    assert rc == 0
    outcome = jobs._read_job(job)["notify_delivery"]
    assert outcome["error"] == "delivery_command_is_not_valid_json"
    assert outcome["command"] is None


def test_the_delivery_commands_own_output_is_still_never_kept(job, monkeypatch):
    """Naming the program changes nothing about what the command may say.

    Its stdout/stderr are free text that can carry a credential the command
    obtained anywhere, so the record holds only fields this hook chose. That
    invariant is unchanged; what changed is how it's kept: output used to be
    discarded at the pipe, which also discarded any way to tell one failure
    from another, so every failed delivery recorded a bare exit code. It is
    now read, matched against a closed vocabulary, and dropped -- only the
    matched name is stored, so a future change letting an unmatched failure
    contribute its own words fails here instead of passing review.
    """
    seen: dict = {}

    def _run(argv, **kwargs):
        seen.update(kwargs)
        return _FakeCompleted(4, stdout="token=sk-live-AAAA", stderr="permission denied for /etc/x")

    monkeypatch.setattr(_notify_hook.subprocess, "Popen", _run)

    command = json.dumps(["notify-webhook"])
    _notify_hook.main(["--run-id", job, "--status", "completed", "--command", command])

    outcome = jobs._read_job(job)["notify_delivery"]
    assert set(outcome) == {"attempted", "ok", "exit_code", "error", "failure_class", "command"}
    assert outcome["failure_class"] in {n for n, _ in _notify_hook._FAILURE_CLASSES} | {
        _notify_hook._FAILURE_UNKNOWN
    }
    # Nothing the command said survives into the persisted record.
    for token in ("sk-live", "AAAA", "/etc/x"):
        assert token not in json.dumps(outcome)


# The run whose log this is, standing in for the CLI: it writes ordinary output,
# fires its --notify template the way the CLI does (shlex-split, ``{status}``
# replaced), and then writes more output before exiting. That last part is the
# whole point — the hook appends to a log whose writer is still running and
# still holding the descriptor it was spawned with.
_LI_SHIM_THAT_KEEPS_WRITING = """\
import shlex, subprocess, sys

argv = sys.argv[1:]
template = argv[argv.index("--notify") + 1]

sys.stdout.write("ordinary output before the notice\\n")
subprocess.run(
    [tok.replace("{status}", "completed") for tok in shlex.split(template)],
    check=False,
)
sys.stdout.write("ordinary final output\\n")
"""


_LI_SHIM_WITH_A_DELIVERY_GATED_NOTIFY_TIMEOUT = """\
import asyncio, json, os, sys, time
from contextlib import contextmanager, suppress
from pathlib import Path

from anyio import current_time, move_on_after
from lionhub.serve.cli.orchestrate._notify import register_flow_notify_scope
from lionhub.serve.mcp import config
from lionhub.state.lifecycle import callbacks
from lionhub.state.lifecycle.callbacks import (
    EntityRef,
    RunTerminalEnvelope,
    TerminalCallbackRegistry,
)


def _write_manifest(manifest, payload):
    # Atomic, because the test polls this file from another process while this one
    # writes it. write_text truncates on open, so a poll landing in that window reads
    # an empty file. The CLI this shim stands in for writes its manifest the same way.
    tmp = manifest.parent / (manifest.name + ".tmp")
    tmp.write_text(json.dumps(payload))
    os.replace(tmp, manifest)


async def main():
    delivered = Path(sys.argv[1])
    argv = sys.argv[2:]
    template = argv[argv.index("--notify") + 1]
    run_id = os.environ[config.RUN_ID_ENV_VAR]
    run_dir = config.run_dir(run_id)
    run_dir.mkdir(parents=True, exist_ok=True)
    manifest = run_dir / "run.json"
    _write_manifest(manifest, {"status": "running"})

    registry = TerminalCallbackRegistry(budget_seconds=30)
    register_flow_notify_scope(
        registry,
        override=template,
        entity_kind="session",
        entity_id="session-1",
        invocation_id=None,
        flow_kind="agent",
        playbook=None,
        save_dir=None,
        cwd=os.getcwd(),
        started_at=time.time(),
    )
    scope_ready = asyncio.get_running_loop().create_future()

    @contextmanager
    def track_scope(budget):
        with move_on_after(budget) as scope:
            scope_ready.set_result(scope)
            yield scope

    async def expire_after_delivery():
        scope = await scope_ready
        while not delivered.exists():
            await asyncio.sleep(0.01)
        scope.deadline = current_time()

    # Let the real registry scope cancel the hook after the delivery signal.
    # The registry's initial budget bounds startup only.
    callbacks.move_on_after = track_scope
    expiry = asyncio.create_task(expire_after_delivery())
    try:
        await registry.emit(
            RunTerminalEnvelope(
                event_id="event-1",
                entity=EntityRef(kind="session", id="session-1"),
                previous_status="running",
                terminal_status="completed",
                reason_code="run.completed.ok",
                occurred_at=time.time(),
            )
        )
    finally:
        expiry.cancel()
        with suppress(asyncio.CancelledError):
            await expiry
    _write_manifest(manifest, {
        "status": "completed",
        "cancelled_after_delivery": expiry.done() and not expiry.cancelled()
        and scope_ready.result().cancelled_caught,
    })
    print("terminal manifest written", flush=True)


asyncio.run(main())
"""


_DELIVERY_THAT_WAITS_FOR_RELEASE = """\
import sys, time
from pathlib import Path

delivered, release, stopped = map(Path, sys.argv[1:])
ready = delivered.with_suffix(".tmp")
ready.write_text("delivered")
ready.replace(delivered)
deadline = time.monotonic() + 35
while not release.exists() and time.monotonic() < deadline:
    time.sleep(0.01)
stopped.touch()
"""


def test_outer_notify_timeout_keeps_an_attempt_record_after_delivery(monkeypatch, tmp_path):
    """A delivered notice cannot become null when the CLI times out its hook.

    The callback deadline expires after the delivery signals its side effect.
    The delivery runs in a separate process group and waits for test cleanup.
    The CLI writes its terminal manifest after the callback returns.
    """
    monkeypatch.setenv("LIONAGI_HOME", str(tmp_path))
    monkeypatch.setattr(config, "LIONAGI_HOME", tmp_path)
    monkeypatch.setenv(
        "PYTHONPATH",
        os.pathsep.join(
            str(Path(__file__).resolve().parents[2] / root) for root in (".", "lionhub/src")
        ),
    )
    monkeypatch.setattr(config, "JOBS_DIR", tmp_path / "mcp" / "jobs")
    monkeypatch.setattr("lionhub.orchestration.runs.RUNS_ROOT", tmp_path / "runs")

    shim = tmp_path / "li_shim.py"
    shim.write_text(_LI_SHIM_WITH_A_DELIVERY_GATED_NOTIFY_TIMEOUT)
    delivery = tmp_path / "delivery.py"
    delivery.write_text(_DELIVERY_THAT_WAITS_FOR_RELEASE)
    delivered = tmp_path / "delivered"
    release = tmp_path / "release"
    stopped = tmp_path / "stopped"

    def _li_command():
        return [sys.executable, str(shim), str(delivered)]

    monkeypatch.setattr(config, "li_command", _li_command)

    try:
        handle = jobs.submit(
            "agent",
            [],
            notify_command=json.dumps(
                [sys.executable, str(delivery), str(delivered), str(release), str(stopped)]
            ),
            no_mcp_config=True,
        )
        run_id = handle["run_id"]
        manifest = tmp_path / "runs" / run_id / "run.json"
        deadline = time.monotonic() + 60
        observed = {}
        while time.monotonic() < deadline:
            if manifest.exists():
                observed = json.loads(manifest.read_text())
            if observed.get("status") == "completed":
                break
            time.sleep(0.05)
        marker = delivered.read_text() if delivered.exists() else None
        assert (
            observed.get("status") == "completed"
            and marker == "delivered"
            and observed.get("cancelled_after_delivery") is True
        ), (
            f"manifest status={observed.get('status')!r}, delivery marker={marker!r}, "
            f"cancelled after delivery={observed.get('cancelled_after_delivery')!r}; "
            f"shim log:\n{_console_log(run_id)}"
        )

        status = jobs.status(run_id)
        assert status["terminal_source"] == jobs.TERMINAL_SOURCE_HOOK
        assert status["notify_delivery"]["attempted"] is True
        assert status["notify_delivery"]["ok"] is None
        assert status["notify_delivery"]["error"] == "delivery_outcome_unknown"
        row = next(item for item in jobs.list_jobs() if item["run_id"] == run_id)
        assert row["notify_delivery_state"] == "unknown"
    finally:
        release.touch()

    deadline = time.monotonic() + 5
    while not stopped.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert stopped.exists(), "the detached delivery did not acknowledge release"


def test_the_delivery_timeout_fits_inside_the_deadline_that_kills_the_hook():
    """The hook's own timeout must fire before its supervisor's, or it never records.

    The supervised path carried a 30s delivery timeout under a 10s terminal
    callback deadline, so the hook's timeout could not fire: a slow notifier was
    killed mid-delivery every time and the write-ahead "unknown" outcome became
    the run's permanent answer. The reserve is the room left to write it down.
    """
    timeout = _notify_hook._supervised_delivery_timeout()

    assert timeout + _notify_hook._RECORDING_RESERVE_S < HANDLER_BUDGET_SECONDS
    # The in-process observer has no supervisor, so it keeps the longer one.
    assert timeout < _notify_hook._DELIVERY_TIMEOUT_S


@pytest.mark.parametrize(
    ("spent", "expected"),
    [
        (0.0, 7.0),
        # Past the point where a one-second floor would start overdrawing.
        (6.5, 0.5),
        (7.0, 0.0),
        # Already inside the reserve: there is nothing left to hand out, and
        # handing out a minimum here is what spends the recording window.
        (9.0, 0.0),
    ],
)
def test_the_delivery_timeout_is_what_the_budget_arithmetic_leaves(spent, expected, monkeypatch):
    """Pinned per elapsed value, so the budget cannot quietly become a constant.

    ``HANDLER_BUDGET_SECONDS`` minus the startup allowance, minus what this hook
    has already spent, minus the reserve that records the outcome. Asserting
    only that the result is positive and under the deadline passes for any fixed
    number in that range, including one that ignores the elapsed time entirely.
    """
    monkeypatch.setattr(_notify_hook, "_STARTED_AT", time.monotonic() - spent)

    timeout = _notify_hook._supervised_delivery_timeout()

    assert timeout == pytest.approx(expected, abs=0.25)
    # The invariant the number exists to hold. Once the budget is gone the
    # overdraw is already there and no return value undoes it, so what the
    # function controls is whether it hands out time it does not have.
    assert timeout == 0.0 or (
        spent + _notify_hook._STARTUP_ALLOWANCE_S + timeout + _notify_hook._RECORDING_RESERVE_S
        <= HANDLER_BUDGET_SECONDS
    )


def test_the_hook_delivers_under_the_supervised_timeout(job, monkeypatch):
    """``main`` is the supervised caller, so it must not use the in-process default."""
    seen: dict = {}

    def _capture(*args, **kwargs):
        seen.update(kwargs)
        return {"attempted": False}

    monkeypatch.setattr(_notify_hook, "deliver_terminal_notice", _capture)

    rc = _notify_hook.main(["--run-id", job, "--status", "completed"])

    assert rc == 0
    assert seen["timeout"] < _notify_hook._DELIVERY_TIMEOUT_S
    assert seen["timeout"] + _notify_hook._RECORDING_RESERVE_S < HANDLER_BUDGET_SECONDS


def test_a_delivery_that_outlives_the_timeout_is_recorded_not_left_unknown(job, monkeypatch):
    """A notifier that runs long is a recorded timeout, not an unreadable outcome.

    The distinction is the whole point of the bound: "timed out" tells a reader
    the notice did not arrive, while the write-ahead "unknown" cannot say
    whether it did, and a run that keeps it has spent its one chance to say so.
    """
    monkeypatch.setattr(_notify_hook, "_supervised_delivery_timeout", lambda: 0.2)
    command = json.dumps([sys.executable, "-c", "import time; time.sleep(5)"])

    rc = _notify_hook.main(["--run-id", job, "--status", "completed", "--command", command])

    assert rc == 0
    delivery = jobs.status(job)["notify_delivery"]
    assert delivery["attempted"] is True
    assert delivery["ok"] is False
    assert delivery["error"] == "TimeoutExpired"
    assert delivery["failure_class"] == "timeout"
    # Recorded, but as unconfirmed rather than failed: a notifier can send the
    # notice and then hang, so "NOT delivered" would be a claim this cannot
    # support, and one an operator would act on by sending it twice.
    assert delivery["delivery_verified"] is False
    assert delivery["unverified_reason"] == "delivery_timed_out"
    assert delivery["process_cleanup"] in ("confirmed_empty", "unconfirmed")
    entry = next(row for row in jobs.list_jobs() if row["run_id"] == job)
    assert entry["process_cleanup"] == delivery["process_cleanup"]
    assert entry["notify_delivery_state"] == "unknown"
    log = _console_log(job)
    assert "could NOT be confirmed" in log
    assert "NOT delivered" not in log


def _alive(pid: int) -> bool:
    """Running, as opposed to exited. A zombie still answers ``kill(pid, 0)`` but has exited.

    A process whose status cannot be read counts as alive, so the descendant check below
    can only fail on an unreadable process, never pass on one.
    """
    import psutil

    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False
    except psutil.AccessDenied:
        return True


def test_alive_reads_an_exited_unreaped_child_as_gone():
    assert _alive(os.getpid())
    child = subprocess.Popen([sys.executable, "-c", ""])
    try:
        deadline = time.monotonic() + 10.0
        while _alive(child.pid) and time.monotonic() < deadline:
            time.sleep(0.01)
        # Not reaped yet, so signal 0 still reaches the pid; _alive reads it as exited.
        os.kill(child.pid, 0)
        assert not _alive(child.pid)
    finally:
        child.wait()
    assert not _alive(child.pid)


@pytest.mark.timeout(60)
def test_a_timed_out_delivery_takes_its_forked_descendants_with_it(job, monkeypatch, tmp_path):
    """Expiry has to collect the whole tree, not just the process it started.

    A notifier that forks — a shell wrapper, a mailer that backgrounds its send
    — leaves that descendant running when only the direct child is killed. One
    per terminal event, holding whatever the notifier held, with nothing left
    watching them. Real processes because the defect is in how the delivery is
    started, which a stand-in cannot have.
    """
    pidfile = tmp_path / "descendant.pid"
    script = (
        "import subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
        f"open({str(pidfile)!r}, 'w').write(str(child.pid))\n"
        "time.sleep(120)\n"
    )
    monkeypatch.setattr(_notify_hook, "_supervised_delivery_timeout", lambda: 2.0)
    command = json.dumps([sys.executable, "-c", script])

    rc = _notify_hook.main(["--run-id", job, "--status", "completed", "--command", command])

    assert rc == 0
    assert jobs.status(job)["notify_delivery"]["error"] == "TimeoutExpired"
    assert pidfile.exists(), "the notifier never got far enough to fork; timeout too tight"
    descendant = int(pidfile.read_text())
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and _alive(descendant):
            time.sleep(0.05)
        assert not _alive(descendant), "a forked descendant outlived the delivery"
    finally:
        # Never leave one behind, including when the assertion above is why.
        try:
            os.kill(descendant, signal.SIGKILL)
        except OSError:
            pass


def test_the_failure_notice_survives_the_runs_own_remaining_output(monkeypatch, tmp_path):
    """The appended notice must not be overwritten by the run that is still writing.

    The hook appends to the log while the run that owns it is alive, so the two
    write to one file through different descriptors. A run whose descriptor
    carries its own offset writes its next line back over whatever was appended
    behind it, and the notice — the only trace of a notice that never arrived —
    goes with it, on a log that was perfectly writable.

    End to end through ``submit`` because that is where the descriptor is
    opened: the mode it is opened in is the behaviour under test, and a test
    that opened its own would assert about itself.
    """
    # A lionagi home of this test's own, for this process and for every process
    # it starts: the hook runs in one of those and derives its own job directory
    # from the environment, so patching the constant here alone would leave the
    # two halves of this test writing to two different directories.
    monkeypatch.setenv("LIONAGI_HOME", str(tmp_path))
    monkeypatch.setattr(config, "LIONAGI_HOME", tmp_path)
    monkeypatch.setattr(config, "JOBS_DIR", tmp_path / "mcp" / "jobs")
    # The run is launched by absolute script path, so it imports whichever
    # lionagi its interpreter resolves — which is this checkout only when the
    # installed distribution happens to point here.
    monkeypatch.setenv(
        "PYTHONPATH",
        os.pathsep.join(
            str(Path(__file__).resolve().parents[2] / root) for root in (".", "lionhub/src")
        ),
    )
    # A real delivery that really fails: the outcome the code builds from an
    # exit code of its own, not one handed to it.
    monkeypatch.setenv("LIONAGI_MCP_NOTIFY_COMMAND", json.dumps(["/bin/sh", "-c", "exit 1"]))
    shim = tmp_path / "li_shim.py"
    shim.write_text(_LI_SHIM_THAT_KEEPS_WRITING)
    monkeypatch.setattr(config, "li_command", lambda: [sys.executable, str(shim)])

    handle = jobs.submit("agent", [], no_mcp_config=True)
    _wait_for_run_to_finish(handle["run_id"])

    log = _console_log(handle["run_id"])
    # Positive control: the run itself wrote, and wrote last, so a missing
    # notice cannot be read as a probe that never ran the hook at all.
    assert "ordinary output before the notice" in log
    assert "ordinary final output" in log
    assert jobs._read_job(handle["run_id"])["notify_delivery"] == {
        "attempted": True,
        "ok": False,
        "exit_code": 1,
        "error": None,
        "failure_class": "unknown",
        "command": "/bin/sh",
    }
    assert "[notify]" in log
    assert "NOT delivered" in log


def _wait_for_run_to_finish(run_id: str, timeout: float = 60.0) -> None:
    """Wait until the run's last write has landed.

    The run is spawned detached, so there is nothing to wait on here. Waiting
    for its final line rather than for the delivery record is what makes the
    read that follows deterministic: that line is written after the hook has
    already run, so once it is on disk both writers are done and what the log
    holds is what it will hold.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if "ordinary final output" in _console_log(run_id):
            return
        time.sleep(0.05)
    raise AssertionError(f"the run never finished writing. log:\n{_console_log(run_id)}")


# --- the delivery's working directory decides which seat signs the notice ------


def _job_with(monkeypatch, tmp_path, **extra):
    """A job record carrying *extra*, on an isolated jobs root."""
    monkeypatch.setattr(config, "JOBS_DIR", tmp_path / "jobs")
    monkeypatch.delenv("LIONAGI_MCP_NOTIFY_COMMAND", raising=False)
    monkeypatch.delenv("LIONAGI_MCP_NOTIFY_TARGET", raising=False)
    monkeypatch.delenv("LIONAGI_MCP_NOTIFY_CWD", raising=False)
    rid = jobs.new_run_id()
    jobs._write_job({"run_id": rid, "kind": "agent", "label": "t1", "status": "running", **extra})
    return rid


def test_delivery_runs_where_the_run_was_submitted_not_where_it_ran(monkeypatch, tmp_path):
    """The notifier's identity comes from the submitting seat, not the run's directory.

    A notifier that resolves who it is from its working directory signs with
    whoever owns that directory. Inheriting would sign every notice with the
    owner of wherever the run happened to execute — a worktree, another seat's
    repo — silently, and downstream routing acts on that signature.
    """
    submit_dir = tmp_path / "seat"
    submit_dir.mkdir()
    run_dir = tmp_path / "worktree"
    run_dir.mkdir()
    rid = _job_with(monkeypatch, tmp_path, cwd=str(run_dir), submit_cwd=str(submit_dir))

    captured: dict = {}
    monkeypatch.setattr(
        _notify_hook.subprocess,
        "Popen",
        lambda *_a, **kw: captured.update(kw) or _FakeCompleted(0),
    )

    command = json.dumps(["notify", "{run_id}"])
    assert _notify_hook.main(["--run-id", rid, "--status", "completed", "--command", command]) == 0
    assert captured["cwd"] == str(submit_dir)
    assert captured["cwd"] != str(run_dir)


@pytest.mark.parametrize("explicit_run_cwd", [True, False], ids=["submit-cwd", "recorded-cwd"])
def test_both_callers_deliver_from_the_same_directory(monkeypatch, tmp_path, explicit_run_cwd):
    """The hook and the reaper deliver the same run details from the signing directory."""
    monkeypatch.setattr("lionhub.orchestration.runs.RUNS_ROOT", tmp_path / "runs")
    monkeypatch.delenv("LIONAGI_NOTIFY_PAYLOAD", raising=False)
    submit_dir = tmp_path / "seat"
    submit_dir.mkdir()
    signing_dir = tmp_path / "sender"
    signing_dir.mkdir()
    run_dir = tmp_path / "worktree"
    run_dir.mkdir()
    artifact_root = tmp_path / "custom-output"
    monkeypatch.setattr(
        "lionhub.state.lifecycle.notify_settings.resolve_notify_config",
        lambda **_: NotifyConfigResolution(
            handler=ResolvedNotifyHandler(argv=("notify", "{run_id}", "{sender}", "{target}"))
        ),
    )
    rid = _job_with(
        monkeypatch,
        tmp_path,
        cwd=str(run_dir) if explicit_run_cwd else None,
        submit_cwd=str(submit_dir),
        sender_cwd=str(signing_dir),
        notify_sender="reviewer-a",
        notify_target="reviewer-b",
        status="exited",
    )
    manifest = config.run_manifest(rid)
    manifest.parent.mkdir(parents=True)
    manifest.write_text(
        json.dumps({"run_id": rid, "cwd": str(run_dir), "artifact_root": str(artifact_root)}),
        encoding="utf-8",
    )

    seen = []

    def fake_popen(argv, **kwargs):
        proc = _FakeCompleted(0)
        seen.append((_command(argv), kwargs, proc))
        return proc

    monkeypatch.setattr(_notify_hook.subprocess, "Popen", fake_popen)

    # caller 1: the run's own terminal hook
    result = _notify_hook.main(
        [
            "--run-id",
            rid,
            "--status",
            "completed",
            "--sender",
            "reviewer-a",
            "--target",
            "reviewer-b",
        ]
    )
    assert result == 0
    # caller 2: the observer publishing an end for a run whose process never got there
    jobs._deliver_reap_notice(rid, jobs._read_job(rid))

    assert len(seen) == 2
    for argv, kwargs, proc in seen:
        assert argv == ["notify", rid, "reviewer-a", "reviewer-b"]
        assert kwargs["cwd"] == str(signing_dir)
        assert kwargs["env"]["LIONAGI_NOTIFY_SENDER"] == "reviewer-a"
        assert json.loads(proc.input) == {
            "schema_version": 1,
            "run_id": rid,
            "status": "completed",
            "reason_code": None,
            "label": "t1",
            "sender": "reviewer-a",
            "target": "reviewer-b",
            "cwd": str(run_dir),
            "output_dir": str(artifact_root),
            "correlation_id": None,
            "correlation": {
                "invocation_id": None,
                "session_id": None,
                "schedule_run_id": None,
                "run_id": None,
            },
            "resume_id": None,
        }


def test_an_operator_can_override_the_delivery_directory(monkeypatch, tmp_path):
    """The escape hatch for a deployment whose notifier wants to run elsewhere."""
    submit_dir = tmp_path / "seat"
    submit_dir.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    rid = _job_with(monkeypatch, tmp_path, submit_cwd=str(submit_dir))
    monkeypatch.setenv("LIONAGI_MCP_NOTIFY_CWD", str(elsewhere))

    captured: dict = {}
    monkeypatch.setattr(
        _notify_hook.subprocess,
        "Popen",
        lambda *_a, **kw: captured.update(kw) or _FakeCompleted(0),
    )

    command = json.dumps(["notify", "{run_id}"])
    assert _notify_hook.main(["--run-id", rid, "--status", "completed", "--command", command]) == 0
    assert captured["cwd"] == str(elsewhere)


def test_a_named_directory_that_is_gone_refuses_rather_than_signing_elsewhere(
    monkeypatch, tmp_path
):
    """A missing delivery directory is a recorded refusal, never a quiet fallback.

    Falling back to the inherited directory would deliver the notice under an
    identity nobody chose, and that is invisible afterwards: the notice arrives,
    it is just signed by the wrong seat.
    """
    rid = _job_with(monkeypatch, tmp_path, submit_cwd=str(tmp_path / "removed"))

    calls: list = []
    monkeypatch.setattr(_notify_hook.subprocess, "Popen", lambda *a, **k: calls.append((a, k)))

    command = json.dumps(["notify", "{run_id}"])
    assert _notify_hook.main(["--run-id", rid, "--status", "completed", "--command", command]) == 0
    assert calls == []  # nothing was spawned
    assert jobs._read_job(rid)["notify_delivery"] == {
        "attempted": False,
        "ok": False,
        "exit_code": None,
        "error": "delivery_cwd_is_not_a_directory",
        "command": "notify",
    }


def test_a_record_without_a_submit_directory_still_delivers(monkeypatch, tmp_path):
    """Records written before the field are not refusals — they inherit, as they always did."""
    rid = _job_with(monkeypatch, tmp_path, cwd=None)

    captured: dict = {}
    monkeypatch.setattr(
        _notify_hook.subprocess,
        "Popen",
        lambda *_a, **kw: captured.update(kw) or _FakeCompleted(0),
    )

    command = json.dumps(["notify", "{run_id}"])
    assert _notify_hook.main(["--run-id", rid, "--status", "completed", "--command", command]) == 0
    assert captured["cwd"] is None
    assert jobs._read_job(rid)["notify_delivery"]["ok"] is True


def test_a_server_with_no_working_directory_does_not_strand_the_submission(monkeypatch):
    """The record is built before the write that publishes it, so this cannot raise."""
    monkeypatch.setattr(jobs.os, "getcwd", lambda: (_ for _ in ()).throw(OSError("gone")))
    assert jobs._submit_cwd() is None


def test_an_anchor_the_submission_could_not_read_refuses_rather_than_inheriting(
    monkeypatch, tmp_path
):
    """Present-and-null is an unavailable anchor, not an unasked-for one.

    A record whose own submission tried to note where it came from and could not
    must not quietly deliver from wherever the caller happens to be. Left to
    inherit, every job submitted after the server lost its directory would go
    back to the old caller-dependent signing and say nothing about it.
    """
    rid = _job_with(monkeypatch, tmp_path, submit_cwd=None)

    calls: list = []
    monkeypatch.setattr(_notify_hook.subprocess, "Popen", lambda *a, **k: calls.append((a, k)))

    command = json.dumps(["notify", "{run_id}"])
    assert _notify_hook.main(["--run-id", rid, "--status", "completed", "--command", command]) == 0
    assert calls == []
    assert jobs._read_job(rid)["notify_delivery"]["error"] == "delivery_cwd_unavailable_at_submit"


def test_a_record_missing_the_key_entirely_still_inherits(monkeypatch, tmp_path):
    """The control for the test above.

    These two differ by whether the key is there at all, and nothing else. A
    reader that refused both would satisfy the previous test and fail this one.
    """
    rid = _job_with(monkeypatch, tmp_path)
    assert "submit_cwd" not in jobs._read_job(rid)

    captured: dict = {}
    monkeypatch.setattr(
        _notify_hook.subprocess,
        "Popen",
        lambda *_a, **kw: captured.update(kw) or _FakeCompleted(0),
    )

    command = json.dumps(["notify", "{run_id}"])
    assert _notify_hook.main(["--run-id", rid, "--status", "completed", "--command", command]) == 0
    assert captured["cwd"] is None
    assert jobs._read_job(rid)["notify_delivery"]["ok"] is True


def test_two_identity_problems_are_both_reported(monkeypatch, tmp_path):
    """One record says everything wrong with the delivery, not the first thing.

    Stopping at the first reason costs an operator a second failed run to learn
    the second one.
    """
    rid = _job_with(monkeypatch, tmp_path, submit_cwd=str(tmp_path / "removed"))

    monkeypatch.setattr(_notify_hook.subprocess, "Popen", lambda *a, **k: _FakeCompleted(0))

    command = json.dumps(["notify", "{sender}"])  # asks for a sender; none is given
    assert _notify_hook.main(["--run-id", rid, "--status", "completed", "--command", command]) == 0
    error = jobs._read_job(rid)["notify_delivery"]["error"]
    assert "delivery_cwd_is_not_a_directory" in error
    assert "delivery_command_needs_a_sender_and_none_was_given" in error
