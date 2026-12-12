# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Shared fixtures for CLI and command adapter tests."""

import json
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest
import toml

from tests._engine_loader_support import engine_import_package  # noqa: F401
from tests._kill_scope_test_support import (
    _guard_runner_probes_in_kill_tests as _guard_runner_probes_in_kill_tests,
)

# Loggers mutated by lionhub.orchestration.console.configure_cli_logging(). Tests that
# drive main() end-to-end trigger that call, which sets propagate=False and
# attaches stderr handlers — breaking caplog for any test that runs later in
# the same worker (e.g. lionhub/tests/lionhub_tests/serve/cli/orchestrate/test_flow_spec_file.py).
from ._test_support_cli import restore_cli_logging as restore_cli_logging


@dataclass
class CodexHome:
    """A private ``$CODEX_HOME`` for a test, plus the ambient server table.

    Anything that hands codex an exclusive server set has to know which servers
    codex would load on its own, and anything that forwards secret-bearing
    fields writes a profile file into this directory. Both read the real
    operator tree unless a test redirects them.
    """

    path: Path

    def write_config(self, servers: dict) -> None:
        (self.path / "config.toml").write_text(toml.dumps({"mcp_servers": servers}))

    def profile_files(self) -> list[Path]:
        return sorted(self.path.glob("lionagi-mcp-*.config.toml"))


@pytest.fixture
def codex_home(monkeypatch, tmp_path) -> CodexHome:
    home = tmp_path / "codex-home"
    home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(home))
    return CodexHome(home)


@pytest.fixture
def remotes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A home whose ~/.lionagi/remotes.yaml names ``legbox``; returns a writer that replaces it.

    A remote run is recorded on this machine, so its run directory and state row are kept in
    the test's own tree.
    """
    from ._fake_run_host import TOKEN

    home = tmp_path / "home"
    (home / ".lionagi").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LIONAGI_HOME", str(home / ".lionagi"))
    monkeypatch.delenv("LIONAGI_STUDIO_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("LIONAGI_RUN_ID", raising=False)
    monkeypatch.setenv("LIONAGI_REMOTE_LEGBOX_TOKEN", TOKEN)
    monkeypatch.setattr("lionhub.orchestration.runs.RUNS_ROOT", tmp_path / "runs")
    monkeypatch.setattr("lionhub.state.db.DEFAULT_DB_PATH", tmp_path / "state.db")
    monkeypatch.setattr("lionhub.state.db.settings", SimpleNamespace(LIONAGI_STATE_DB_URL=None))

    def write(entries: dict) -> None:
        (home / ".lionagi" / "remotes.yaml").write_text(json.dumps(entries))

    write({"legbox": {"url": "http://127.0.0.1:1", "token_env": "LIONAGI_REMOTE_LEGBOX_TOKEN"}})
    return write


@pytest.fixture(autouse=True)
def link_record_check(monkeypatch) -> list:
    """The policies a write-capable API launch asked the link probe record about.

    The real check reads the volume of every writable root with ``df`` and ``diskutil`` and a
    record under the lionagi home, which a test's temporary workspace does not have; it is
    exercised on its own in ``tools/test_seatbelt_link_probe.py``. Here it records each call, so
    a test can assert the launch asked, and a test can make it refuse with ``monkeypatch``.
    """
    from lionhub.tools import seatbelt_link_probe

    calls: list = []
    monkeypatch.setattr(seatbelt_link_probe, "require_passing_link_record", calls.append)
    return calls
