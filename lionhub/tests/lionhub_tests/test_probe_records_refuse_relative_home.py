# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Every gate that trusts a sandbox probe record refuses a relative ``LIONAGI_HOME``.

A gate trusts a record because of where it sits: the launch refuses a writable root that holds
the record directory. Under a relative home that directory follows the working directory, so
the placement no longer protects it, and the gate refuses before reading any record.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from lionagi import _paths
from lionagi._errors import ConfigurationError
from lionhub.providers.anthropic import (
    claude_deny_probe,
    claude_read_probe,
    claude_settings_probe,
    claude_tools_probe,
)
from lionhub.providers.openai import _codex_permissions, codex_read_probe, codex_tools_probe
from lionhub.tools import seatbelt_link_probe, seatbelt_read_probe
from lionhub.tools._seatbelt import SeatbeltPolicy

_BINARY = ("/opt/cli/bin/agent", "1.0.0", "0" * 64)
_POLICY = SeatbeltPolicy(writable_roots=("/nonexistent-workspace",))


def _seatbelt_read_gate() -> object:
    return seatbelt_read_probe.require_passing_read_record(
        _POLICY, workspace="/nonexistent-workspace", read_roots=()
    )


GATES: dict[str, tuple[str, Callable[[], object]]] = {
    "claude-deny": (
        "the claude deny probe records",
        lambda: claude_deny_probe.deny_record_path(*_BINARY),
    ),
    "claude-read": (
        "the claude read probe records",
        lambda: claude_read_probe.read_record_path(*_BINARY),
    ),
    "claude-settings": (
        "the claude settings probe records",
        lambda: claude_settings_probe.settings_record_path(*_BINARY),
    ),
    "claude-tools": (
        "the claude tools probe records",
        lambda: claude_tools_probe.tools_record_path(*_BINARY),
    ),
    "codex-sandbox": (
        "the codex sandbox probe records",
        lambda: _codex_permissions.refuse_write_roots_on_probe_record_dir(
            ["/nonexistent-workspace"]
        ),
    ),
    "codex-read": (
        "the codex read probe records",
        lambda: codex_read_probe.read_record_path(*_BINARY),
    ),
    "codex-tools": (
        "the codex tools probe records",
        lambda: codex_tools_probe.tools_record_path(*_BINARY),
    ),
    "seatbelt-link": (
        "the seatbelt link probe records",
        lambda: seatbelt_link_probe.require_passing_link_record(_POLICY),
    ),
    "seatbelt-read": ("the seatbelt read probe records", _seatbelt_read_gate),
}


@pytest.fixture(autouse=True)
def _no_temp_directory_verdict(monkeypatch):
    # The seatbelt read gate judges the temporary directory first; that verdict depends on the
    # host and is not what these tests check.
    monkeypatch.setattr(seatbelt_read_probe, "_temporary_directory_problem", lambda _temp: None)


@pytest.mark.parametrize("name", sorted(GATES))
def test_a_relative_home_is_refused_before_any_record_is_read(name, monkeypatch):
    what, gate = GATES[name]
    monkeypatch.setattr(_paths, "LIONAGI_HOME", Path("relative-home"))

    with pytest.raises(ConfigurationError) as caught:
        gate()

    assert type(caught.value).__name__ == "LionagiHomeRelativeError"
    assert str(caught.value).startswith(
        f"LIONAGI_HOME is 'relative-home', a relative path, so {what} would be read from "
        "whichever directory a process starts in."
    )


@pytest.mark.parametrize("name", sorted(GATES))
def test_an_absolute_home_is_not_refused_for_being_relative(name, monkeypatch, tmp_path):
    _what, gate = GATES[name]
    monkeypatch.setattr(_paths, "LIONAGI_HOME", tmp_path / "home")

    try:
        result = gate()
    except ConfigurationError as exc:
        # The gate goes on to its own checks, which refuse a workspace that does not exist.
        assert type(exc).__name__ != "LionagiHomeRelativeError"
    else:
        if isinstance(result, Path):
            assert tmp_path / "home" in result.parents
