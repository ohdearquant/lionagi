# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""`li doctor --child-env` and the notice at a launch: both say what the launch itself would do."""

import argparse
import json
import logging
import os
import sys
from types import SimpleNamespace

import pytest

from lionagi._errors import ConfigurationError
from lionhub.agent import child_sandbox
from lionhub.providers import _cli_subprocess
from lionhub.providers._child_environment import select_codex_login
from lionhub.providers._cli_subprocess import ndjson_from_cli
from lionhub.serve.cli.doctor import add_doctor_subparser, run_doctor

_PRINT_ENV = "import json, os; print(json.dumps(dict(os.environ)))"


@pytest.fixture
def box(tmp_path, monkeypatch, capsys):
    home, logins, work = tmp_path / "home", tmp_path / "logins", tmp_path / "work"
    for folder in (home / ".claude", home / "codex", logins, work):
        folder.mkdir(parents=True)
    (logins / "claude-one").write_text("hidden-token")
    (logins / "accounts.toml").write_text(f'[codex.two]\nhome = "{home / "codex"}"\n')
    keep = {"PATH", "TMPDIR", "PYTHONPATH", "PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX"}
    for name in os.environ.keys() - keep:
        monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CODEX_HOME", str(home / "codex"))
    monkeypatch.setenv("LIONAGI_HOME", str(tmp_path))
    monkeypatch.setenv("LIONAGI_LOGINS_DIR", str(logins))
    monkeypatch.setenv("PLANTED", "hidden-planted")
    monkeypatch.chdir(work)

    def settings(text):
        (tmp_path / "settings.yaml").write_text(text)

    def doctor(*argv):
        parser = argparse.ArgumentParser()
        add_doctor_subparser(parser.add_subparsers(dest="command"))
        status = run_doctor(parser.parse_args(["doctor", "--child-env", *argv]))
        printed = capsys.readouterr()
        assert "hidden" not in printed.out + printed.err
        return status, printed

    def preview(provider):
        status, printed = doctor(provider, "--json")
        assert status == 0, printed.err
        return {row["launch"]: row for row in json.loads(printed.out)}

    return SimpleNamespace(settings=settings, doctor=doctor, preview=preview, home=home)


def test_each_kind_of_launch_is_named(box, monkeypatch):
    monkeypatch.setenv("CODEX_API_KEY", "hidden-1")
    monkeypatch.setenv("CODEX_ACCESS_TOKEN", "hidden-2")
    monkeypatch.setenv("GH_TOKEN", "hidden-3")
    rows = box.preview("codex")
    assert list(rows) == ["ordinary", "interactive", "account two"]
    ordinary = rows["ordinary"]
    assert ordinary["login"] == ["CODEX_API_KEY"] and not ordinary["stops"]
    left_out = {name for name in ordinary["left_out"] if not name.startswith(("PYTHON", "PYTEST"))}
    assert left_out == {"PLANTED", "CODEX_ACCESS_TOKEN"}
    assert ordinary["withheld"] == ["GH_TOKEN"]
    assert rows["interactive"]["stops"][0]["names"] == ["CODEX_API_KEY", "CODEX_ACCESS_TOKEN"]
    assert not rows["account two"]["stops"] and not rows["account two"]["login"]


def test_a_named_account_and_a_second_login(box, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "hidden-1")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://hidden-2")
    monkeypatch.setattr(child_sandbox, "_global_settings", lambda: {})  # confined, the default
    box.settings("child_env: {pass: [ANTHROPIC_API_KEY]}")
    rows = box.preview("claude_code")
    assert list(rows) == ["ordinary", "interactive", "account one"]
    assert rows["ordinary"]["login"] == ["ANTHROPIC_API_KEY"] and not rows["ordinary"]["stops"]
    assert "project's Claude Code settings" in rows["interactive"]["stops"][0]["reason"]
    stopped = [stop["names"] for stop in rows["account one"]["stops"]]
    assert stopped == [["ANTHROPIC_BASE_URL"], ["ANTHROPIC_API_KEY"]]


def test_a_login_the_secret_lookup_supplies_counts_without_a_lookup(box):
    box.settings("secrets: {lookup: {argv: [/bin/false, '{name}'], names: [CODEX_API_KEY]}}")
    assert box.preview("codex")["ordinary"]["login"] == ["CODEX_API_KEY"]
    assert box.preview("codex")["interactive"]["login"] == []


def test_the_text_form_covers_every_provider(box):
    status, printed = box.doctor()
    assert status == 0
    for provider in ("antigravity", "claude_code", "codex", "pi"):
        assert f"\n{provider}, " in printed.out
    assert "PLANTED" in printed.out and "signs in with" in printed.out
    box.settings("child_env: {mode: everything}")
    status, printed = box.doctor()
    assert status == 1 and "mode must be" in printed.err


def test_a_configuration_that_hides_the_login_is_a_stop(box):
    (box.home / "codex" / "config.toml").write_text("model_provider = ")
    (stop,) = box.preview("codex")["ordinary"]["stops"]
    assert "which login codex would use" in stop["reason"]


async def _launch(select_login=select_codex_login):
    cmd = [sys.executable, "-c", _PRINT_ENV]
    auth = frozenset({"CODEX_API_KEY"})
    return [x async for x in ndjson_from_cli(cmd, auth_env=auth, select_login=select_login)][0]


@pytest.fixture
def notices(monkeypatch, caplog):
    monkeypatch.setattr(_cli_subprocess, "_warned_of_the_list", False)
    caplog.set_level(logging.WARNING)
    return lambda: [r.getMessage() for r in caplog.records if "child_env" in r.getMessage()]


@pytest.mark.asyncio
async def test_the_first_launch_the_list_would_change_is_logged_once(box, monkeypatch, notices):
    monkeypatch.setenv("HTTPS_PROXY", "http://hidden@proxy")
    lost = len(box.preview("codex")["ordinary"]["left_out"])
    assert (await _launch())["PLANTED"] == "hidden-planted"
    await _launch()
    (said,) = notices()
    assert f"lose {lost} of" in said and "HTTPS_PROXY" in said and "li doctor --child-env" in said
    assert "hidden" not in said


@pytest.mark.asyncio
async def test_a_launch_the_list_would_not_change_logs_nothing(box, monkeypatch, notices):
    monkeypatch.delenv("PLANTED")
    kept = ", ".join(sorted(os.environ.keys() | {"PYTEST_CURRENT_TEST"}))
    box.settings(f"child_env: {{pass: [{kept}]}}")
    await _launch()
    assert not notices()


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [RuntimeError, ConfigurationError])
async def test_the_notice_never_stops_a_launch(box, notices, error):
    def broken(_env):
        raise error("cannot tell")

    assert (await _launch(broken))["PLANTED"] == "hidden-planted"
    assert len(notices()) == (error is ConfigurationError)
