# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""`li doctor` reading the codex probe record the way a launch reads it."""

from __future__ import annotations

import itertools
import json
import os
import stat
from pathlib import Path

import pytest

from lionagi._errors import CLIInputRefusedError
from lionhub.providers.openai import codex_sandbox_probe as probe_module
from lionhub.providers.openai._codex_permissions import (
    PROBE_COMMAND,
    PROXY_FETCH_ARM,
    REPORT_LAUNCHES,
    REQUIRED_ARMS,
    SOCKET_ARMS,
    probe_record_report,
    require_passing_probe_record,
)
from lionhub.serve.cli.doctor import _check_codex_probe_record
from tests._provider_cli_fixtures import record_dir as record_dir
from tests._provider_cli_fixtures import sandbox_on as sandbox_on

_NETWORK_ON = "a heavy run whose codex config sets network_access on"


def _fake_binary(directory: Path, version: str = "0.162.1") -> Path:
    """An executable that only answers ``--version``, as a codex binary does for the lookup."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "codex"
    path.write_text(f'#!/bin/sh\necho "codex-cli {version}"\n')
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _arms(*failing: str) -> dict[str, dict]:
    arms = {name: {"passed": True, "evidence": "rc=0 ok"} for name in REQUIRED_ARMS}
    arms["deny_canary"].update(opened=1, of=1)
    for name in failing:
        arms[name] = {"passed": False, "evidence": "rc=0 connect=ok"}
    return arms


@pytest.fixture
def codex_binary(tmp_path, record_dir, monkeypatch):
    from lionhub.providers.openai import codex

    binary = _fake_binary(tmp_path / "bin")
    monkeypatch.setattr(codex, "CODEX_CLI", str(binary))
    return binary


def test_a_binary_with_no_record_warns_and_names_the_probe(codex_binary, sandbox_on):
    result = _check_codex_probe_record({})
    assert result["status"] == "warn"
    assert "there is no probe record for codex 0.162.1" in result["detail"]
    assert f"every codex launch is refused until `{PROBE_COMMAND}` writes one" in result["detail"]


def test_a_record_of_an_earlier_format_warns_with_its_format(codex_binary, sandbox_on):
    path = probe_module.write_record(str(codex_binary), _arms())
    # Where a release that did not put the format in the name wrote a format 7 record.
    unkeyed = path.with_name(path.name.replace(".format-9.json", ".json"))
    os.replace(path, unkeyed)
    record = json.loads(unkeyed.read_text())
    record["format"] = 7
    unkeyed.write_text(json.dumps(record))
    result = _check_codex_probe_record({})
    assert result["status"] == "warn"
    assert "is of format 7, and a launch reads format 9 only" in result["detail"]
    # Probing again writes the current record, and the earlier one is listed beside it.
    probe_module.write_record(str(codex_binary), _arms())
    result = _check_codex_probe_record({})
    assert result["status"] == "ok"
    assert f"another record for this binary: {unkeyed} (format 7)" in result["detail"]


def test_a_format_8_record_is_named_and_refused(codex_binary, sandbox_on):
    # A format 8 record measured its network-on run without codex's network proxy.
    path = probe_module.write_record(str(codex_binary), _arms())
    record = json.loads(path.read_text())
    record["format"] = 8
    path.write_text(json.dumps(record))
    result = _check_codex_probe_record({})
    assert result["status"] == "warn"
    assert "is of format 8, and a launch reads format 9 only" in result["detail"]


def test_a_skipped_proxy_fetch_arm_is_named_as_unknown_and_refuses_nothing(
    codex_binary, sandbox_on
):
    arms = _arms()
    arms[PROXY_FETCH_ARM] = {"passed": False, "skipped": True, "evidence": "skipped: offline"}
    probe_module.write_record(str(codex_binary), arms)
    report = probe_record_report(str(codex_binary), {})
    assert report.refused == ()
    assert report.unmeasured == (PROXY_FETCH_ARM,)
    result = _check_codex_probe_record({})
    assert result["status"] == "ok"
    assert f"not measured on this host, so unknown: {PROXY_FETCH_ARM}" in result["detail"]


def test_a_failed_proxy_fetch_arm_refuses_only_network_on_runs(codex_binary, sandbox_on):
    probe_module.write_record(str(codex_binary), _arms(PROXY_FETCH_ARM))
    result = _check_codex_probe_record({})
    assert result["status"] == "warn"
    assert f"refuses {_NETWORK_ON} (did not pass: {PROXY_FETCH_ARM})" in result["detail"]
    assert "every light run" in result["detail"].split("; it admits ", 1)[1]


def test_the_report_reads_the_network_table_a_launch_renders():
    from lionhub.providers.openai._codex_permissions import permission_profile_table

    tables = {launch: table for launch, table, _ in REPORT_LAUNCHES}
    on = permission_profile_table(deny=(), write=(), light=False, read_only=False, network=True)
    off = permission_profile_table(deny=(), write=(), light=True, read_only=False, network=True)
    assert tables[_NETWORK_ON]["network"] == on["network"]
    assert all(
        table["network"] == off["network"]
        for launch, table in tables.items()
        if launch != _NETWORK_ON
    )


def test_a_passing_record_is_ok(codex_binary, sandbox_on):
    path = probe_module.write_record(str(codex_binary), _arms())
    result = _check_codex_probe_record({})
    assert result == {
        "status": "ok",
        "detail": f"codex 0.162.1 at {os.path.realpath(codex_binary)}: the record {path} "
        "admits every launch it is read against",
    }


def test_a_failed_network_on_socket_arm_refuses_only_network_on_runs(codex_binary, sandbox_on):
    probe_module.write_record(str(codex_binary), _arms(SOCKET_ARMS[True]))
    result = _check_codex_probe_record({})
    assert result["status"] == "warn"
    detail = result["detail"]
    assert f"refuses {_NETWORK_ON} (did not pass: {SOCKET_ARMS[True]})" in detail
    admitted = detail.split("; it admits ", 1)[1]
    assert "every light run" in admitted
    assert _NETWORK_ON not in admitted


def test_a_failed_scratch_arm_refuses_only_runs_with_a_scratch_directory(codex_binary, sandbox_on):
    report = probe_record_report(str(codex_binary), {})
    assert report.problem is not None
    probe_module.write_record(str(codex_binary), _arms("scratch_env"))
    report = probe_record_report(str(codex_binary), {})
    assert report.problem is None
    assert [launch for launch, _ in report.refused] == [
        "a run with a scratch directory and the network off",
        "a read-only run with a scratch directory",
    ]
    assert all(arms == ("scratch_env",) for _, arms in report.refused)


@pytest.mark.parametrize("failing", REQUIRED_ARMS)
def test_the_report_refuses_exactly_the_launches_the_gate_refuses(codex_binary, failing):
    probe_module.write_record(str(codex_binary), _arms(failing))
    report = probe_record_report(str(codex_binary), {})
    refused = {launch for launch, _ in report.refused}
    assert refused, f"{failing} refuses no launch the report reads"
    for launch, table, scratch in REPORT_LAUNCHES:
        try:
            require_passing_probe_record(str(codex_binary), {}, table=table, scratch=scratch)
        except CLIInputRefusedError:
            assert launch in refused
        else:
            assert launch not in refused


def _gate_refusals(binary: Path) -> dict[str, str]:
    """Each launch of ``REPORT_LAUNCHES`` the gate refuses, with its refusal text, after
    checking that the report refuses exactly those launches."""
    report = probe_record_report(str(binary), {})
    assert report.problem is None
    refused = {launch for launch, _ in report.refused}
    gate: dict[str, str] = {}
    for launch, table, scratch in REPORT_LAUNCHES:
        try:
            require_passing_probe_record(str(binary), {}, table=table, scratch=scratch)
        except CLIInputRefusedError as exc:
            gate[launch] = str(exc)
    assert set(gate) == refused
    return gate


@pytest.mark.parametrize("failing", list(itertools.combinations(REQUIRED_ARMS, 2)), ids="+".join)
def test_with_two_arms_failed_the_report_refuses_exactly_what_the_gate_refuses(
    codex_binary, failing
):
    probe_module.write_record(str(codex_binary), _arms(*failing))
    assert _gate_refusals(codex_binary)


@pytest.mark.parametrize(
    "failing",
    [(), *((name,) for name in REQUIRED_ARMS if name != PROXY_FETCH_ARM)],
    ids=lambda failing: "+".join(failing) or "none",
)
def test_with_the_fetch_arm_skipped_the_report_refuses_exactly_what_the_gate_refuses(
    codex_binary, failing
):
    arms = _arms(*failing)
    arms[PROXY_FETCH_ARM] = {"passed": False, "skipped": True, "evidence": "skipped: offline"}
    probe_module.write_record(str(codex_binary), arms)
    assert bool(_gate_refusals(codex_binary)) == bool(failing)


def test_a_lone_failed_socket_arm_takes_its_own_refusal_and_the_report_still_agrees(
    codex_binary,
):
    # Each launch reads one of the two socket arms, so with both failed every launch has
    # exactly one failed arm, a socket arm, and the gate raises the socket arm's own refusal.
    probe_module.write_record(str(codex_binary), _arms(*SOCKET_ARMS.values()))
    gate = _gate_refusals(codex_binary)
    assert set(gate) == {launch for launch, _, _ in REPORT_LAUNCHES}
    for text in gate.values():
        assert "has arms that did not pass" not in text


def test_a_named_pipe_under_a_record_name_is_listed_without_being_opened(codex_binary, sandbox_on):
    path = probe_module.write_record(str(codex_binary), _arms())
    pipe = path.with_name(path.name.replace(".format-9.json", ".format-10.json"))
    os.mkfifo(pipe)
    # Opening the pipe for reading would block this call until a writer appears.
    result = _check_codex_probe_record({})
    assert result["status"] == "ok"
    assert f"another record for this binary: {pipe} (format None)" in result["detail"]


def test_a_symbolic_link_under_a_record_name_is_listed_without_being_followed(
    codex_binary, sandbox_on, tmp_path
):
    path = probe_module.write_record(str(codex_binary), _arms())
    elsewhere = tmp_path / "elsewhere.json"
    elsewhere.write_text(json.dumps({"format": 42}))
    link = path.with_name(path.name.replace(".format-9.json", ".format-10.json"))
    link.symlink_to(elsewhere)
    result = _check_codex_probe_record({})
    assert result["status"] == "ok"
    assert f"another record for this binary: {link} (format None)" in result["detail"]


def test_a_sandbox_settings_read_that_raises_is_unknown(codex_binary, monkeypatch):
    from lionhub.agent import child_sandbox

    def _broken(profile, settings=None):
        raise PermissionError(13, "Permission denied", "settings.yaml")

    monkeypatch.setattr(child_sandbox, "resolve_child_sandbox", _broken)
    result = _check_codex_probe_record({})
    assert result["status"] == "unknown"
    assert "the child sandbox settings cannot be read" in result["detail"]
    assert "PermissionError" in result["detail"]


def test_with_the_child_sandbox_off_no_launch_reads_the_record(codex_binary):
    result = _check_codex_probe_record({})
    assert result["status"] == "ok"
    assert result["detail"].startswith(
        "the child sandbox is switched off, so no codex launch reads this record now; "
    )
    assert "there is no probe record" in result["detail"]


def test_without_codex_there_is_nothing_to_check(monkeypatch):
    from lionhub.providers.openai import codex

    monkeypatch.setattr(codex, "CODEX_CLI", None)
    assert _check_codex_probe_record({}) == {
        "status": "ok",
        "detail": "codex is not installed, so no launch needs a probe record",
    }


def test_a_binary_whose_version_cannot_be_read_is_unknown(
    tmp_path, record_dir, sandbox_on, monkeypatch
):
    from lionhub.providers.openai import codex

    binary = tmp_path / "bin" / "codex"
    binary.parent.mkdir()
    binary.write_text("#!/bin/sh\nexit 3\n")
    binary.chmod(binary.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setattr(codex, "CODEX_CLI", str(binary))
    result = _check_codex_probe_record({})
    assert result["status"] == "unknown"
    assert "cannot be read" in result["detail"]
