# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Tests for `li stats accounts`: each account's usage windows as its provider last reported."""

from __future__ import annotations

import argparse
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest

import lionhub.agent.subscription_accounts as accounts
from lionagi.operations.run.run import _accumulate_result_meta
from lionagi.service.types.cli_session import CLISession
from lionhub.providers.anthropic.claude_code import ClaudeCodeRequest, stream_claude_code_cli
from lionhub.serve.cli import _account_usage
from lionhub.serve.cli._account_usage import (
    UTILIZATION_SCALE_UNKNOWN,
    account_usage,
    claude_reports,
    claude_usage,
    codex_usage,
)
from lionhub.serve.cli.machine import (
    REASON_MALFORMED,
    REASON_NOT_FOUND,
    REASON_UNREADABLE,
    MachineError,
)
from lionhub.serve.cli.stats import machine_result, run_stats

from .test_agent_subscription_account import _capture, _claude, _stored_branch

TOKEN = "tok-not-a-real-token-0123456789"

# The record shape a Codex rollout carries, as read from an installed codex: the 7-day
# window sits in `primary` and `secondary` is null.
CODEX_RECORD = {
    "timestamp": "2026-12-03T04:32:06.827Z",
    "ordinal": 209,
    "type": "event_msg",
    "payload": {
        "type": "token_count",
        "rate_limits": {
            "limit_id": "codex",
            "limit_name": None,
            "primary": {"used_percent": 0.0, "window_minutes": 10080, "resets_at": 1796876079},
            "secondary": None,
            "credits": {"has_credits": False, "unlimited": False, "balance": "0"},
            "individual_limit": None,
            "spend_control_reached": None,
            "plan_type": "pro",
            "rate_limit_reached_type": None,
        },
    },
}

# The report a Claude Code stream carries, as read from `claude -p --output-format stream-json`.
CLAUDE_INFO = {
    "status": "allowed",
    "resetsAt": 1796493600,
    "rateLimitType": "seven_day",
    "overageStatus": "rejected",
    "overageDisabledReason": "org_level_disabled",
    "isUsingOverage": False,
    "unifiedWindows": {
        "seven_day": {"utilization": 0, "resetsAt": 1796493600, "status": "allowed"}
    },
}


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).isoformat()


def _codex_record(**limits) -> dict:
    record = json.loads(json.dumps(CODEX_RECORD))
    record["payload"]["rate_limits"].update(limits)
    return record


def _rollout(home: Path, name: str, records: list, *, mtime: float | None = None) -> Path:
    path = home / "sessions" / "2026" / "12" / f"rollout-{name}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [r if isinstance(r, str) else json.dumps(r) for r in records]
    path.write_text("\n".join(lines) + "\n")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def _run(root: Path, run_id: str, manifest: dict, *, mtime: float | None = None) -> Path:
    run_dir = root / run_id
    run_dir.mkdir(parents=True)
    (run_dir / "run.json").write_text(json.dumps(manifest))
    if mtime is not None:
        os.utime(run_dir, (mtime, mtime))
    return run_dir


def _report(observed_at: str, info: dict | None = None) -> dict:
    return {"observed_at": observed_at, "info": CLAUDE_INFO if info is None else info}


# ── Codex: the newest token_count record in the account's rollouts ───────────


def test_codex_windows_are_named_by_their_length_not_their_slot(tmp_path):
    _rollout(tmp_path, "a", [CODEX_RECORD])
    usage = codex_usage(tmp_path)
    assert usage["available"] is True
    assert usage["value"] == {
        "source": "codex_rollout",
        "observed_at": "2026-12-03T04:32:06.827Z",
        "plan_type": "pro",
        "limit_id": "codex",
        "rate_limit_reached_type": None,
        "windows": [{"window_minutes": 10080, "used_percent": 0.0, "resets_at": _iso(1796876079)}],
    }


