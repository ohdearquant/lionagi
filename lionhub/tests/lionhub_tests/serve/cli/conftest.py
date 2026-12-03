# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Shared fixtures for CLI and command adapter tests."""

import threading
from collections.abc import Iterator
from dataclasses import dataclass
from http.server import ThreadingHTTPServer
from pathlib import Path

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
from ._remote_host import TOKEN_ENV, LegHost, RemoteHome, handler_for, isolate_remote_home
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


@pytest.fixture
def remote_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> RemoteHome:
    """The home, remotes file, run directories and state database of a `li remote` test,
    all under ``tmp_path``; see ``_remote_host.isolate_remote_home``."""
    return isolate_remote_home(tmp_path, monkeypatch)


@pytest.fixture
def served_leg_host(remote_home: RemoteHome) -> Iterator[LegHost]:
    """A `LegHost` behind a real HTTP server on loopback, configured as remote ``legbox``."""
    host = LegHost()
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_for(host))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host.port = server.server_port
    remote_home.write_remotes(
        {"legbox": {"url": f"http://localhost:{host.port}", "token_env": TOKEN_ENV}}
    )
    yield host
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)
