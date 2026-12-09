# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""`li stats accounts` reads a Claude Code account's usage from a ledger the operator names."""

from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime, timedelta

import pytest

import lionhub.agent.subscription_accounts as accounts
from lionhub.serve.cli._account_usage import USAGE_LEDGER_ENV, account_usage
from lionhub.serve.cli.machine import (
    REASON_MALFORMED,
    REASON_NOT_FOUND,
    REASON_UNREADABLE,
    MachineError,
)
from lionhub.serve.cli.stats import machine_result, run_stats

from .test_account_usage import TOKEN, _report, _run
from .test_agent_subscription_account import _claude

RUN_OBSERVED = "2026-12-03T08:00:00+00:00"


def _ledger_doc(observed_at, **extra):
    doc = {
        "observed_at": observed_at,
        "writer": "usage-poller",
        "windows": [{"name": "five_hour", "used_share": 0.62, "resets_at": "2026-12-06T12:00:00Z"}],
    }
    doc.update(extra)
    return doc


@pytest.fixture
def env(tmp_path, monkeypatch):
    """One Claude Code account, alpha, with no run record yet and an empty ledger."""
    logins = tmp_path / "logins"
    logins.mkdir()
    (logins / "claude-alpha").write_text(TOKEN)
    monkeypatch.setenv(accounts.LOGINS_DIR_ENV, str(logins))
    runs = tmp_path / "runs"
    runs.mkdir()
    monkeypatch.setattr("lionagi._paths.RUNS_ROOT", runs)
    ledger = tmp_path / "ledger"
    ledger.mkdir()
    monkeypatch.setenv(USAGE_LEDGER_ENV, str(ledger))
    return {"runs": runs, "ledger": ledger, "tmp": tmp_path, "logins": logins}


def _record_run(env):
    _run(env["runs"], "r1", {**_claude("alpha"), "rate_limit": _report(RUN_OBSERVED)})


def _write(env, document, name="alpha"):
    path = env["ledger"] / f"{name}.json"
    path.write_text(document if isinstance(document, str) else json.dumps(document))
    return path


def _row(view=None):
    view = account_usage() if view is None else view
    (row,) = view["accounts"]["value"]
    return row


# ── which figure a row shows ─────────────────────────────────────────────────


def test_without_a_ledger_directory_the_view_reads_only_run_records(env, monkeypatch):
    monkeypatch.delenv(USAGE_LEDGER_ENV)
    _record_run(env)
    _write(env, _ledger_doc("2026-12-09T00:00:00Z"))
    view = account_usage()
    row = _row(view)
    assert row["usage"]["value"]["source"] == "run_record"
    assert "ledger" not in row
    assert view["usage_ledger_from"] is None


def test_a_ledger_report_newer_than_the_run_record_is_shown_with_its_writer_and_age(env):
    _record_run(env)
    observed = datetime.now(UTC) - timedelta(minutes=5)
    _write(env, _ledger_doc(observed.isoformat()))
    view = account_usage()
    usage = _row(view)["usage"]
    assert usage["available"] is True
    value = usage["value"]
    assert value["source"] == "usage_ledger"
    assert value["writer"] == "usage-poller"
    assert value["observed_at"] == observed.isoformat()
    assert 299 <= value["age_seconds"] <= 360
    assert value["windows"] == [
        {"name": "five_hour", "used_share": 0.62, "resets_at": "2026-12-06T12:00:00+00:00"}
    ]
    assert view["usage_ledger_from"] == "environment"


def test_a_run_record_newer_than_the_ledger_report_is_shown(env):
    _record_run(env)
    _write(env, _ledger_doc("2026-12-03T07:59:59+00:00"))
    row = _row()
    assert row["usage"]["value"]["source"] == "run_record"
    assert row["usage"]["value"]["run_id"] == "r1"
    assert "ledger" not in row


def test_on_a_tie_the_ledger_report_is_shown(env):
    # 03:00 at -05:00 is the run record's 08:00 UTC to the second.
    _record_run(env)
    _write(env, _ledger_doc("2026-12-03T03:00:00-05:00"))
    value = _row()["usage"]["value"]
    assert value["source"] == "usage_ledger"
    assert value["observed_at"] == RUN_OBSERVED