def test_codex_windows_come_shortest_first_whichever_slot_holds_them(tmp_path):
    record = _codex_record(
        primary={"used_percent": 40.0, "window_minutes": 10080, "resets_at": 1796876079},
        secondary={"used_percent": 12.5, "window_minutes": 300, "resets_at": None},
    )
    _rollout(tmp_path, "a", [record])
    windows = codex_usage(tmp_path)["value"]["windows"]
    assert [(w["window_minutes"], w["used_percent"]) for w in windows] == [
        (300, 12.5),
        (10080, 40.0),
    ]
    assert windows[0]["resets_at"] is None


def test_codex_takes_the_last_record_of_the_newest_rollout(tmp_path):
    old = _codex_record(primary={"used_percent": 90.0, "window_minutes": 10080})
    early = _codex_record(primary={"used_percent": 5.0, "window_minutes": 10080})
    late = _codex_record(primary={"used_percent": 7.0, "window_minutes": 10080})
    _rollout(tmp_path, "old", [old], mtime=1_000)
    _rollout(
        tmp_path, "new", [early, {"type": "event_msg", "payload": {"type": "x"}}, late], mtime=2_000
    )
    assert codex_usage(tmp_path)["value"]["windows"][0]["used_percent"] == 7.0


def test_codex_reads_an_older_rollout_when_the_newest_has_no_record(tmp_path):
    _rollout(tmp_path, "old", [CODEX_RECORD], mtime=1_000)
    _rollout(
        tmp_path, "new", [{"type": "event_msg", "payload": {"type": "agent_message"}}], mtime=2_000
    )
    assert codex_usage(tmp_path)["available"] is True


def test_codex_skips_a_line_that_is_not_json_and_a_count_without_limits(tmp_path):
    no_limits = {"type": "event_msg", "payload": {"type": "token_count", "rate_limits": None}}
    _rollout(tmp_path, "a", [CODEX_RECORD, no_limits, '{"token_count": broken'])
    assert codex_usage(tmp_path)["value"]["observed_at"] == CODEX_RECORD["timestamp"]


def test_codex_reads_the_tail_and_drops_the_line_it_began_inside(tmp_path, monkeypatch):
    monkeypatch.setattr(_account_usage, "CODEX_TAIL_BYTES", 2_000)
    padding = {"type": "event_msg", "payload": {"type": "agent_message", "text": "x" * 5_000}}
    _rollout(tmp_path, "a", [CODEX_RECORD, padding, CODEX_RECORD])
    assert codex_usage(tmp_path)["available"] is True
    # The only record lies before the tail: nothing is read from it.
    _rollout(tmp_path, "a", [CODEX_RECORD, padding])
    assert codex_usage(tmp_path)["reason_code"] == REASON_NOT_FOUND


@pytest.mark.parametrize("ending", [b"\n", b"\r\n"], ids=["lf", "crlf"])
@pytest.mark.parametrize(
    ("offset", "earlier"),
    [(-1, False), (0, False), (1, False), (0, True)],
    ids=["partial", "exact", "preceding-lf", "two-reports"],
)
def test_codex_usage_at_the_start_of_the_rollout_tail(
    tmp_path, monkeypatch, ending, offset, earlier
):
    # Starting one byte inside this line leaves valid JSON but only part of the line.
    latest = _codex_record(primary={"used_percent": 7.0, "window_minutes": 10080})
    tail = b" " + json.dumps(latest).encode() + ending
    if earlier:
        old = _codex_record(primary={"used_percent": 90.0, "window_minutes": 10080})
        tail = json.dumps(old).encode() + ending + tail
    path = tmp_path / "sessions" / "rollout-test.jsonl"
    path.parent.mkdir()
    path.write_bytes(b"{}" + ending + tail)
    monkeypatch.setattr(_account_usage, "CODEX_TAIL_BYTES", len(tail) + offset)

    usage = codex_usage(tmp_path)
    if offset < 0:
        assert usage["available"] is False
        assert usage["reason_code"] == REASON_NOT_FOUND
    else:
        assert usage["available"] is True
        assert usage["value"]["windows"][0]["used_percent"] == 7.0


