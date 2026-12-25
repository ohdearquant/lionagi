# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""The child_env setting at the provider commands that are not an agent run: version reads and
listings, each started as a stand-in program that records its environment."""

import asyncio
import json
import sys

import pytest

from lionhub.agent import child_sandbox, factory
from lionhub.providers._child_environment import with_child_values
from lionhub.providers.anthropic import claude_read_probe
from lionhub.providers.model_availability import check_model_availability
from lionhub.providers.openai import _codex_permissions, codex, codex_exec_capture

_PROGRAM = """#!{python}
import json, os, sys
with open({record!r}, "w") as handle:
    json.dump(dict(os.environ), handle)
print("[]" if "mcp" in sys.argv else "9.9.9")
"""
_LOGINS = {"CODEX_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"}


@pytest.fixture
def box(tmp_path, monkeypatch):
    """The stand-in program, a Codex home with a sign-in file, and one variable of each kind."""
    monkeypatch.setenv("LIONAGI_HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    home = tmp_path / "codex-home"
    home.mkdir()
    (home / "auth.json").write_text("{}")
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setenv("PLANTED", "x")
    monkeypatch.delenv("CODEX_ACCESS_TOKEN", raising=False)
    for name in _LOGINS:
        monkeypatch.setenv(name, "stand-in")
    program = tmp_path / "program"
    program.write_text(_PROGRAM.format(python=sys.executable, record=str(tmp_path / "seen.json")))
    program.chmod(0o755)
    monkeypatch.setattr(codex, "CODEX_CLI", str(program))
    monkeypatch.setattr(child_sandbox, "_cli_versions", {})

    class Box:
        path = tmp_path
        binary = str(program)

        @staticmethod
        def mode(mode):
            (tmp_path / "settings.yaml").write_text(f"child_env: {{mode: {mode}}}\n")

        @staticmethod
        def seen():
            return json.loads((tmp_path / "seen.json").read_text())

    return Box


def _mcp_listing(box):
    (box.path / "codex-home" / "config.toml").write_text("not = [toml")
    factory._discover_ambient_codex_mcp_server_names(with_child_values(None))


def _model_listing(box):
    asyncio.run(check_model_availability("codex", "gpt-6"))


def _capture(box):
    codex_exec_capture.capture(
        box.path / "out", binary=box.binary, cases=["no_output"], say=lambda _line: None
    )


_COMMANDS = {
    "claude-floor": (lambda box: child_sandbox._cli_version(box.binary), set()),
    "claude-probe": (lambda box: claude_read_probe._binary_version(box.binary), set()),
    "codex-version": (lambda box: _codex_permissions.codex_binary_version(box.binary), set()),
    "codex-mcp-list": (_mcp_listing, set()),
    "codex-models": (_model_listing, {"CODEX_API_KEY"}),
    "codex-capture": (_capture, {"CODEX_API_KEY"}),
}


@pytest.mark.parametrize(("run", "login"), _COMMANDS.values(), ids=_COMMANDS)
def test_a_provider_command_takes_the_list(box, run, login):
    box.mode("allow-list")
    run(box)
    seen = box.seen()
    assert "PLANTED" not in seen and "PATH" in seen and "CODEX_HOME" in seen
    assert _LOGINS & seen.keys() == login
    assert "LIONAGI_CHILD_ENV_INHERITED" not in seen


@pytest.mark.parametrize("run", [run for run, _ in _COMMANDS.values()], ids=_COMMANDS)
def test_a_provider_command_inherits_everything_in_inherit_mode(box, run):
    box.mode("inherit")
    run(box)
    seen = box.seen()
    assert {"PLANTED", *_LOGINS} <= seen.keys()
    assert "LIONAGI_CHILD_ENV_INHERITED" not in seen