def test_the_two_reports_are_compared_as_instants_not_as_text(env):
    # 03:30 at -05:00 is 08:30 UTC, after the run record's 08:00 UTC, though its text sorts first.
    _record_run(env)
    _write(env, _ledger_doc("2026-12-03T03:30:00-05:00"))
    value = _row()["usage"]["value"]
    assert value["source"] == "usage_ledger"
    assert value["observed_at"] == "2026-12-03T08:30:00+00:00"


def test_a_ledger_report_alone_is_shown(env):
    _write(env, _ledger_doc("2026-12-06T09:00:00Z"))
    assert _row()["usage"]["value"]["source"] == "usage_ledger"


def test_the_option_names_the_directory_ahead_of_the_environment(env):
    other = env["tmp"] / "other-ledger"
    other.mkdir()
    (other / "alpha.json").write_text(json.dumps(_ledger_doc("2026-12-06T09:00:00Z")))
    view = account_usage(usage_ledger=other)
    assert _row(view)["usage"]["value"]["source"] == "usage_ledger"
    assert view["usage_ledger_from"] == "option"
    # The environment's directory holds no file for alpha.
    assert _row()["usage"]["reason_code"] == REASON_NOT_FOUND


def test_with_neither_report_the_row_names_both_absences(env):
    usage = _row()["usage"]
    assert (usage["available"], usage["reason_code"]) == (False, REASON_NOT_FOUND)
    assert "no run on this account recorded a rate-limit report" in usage["detail"]
    assert "the usage ledger has no file for this account" in usage["detail"]


# ── a ledger file that cannot be used is never zero use ──────────────────────


_MALFORMED = [
    pytest.param([], "the file is not a JSON object", id="not-an-object"),
    pytest.param(
        _ledger_doc("2026-12-06T09:00:00"),
        "observed_at is not an ISO 8601 time with a zone",
        id="observed-without-zone",
    ),
    pytest.param(
        _ledger_doc("2026-12-06T09:00:00Z", writer=" "),
        "writer is not a non-empty string",
        id="blank-writer",
    ),
    pytest.param(
        _ledger_doc("2026-12-06T09:00:00Z", windows={"five_hour": 0.5}),
        "windows is not a list",
        id="windows-not-a-list",
    ),
    pytest.param(
        _ledger_doc("2026-12-06T09:00:00Z", windows=[{"name": "", "used_share": 0.1}]),
        "window 0: name is not a non-empty string",
        id="window-without-name",
    ),
    pytest.param(
        _ledger_doc("2026-12-06T09:00:00Z", windows=[{"name": "w", "used_share": 62}]),
        "window 'w': used_share is not a number from 0 to 1",
        id="percent-not-share",
    ),
    pytest.param(
        _ledger_doc("2026-12-06T09:00:00Z", windows=[{"name": "w", "used_share": True}]),
        "window 'w': used_share is not a number from 0 to 1",
        id="bool-share",
    ),
    pytest.param(
        _ledger_doc("2026-12-06T09:00:00Z", windows=[{"name": "w", "used_share": "0.5"}]),
        "window 'w': used_share is not a number from 0 to 1",
        id="string-share",
    ),
    pytest.param(
        '{"observed_at": "2026-12-06T09:00:00Z", "writer": "p", '
        '"windows": [{"name": "w", "used_share": NaN}]}',
        "window 'w': used_share is not a number from 0 to 1",
        id="nan-share",
    ),
    pytest.param(
        _ledger_doc(
            "2026-12-06T09:00:00Z",
            windows=[{"name": "w", "used_share": 0.5, "resets_at": "2026-12-06T12:00:00"}],
        ),
        "window 'w': resets_at is not an ISO 8601 time with a zone",
        id="resets-without-zone",
    ),
    pytest.param(
        '{"observed_at": "2026-12-06T09:00:00Z", "writer": "p", '
        '"windows": [{"name": "w", "used_share": 1' + "0" * 400 + "}]}",
        "window 'w': used_share is not a number from 0 to 1",
        id="share-too-large-for-a-float",
    ),
    pytest.param(
        '{"observed_at": "2026-12-06T09:00:00Z", "writer": "p", '
        '"windows": [{"name": "w", "used_share": Infinity}]}',
        "window 'w': used_share is not a number from 0 to 1",
        id="infinite-share",
    ),
    pytest.param(
        _ledger_doc("2026-12-06T09:00:00Z", writer="poller\x1b[2J"),
        "writer is not a non-empty string of printable characters",
        id="writer-with-an-escape",
    ),
    pytest.param(
        _ledger_doc("2026-12-06T09:00:00Z", windows=[{"name": "five\nhour", "used_share": 0.1}]),
        "window 0: name is not a non-empty string of printable characters",
        id="name-with-a-newline",
    ),
    pytest.param("{not json", "is not JSON", id="not-json"),
    pytest.param(b"\xff\xfe", "is not JSON", id="not-utf8"),
]