def test_codex_without_a_rollout_or_a_record_is_not_found(tmp_path):
    usage = codex_usage(tmp_path)
    assert (usage["available"], usage["reason_code"]) == (False, REASON_NOT_FOUND)
    _rollout(tmp_path, "a", [{"type": "session_meta"}])
    usage = codex_usage(tmp_path)
    assert usage["reason_code"] == REASON_NOT_FOUND
    assert "token_count" in usage["detail"]


@pytest.mark.parametrize(
    "limits",
    [
        {"primary": {"used_percent": "3", "window_minutes": 300}},
        {"primary": {"used_percent": 3.0}},
        {"primary": {"used_percent": True, "window_minutes": 300}},
        {"secondary": [300, 3.0]},
    ],
    ids=["text-percent", "no-length", "bool-percent", "list-window"],
)
def test_codex_window_in_an_unknown_shape_is_malformed_not_skipped(tmp_path, limits):
    _rollout(tmp_path, "a", [_codex_record(**limits)])
    usage = codex_usage(tmp_path)
    assert (usage["available"], usage["reason_code"]) == (False, REASON_MALFORMED)


def test_codex_rollout_that_cannot_be_opened_is_unreadable(tmp_path):
    (tmp_path / "sessions" / "rollout-dir.jsonl").mkdir(parents=True)
    usage = codex_usage(tmp_path)
    assert (usage["available"], usage["reason_code"]) == (False, REASON_UNREADABLE)


def test_codex_figure_names_no_path(tmp_path):
    for usage in (codex_usage(tmp_path / "absent"), codex_usage(tmp_path)):
        assert str(tmp_path) not in json.dumps(usage)
    _rollout(tmp_path, "a", [CODEX_RECORD])
    assert str(tmp_path) not in json.dumps(codex_usage(tmp_path))


# ── Claude Code: the report a run recorded ───────────────────────────────────


def test_claude_reports_keep_the_newest_observed_report_per_account(tmp_path):
    _run(tmp_path, "r1", {**_claude("alpha"), "rate_limit": _report("2026-12-03T08:00:00+00:00")})
    _run(tmp_path, "r2", {**_claude("alpha"), "rate_limit": _report("2026-12-03T09:00:00+00:00")})
    _run(tmp_path, "r3", {**_claude("beta"), "rate_limit": _report("2026-12-03T10:00:00+00:00")})
    _run(tmp_path, "r4", {**_claude("alpha")})
    _run(
        tmp_path,
        "r5",
        {"account": "alpha", "account_provider": "codex", "rate_limit": _report("2027")},
    )
    _run(tmp_path, "r6", {**_claude("alpha"), "rate_limit": {"info": CLAUDE_INFO}})
    (tmp_path / "r7").mkdir()
    (tmp_path / "r7" / "run.json").write_text("{not json")
    found, scanned = claude_reports(["alpha"], runs_root=tmp_path)
    assert scanned == 7
    assert set(found) == {"alpha"}
    assert found["alpha"]["run_id"] == "r2"


def test_claude_reports_read_only_the_newest_runs(tmp_path):
    _run(
        tmp_path,
        "old",
        {**_claude("alpha"), "rate_limit": _report("2026-12-03T09:00:00+00:00")},
        mtime=1_000,
    )
    _run(tmp_path, "new", {**_claude("beta")}, mtime=2_000)
    found, scanned = claude_reports(["alpha"], runs_root=tmp_path, limit=1)
    assert (found, scanned) == ({}, 1)
    assert claude_reports(["alpha"], runs_root=tmp_path / "absent") == ({}, 0)


def test_claude_usage_shows_each_window_and_says_its_scale_is_unknown():
    usage = claude_usage({"run_id": "r2", "report": _report("2026-12-03T08:01:48+00:00")}, 3)
    assert usage["available"] is True
    assert usage["value"] == {
        "source": "run_record",
        "run_id": "r2",
        "observed_at": "2026-12-03T08:01:48+00:00",
        "status": "allowed",
        "rate_limit_type": "seven_day",
        "resets_at": _iso(1796493600),
        "overage_status": "rejected",
        "is_using_overage": False,
        "windows": [
            {
                "name": "seven_day",
                "utilization": 0,
                "utilization_scale": UTILIZATION_SCALE_UNKNOWN,
                "resets_at": _iso(1796493600),
                "status": "allowed",
            }
        ],
    }