@pytest.mark.parametrize(("document", "problem"), _MALFORMED)
def test_a_malformed_ledger_file_reads_malformed_with_what_is_wrong(env, document, problem):
    if isinstance(document, bytes):
        (env["ledger"] / "alpha.json").write_bytes(document)
    else:
        _write(env, document)
    usage = _row()["usage"]
    assert (usage["available"], usage["reason_code"]) == (False, REASON_MALFORMED)
    assert problem in usage["detail"]


def test_a_report_dated_ahead_of_the_clock_reads_malformed(env):
    _record_run(env)
    _write(env, _ledger_doc((datetime.now(UTC) + timedelta(minutes=10)).isoformat()))
    row = _row()
    assert row["usage"]["value"]["source"] == "run_record"
    assert row["ledger"]["reason_code"] == REASON_MALFORMED
    assert "observed_at is more than 5 minutes ahead of this clock" in row["ledger"]["detail"]


def test_a_report_within_five_minutes_ahead_of_the_clock_is_read(env):
    _record_run(env)
    _write(env, _ledger_doc((datetime.now(UTC) + timedelta(minutes=2)).isoformat()))
    assert _row()["usage"]["value"]["source"] == "usage_ledger"


def test_a_malformed_ledger_file_stays_visible_beside_an_available_run_record(env):
    _record_run(env)
    _write(env, _ledger_doc("2026-12-09T00:00:00Z", writer=""))
    row = _row()
    assert row["usage"]["value"]["source"] == "run_record"
    assert (row["ledger"]["available"], row["ledger"]["reason_code"]) == (
        False,
        REASON_MALFORMED,
    )


def test_a_missing_ledger_file_beside_a_run_record_adds_nothing(env):
    _record_run(env)
    row = _row()
    assert row["usage"]["value"]["source"] == "run_record"
    assert "ledger" not in row


def test_a_ledger_file_over_1_mib_reads_malformed_without_being_parsed(env):
    # Valid JSON with trailing space: only the size bound refuses it.
    _write(env, json.dumps(_ledger_doc("2026-12-06T09:00:00Z")) + " " * (1 << 20))
    usage = _row()["usage"]
    assert (usage["available"], usage["reason_code"]) == (False, REASON_MALFORMED)
    assert "larger than 1 MiB" in usage["detail"]


def test_a_ledger_file_that_cannot_be_read_reads_unreadable(env):
    (env["ledger"] / "alpha.json").mkdir()
    usage = _row()["usage"]
    assert (usage["available"], usage["reason_code"]) == (False, REASON_UNREADABLE)


def test_a_ledger_directory_that_is_not_there_reads_unreadable(env, monkeypatch):
    monkeypatch.setenv(USAGE_LEDGER_ENV, str(env["tmp"] / "no-such-ledger"))
    _record_run(env)
    row = _row()
    assert row["usage"]["value"]["source"] == "run_record"
    assert row["ledger"]["reason_code"] == REASON_UNREADABLE
    assert "the usage ledger directory" in row["ledger"]["detail"]


def test_a_ledger_file_that_links_outside_the_directory_is_not_read(env):
    outside = env["tmp"] / "elsewhere.json"
    outside.write_text(json.dumps(_ledger_doc("2026-12-06T09:00:00Z")))
    (env["ledger"] / "alpha.json").symlink_to(outside)
    usage = _row()["usage"]
    assert (usage["available"], usage["reason_code"]) == (False, REASON_UNREADABLE)
    assert "resolves outside the ledger directory" in usage["detail"]


def test_a_link_loop_reads_unreadable_without_naming_the_path(env):
    loop = env["ledger"] / "alpha.json"
    loop.symlink_to(loop)
    usage = _row()["usage"]
    assert (usage["available"], usage["reason_code"]) == (False, REASON_UNREADABLE)
    assert str(env["ledger"]) not in usage["detail"]


# ── what the view prints and returns ─────────────────────────────────────────


_MARK = "ledger-dir-that-must-never-print"


def test_no_row_names_where_the_ledger_is(env, monkeypatch, capsys):
    ledger = env["tmp"] / _MARK
    ledger.mkdir()
    monkeypatch.setenv(USAGE_LEDGER_ENV, str(ledger))
    for name in ("beta", "gamma", "delta"):
        (env["logins"] / f"claude-{name}").write_text(TOKEN)
    (ledger / "alpha.json").write_text("{not json")
    (ledger / "beta.json").mkdir()
    outside = env["tmp"] / "elsewhere.json"
    outside.write_text(json.dumps(_ledger_doc("2026-12-06T09:00:00Z")))
    (ledger / "gamma.json").symlink_to(outside)
    (ledger / "delta.json").write_text(json.dumps(_ledger_doc("2026-12-06T09:00:00Z")))
    view = account_usage()
    answers = {
        row["name"]: (row["usage"]["available"], row["usage"].get("reason_code"))
        for row in view["accounts"]["value"]
    }
    assert answers == {
        "alpha": (False, REASON_MALFORMED),
        "beta": (False, REASON_UNREADABLE),
        "gamma": (False, REASON_UNREADABLE),
        "delta": (True, None),
    }
    assert _MARK not in json.dumps(view)
    assert _MARK not in json.dumps(machine_result(["accounts"]))
    for as_json in (False, True):
        assert run_stats(argparse.Namespace(stats_command="accounts", json=as_json)) == 0
        printed = capsys.readouterr()
        assert _MARK not in printed.out + printed.err
    # A directory that is not there is named by its reason alone, too.
    absent = argparse.Namespace(
        stats_command="accounts", json=False, usage_ledger=str(env["tmp"] / f"{_MARK}-absent")
    )
    assert run_stats(absent) == 0
    printed = capsys.readouterr()
    assert "unavailable (unreadable): the usage ledger directory: " in printed.out
    assert _MARK not in printed.out + printed.err


def test_the_printout_names_the_ledger_its_writer_and_the_age(env, capsys):
    observed = datetime.now(UTC) - timedelta(hours=2)
    _write(env, _ledger_doc(observed.isoformat()))
    args = argparse.Namespace(stats_command="accounts", json=False, usage_ledger=None)
    assert run_stats(args) == 0
    out = capsys.readouterr().out
    assert "alpha (claude_code)" in out
    assert "h ago)" in out
    assert "from the usage ledger, written by usage-poller" in out
    assert "five_hour: 62% used, resets 2026-12-06T12:00:00+00:00" in out


def test_the_printout_shows_a_ledger_problem_beside_the_run_record(env, capsys):
    _record_run(env)
    _write(env, "{not json")
    assert run_stats(argparse.Namespace(stats_command="accounts", json=False)) == 0
    out = capsys.readouterr().out
    assert "from run r1" in out
    assert "usage ledger unavailable (malformed)" in out


def test_the_machine_channel_reads_the_environment_and_takes_no_directory(env):
    _write(env, _ledger_doc("2026-12-06T09:00:00Z"))
    answered = machine_result(["accounts"])
    assert _row(answered)["usage"]["value"]["source"] == "usage_ledger"
    with pytest.raises(MachineError) as caught:
        machine_result(["accounts", "--usage-ledger", str(env["ledger"])])
    assert caught.value.kind == "invalid_input"


def test_the_mcp_schema_offers_no_ledger_directory():
    from lionhub.serve.mcp.projection import build_parser_for, project_parser

    parser = build_parser_for("stats accounts")
    # The command line takes the option; the MCP schema leaves it out.
    assert parser.parse_args(["--usage-ledger", "d"]).usage_ledger == "d"
    schema = project_parser(parser, path="stats accounts")
    assert "usage_ledger" not in schema["properties"]
    assert "json" in schema["properties"]