def test_claude_window_names_are_an_open_set():
    info = {"unifiedWindows": {"seven_day": {"utilization": 0.5}, "five_hour": {}, "opus_week": {}}}
    usage = claude_usage({"run_id": "r", "report": _report("2026-12-03T08:00:00+00:00", info)}, 1)
    assert [w["name"] for w in usage["value"]["windows"]] == ["five_hour", "opus_week", "seven_day"]
    assert usage["value"]["windows"][0]["utilization"] is None


def test_claude_without_a_report_is_not_found_and_names_the_runs_read():
    usage = claude_usage(None, 42)
    assert (usage["available"], usage["reason_code"]) == (False, REASON_NOT_FOUND)
    assert "42" in usage["detail"]


@pytest.mark.parametrize(
    "info",
    [
        "allowed",
        {"unifiedWindows": ["seven_day"]},
        {"unifiedWindows": {"seven_day": "allowed"}},
        {"unifiedWindows": {"seven_day": {"utilization": "64%"}}},
    ],
    ids=["text-info", "list-windows", "text-window", "text-utilization"],
)
def test_claude_report_in_an_unknown_shape_is_malformed(info):
    usage = claude_usage({"run_id": "r", "report": _report("2026-12-03T08:00:00+00:00", info)}, 1)
    assert (usage["available"], usage["reason_code"]) == (False, REASON_MALFORMED)


# ── the stream records the report, and the run carries it ────────────────────


async def _stream(events: list[dict]) -> tuple[list, CLISession]:
    async def fake_events(_request):
        for event in events:
            yield event

    chunks, session = [], None
    with patch(
        "lionhub.providers.anthropic.claude_code.stream_cc_cli_events", side_effect=fake_events
    ):
        async for item in stream_claude_code_cli(ClaudeCodeRequest(prompt="test")):
            if isinstance(item, CLISession):
                session = item
            else:
                chunks.append(item)
    return chunks, session


def _events(*reports: dict) -> list[dict]:
    return [
        {"type": "system", "subtype": "init", "session_id": "s", "model": "m"},
        *({"type": "rate_limit_event", "rate_limit_info": info} for info in reports),
        {"type": "assistant", "message": {"id": "m1", "content": [{"type": "text", "text": "hi"}]}},
        {"type": "result", "result": "hi", "usage": {"input_tokens": 1, "output_tokens": 1}},
        {"type": "done"},
    ]


@pytest.mark.asyncio
async def test_the_stream_report_rides_the_result_metadata():
    newer = {**CLAUDE_INFO, "status": "allowed_warning"}
    before = datetime.now(UTC)
    chunks, session = await _stream(_events(CLAUDE_INFO, newer))
    (result,) = [c for c in chunks if c.type == "result"]
    report = result.metadata["rate_limit"]
    assert report["info"] == newer
    assert datetime.fromisoformat(report["observed_at"]) >= before
    assert session.rate_limit == report
    # The run's accumulator keeps the report as given.
    accumulated: dict = {}
    _accumulate_result_meta(accumulated, result.metadata)
    assert accumulated["rate_limit"] == report


@pytest.mark.asyncio
async def test_a_stream_without_a_report_adds_none():
    chunks, session = await _stream(_events())
    (result,) = [c for c in chunks if c.type == "result"]
    assert "rate_limit" not in result.metadata
    assert session.rate_limit is None
    chunks, session = await _stream(_events("allowed"))
    assert session.rate_limit is None


async def _reply(branch, report: dict | None):
    reply = await branch.msgs.a_add_message(assistant_response="ok")
    if report is not None:
        reply.metadata["model_response"] = {"usage": {}, "rate_limit": report}
    return reply


@pytest.mark.asyncio
async def test_the_newest_report_of_this_run_is_taken():
    from lionagi import Branch
    from lionhub.serve.cli.agent import _newest_rate_limit

    branch = Branch()
    earlier = _report("2026-12-03T07:00:00+00:00")
    newest = _report("2026-12-03T09:00:00+00:00")
    middle = _report("2026-12-03T08:00:00+00:00")
    for report in (earlier, newest, None, middle, {"observed_at": "not a time"}):
        await _reply(branch, report)
    started = datetime.fromisoformat("2026-12-03T07:30:00+00:00").timestamp()
    assert _newest_rate_limit(branch, started) == newest
    # A report from before the run started belongs to an earlier run of the branch.
    late_start = datetime.fromisoformat("2026-12-03T10:00:00+00:00").timestamp()
    assert _newest_rate_limit(branch, late_start) is None


@pytest.mark.asyncio
async def test_a_streamed_report_reaches_the_reply_the_run_record_reads():
    """The whole path from the stream: run() stamps the result chunk's metadata on the reply,
    and the run record's reader finds the report there."""
    import types
    from unittest.mock import AsyncMock

    from lionagi import Branch
    from lionagi.operations.run.run import RunParam, run
    from lionagi.service.imodel import iModel
    from lionhub.serve.cli.agent import _newest_rate_limit

    started = datetime.now(UTC).timestamp()
    chunks, _session = await _stream(_events(CLAUDE_INFO))
    model = iModel(provider="anthropic", model="claude-3-5-sonnet-20241022", api_key="test_key")
    model.endpoint = types.SimpleNamespace(
        is_cli=True, session_id=None, to_dict=lambda: {"type": "fake_cli"}
    )
    model.streaming_process_func = None

    async def create_event(**kw):
        return object()

    async def stream(api_call=None):
        for chunk in chunks:
            yield chunk

    model.create_event = create_event
    model.executor = types.SimpleNamespace(append=AsyncMock(), config={})
    model.stream = stream
    branch = Branch()
    branch.chat_model = model

    async for _ in run(branch, "hi", RunParam()):
        pass

    report = _newest_rate_limit(branch, started)
    assert report is not None
    assert report["info"] == CLAUDE_INFO


@pytest.fixture
def logins(tmp_path, monkeypatch):
    directory = tmp_path / "logins"
    directory.mkdir()
    monkeypatch.setenv(accounts.LOGINS_DIR_ENV, str(directory))
    (directory / "claude-alpha").write_text(TOKEN)
    return directory


@pytest.mark.asyncio
@pytest.mark.parametrize("reported", [True, False], ids=["reported", "not-reported"])
async def test_a_run_records_the_report_its_stream_gave_and_not_an_earlier_runs(
    monkeypatch, tmp_path, logins, reported
):
    import lionhub.serve.cli.agent as agent_mod
    from lionagi import Branch
    from lionhub.serve.cli.agent import _run_agent

    stale = _report("2020-01-01T00:00:00+00:00")
    branch_id, path = _stored_branch(
        tmp_path, _claude("alpha"), provider="claude_code", model="sonnet"
    )
    stored = Branch.from_dict(json.loads(path.read_text()))
    await _reply(stored, stale)
    path.write_text(json.dumps(stored.to_dict()))
    monkeypatch.setattr(agent_mod, "find_branch", lambda bid: ("run-x", path))
    seen = _capture(monkeypatch, tmp_path)
    fresh = {"observed_at": None, "info": CLAUDE_INFO}
    earlier_reports: list = []

    async def fake_operate(self, instruction=None, **kw):
        earlier_reports.extend(
            m.metadata.get("model_response", {}).get("rate_limit") for m in self.msgs.messages
        )
        if reported:
            fresh["observed_at"] = datetime.now(UTC).isoformat()
            await _reply(self, fresh)
        return "ok"

    monkeypatch.setattr(Branch, "operate", fake_operate)
    await _run_agent(None, "continue", resume=branch_id)

    # The branch did carry the earlier run's report into this run.
    assert stale in earlier_reports
    final = json.loads(seen["manifest"][-1])
    assert final["account"] == "alpha"
    if reported:
        assert final["rate_limit"] == fresh
    else:
        assert "rate_limit" not in final


# ── the view ─────────────────────────────────────────────────────────────────


@pytest.fixture
def declared(tmp_path, logins, monkeypatch):
    """One Claude Code account with a recorded run, one Codex account, one gone."""
    home = tmp_path / "codex-home"
    _rollout(home, "a", [CODEX_RECORD])
    (logins / "accounts.toml").write_text(
        f'[codex.cx]\nhome = "{home}"\n\n[codex.gone]\nhome = "{tmp_path / "no-such-home"}"\n'
    )
    runs = tmp_path / "runs"
    _run(runs, "r1", {**_claude("alpha"), "rate_limit": _report("2026-12-03T08:01:48+00:00")})
    monkeypatch.setattr("lionagi._paths.RUNS_ROOT", runs)
    return {"home": home, "runs": runs, "logins": logins}


def test_the_view_has_a_row_per_resolved_account_and_names_the_rest(declared):
    view = account_usage()
    rows = view["accounts"]["value"]
    assert [(r["name"], r["provider"]) for r in rows] == [("alpha", "claude_code"), ("cx", "codex")]
    assert all(r["usage"]["available"] for r in rows)
    assert rows[0]["usage"]["value"]["run_id"] == "r1"
    assert rows[1]["usage"]["value"]["windows"][0]["window_minutes"] == 10080
    assert view["unresolved"] == [{"provider": "codex", "name": "gone"}]
    assert (view["runs_scanned"], view["run_scan_limit"]) == (1, _account_usage.RUN_SCAN_LIMIT)
    text = json.dumps(view)
    for path in declared.values():
        assert str(path) not in text
    assert TOKEN not in text


def test_run_records_that_cannot_be_listed_leave_claude_accounts_unreadable(
    declared, tmp_path, monkeypatch
):
    not_a_directory = tmp_path / "runs-file"
    not_a_directory.write_text("")
    monkeypatch.setattr("lionagi._paths.RUNS_ROOT", not_a_directory)
    rows = {r["name"]: r["usage"] for r in account_usage()["accounts"]["value"]}
    assert (rows["alpha"]["available"], rows["alpha"]["reason_code"]) == (False, REASON_UNREADABLE)
    assert rows["cx"]["available"] is True


def test_accounts_that_cannot_be_read_are_an_answer_with_a_reason(monkeypatch, capsys):
    monkeypatch.setenv(accounts.LOGINS_DIR_ENV, "relative/logins")
    view = account_usage()
    assert (view["accounts"]["available"], view["accounts"]["reason_code"]) == (
        False,
        REASON_UNREADABLE,
    )
    assert run_stats(argparse.Namespace(stats_command="accounts", json=False)) == 1
    assert "accounts unavailable (unreadable)" in capsys.readouterr().out


def test_the_printout_names_each_account_and_window(declared, capsys):
    assert run_stats(argparse.Namespace(stats_command="accounts", json=False)) == 0
    out = capsys.readouterr().out
    assert "alpha (claude_code)" in out
    assert "seven_day: utilization 0 (scale unknown)" in out
    assert "cx (codex)" in out
    assert "7-day window: 0% used" in out
    assert "declared but not resolved: gone (codex)" in out


def test_json_prints_the_same_object_the_machine_channel_returns(declared, capsys):
    assert run_stats(argparse.Namespace(stats_command="accounts", json=True)) == 0
    printed = json.loads(capsys.readouterr().out)
    answered = machine_result(["accounts"])
    printed.pop("read_at"), answered.pop("read_at")
    assert printed == answered


def test_the_machine_channel_refuses_an_argument_rather_than_ignoring_it():
    with pytest.raises(MachineError) as caught:
        machine_result(["accounts", "--since", "1h"])
    assert caught.value.kind == "invalid_input"
