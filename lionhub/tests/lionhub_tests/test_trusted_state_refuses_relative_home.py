# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""Every consumer of trusted state under ``LIONAGI_HOME`` refuses a relative home.

The accounts directory, the subagent admission leases, each sandbox probe's scratch directory
and the paths the child sandbox protects are found under the lionagi home. A relative home
resolves against the directory a process starts in, so a checkout would supply them; each
consumer refuses instead, before it reads or creates anything. An absolute home gives the same
paths as before.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path

import pytest

from lionagi import _paths
from lionhub.agent import child_sandbox, subscription_accounts
from lionhub.providers import _subagent_admission
from lionhub.providers.anthropic import (
    claude_deny_probe,
    claude_read_probe,
    claude_settings_probe,
    claude_tools_probe,
)
from lionhub.providers.openai import codex_read_probe, codex_sandbox_probe, codex_tools_probe
from lionhub.tools import seatbelt_link_probe, seatbelt_read_probe


class _Chosen(Exception):
    """Raised by a stand-in scratch helper once a probe has chosen its directory."""


def _chosen_scratch(monkeypatch, module, run: Callable[[], object]) -> Path:
    # These probes hand their default to an inner helper and then start children; the
    # stand-in records the directory and stops the probe there.
    def stop(scratch):
        raise _Chosen(scratch)

    monkeypatch.setattr(module, "_scratch_parent", stop)
    with pytest.raises(_Chosen) as chosen:
        run()
    return Path(chosen.value.args[0])


def _codex_read_scratch(monkeypatch) -> Path:
    return _chosen_scratch(
        monkeypatch, codex_sandbox_probe, lambda: codex_read_probe.probe("/opt/cli/bin/codex")
    )


def _seatbelt_read_scratch(monkeypatch) -> Path:
    return _chosen_scratch(monkeypatch, seatbelt_read_probe, lambda: seatbelt_read_probe.probe())


def _no_temp_roots(monkeypatch) -> None:
    # The scratch helpers refuse a directory inside a temp root, and the test's home is one.
    for module in (claude_read_probe, codex_sandbox_probe, seatbelt_link_probe):
        monkeypatch.setattr(module, "_temp_roots", lambda: [])


def _home_credentials() -> tuple[str, ...]:
    return child_sandbox._lionagi_home_credentials()


# name: (the state the refusal names, the call, what an absolute home gives under it)
CONSUMERS: dict[str, tuple[str, Callable[..., object], Callable[[Path, object], bool]]] = {
    "claude-deny-scratch": (
        "the claude deny probe scratch directory",
        lambda mp: claude_deny_probe._scratch_parent(None),
        lambda home, got: got == Path(os.path.realpath(home / "state" / "claude-deny-probe")),
    ),
    "claude-read-scratch": (
        "the claude read probe scratch directory",
        lambda mp: claude_read_probe._scratch_parent(None),
        lambda home, got: got == Path(os.path.realpath(home / "state" / "claude-read-probe")),
    ),
    "claude-settings-scratch": (
        "the claude settings probe scratch directory",
        lambda mp: claude_settings_probe._scratch_parent(None),
        lambda home, got: got == Path(os.path.realpath(home / "state" / "claude-settings-probe")),
    ),
    "claude-tools-scratch": (
        "the claude tools probe scratch directory",
        lambda mp: claude_tools_probe._scratch_parent(None),
        lambda home, got: got == Path(os.path.realpath(home / "state" / "claude-tools-probe")),
    ),
    "codex-sandbox-scratch": (
        "the codex sandbox probe scratch directory",
        lambda mp: codex_sandbox_probe._scratch_parent(None),
        lambda home, got: got == Path(os.path.realpath(home / "state" / "codex-probe")),
    ),
    "codex-read-scratch": (
        "the codex read probe scratch directory",
        _codex_read_scratch,
        lambda home, got: got == home / "state" / "codex-read-probe",
    ),
    "codex-tools-scratch": (
        "the codex tools probe scratch directory",
        lambda mp: codex_tools_probe._scratch_parent(None),
        lambda home, got: got == Path(os.path.realpath(home / "state" / "codex-tools-probe")),
    ),
    "seatbelt-link-scratch": (
        "the seatbelt link probe scratch directory",
        lambda mp: seatbelt_link_probe._scratch_parent(None),
        lambda home, got: got == Path(os.path.realpath(home / "state" / "seatbelt-link-probe")),
    ),
    "seatbelt-read-scratch": (
        "the seatbelt read probe scratch directory",
        _seatbelt_read_scratch,
        lambda home, got: got == home / "state" / "seatbelt-read-probe",
    ),
    "subagent-leases": (
        "the subagent admission leases",
        lambda mp: _subagent_admission.subagent_admission_status({}),
        lambda home, got: _subagent_admission._pools_root() == home / "leases" / "subagents",
    ),
    "accounts-directory": (
        "the accounts directory",
        lambda mp: subscription_accounts.logins_dir({}),
        lambda home, got: got == home / "logins",
    ),
    "child-sandbox-run-files": (
        "the run files",
        lambda mp: child_sandbox.run_state_paths(),
        lambda home, got: bool(got) and all(p.startswith(f"{home}/") for p in got),
    ),
    "child-sandbox-home-config": (
        "the configuration later runs load",
        lambda mp: child_sandbox.lionagi_home_config_paths(),
        lambda home, got: f"{home}/settings.yaml" in got,
    ),
    "child-sandbox-home-credentials": (
        "lionagi's own .env",
        lambda mp: _home_credentials(),
        # the usual home's own is named beside it, whichever home is in use
        lambda home, got: (
            [Path(os.path.expanduser(p)) for p in got]
            == [home / ".env", Path.home() / ".lionagi" / ".env"]
        ),
    ),
}


@pytest.fixture(autouse=True)
def _in_scratch_directory(monkeypatch, tmp_path):
    # A relative home resolves here, so nothing a consumer did with it could reach the checkout.
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    monkeypatch.delenv(subscription_accounts.LOGINS_DIR_ENV, raising=False)
    return work


@pytest.mark.parametrize("name", sorted(CONSUMERS))
def test_a_relative_home_is_refused_before_anything_is_read_or_made(
    name, monkeypatch, _in_scratch_directory
):
    what, call, _expected = CONSUMERS[name]
    monkeypatch.setattr(_paths, "LIONAGI_HOME", Path("relative-home"))
    monkeypatch.setenv("LIONAGI_HOME", "relative-home")

    with pytest.raises(_paths.LionagiHomeRelativeError) as caught:
        call(monkeypatch)

    assert str(caught.value).startswith(
        f"LIONAGI_HOME is 'relative-home', a relative path, so {what} would be read from "
        "whichever directory a process starts in."
    )
    assert not (_in_scratch_directory / "relative-home").exists()


@pytest.mark.parametrize("name", sorted(CONSUMERS))
def test_an_absolute_home_gives_the_paths_under_it(name, monkeypatch, tmp_path):
    _what, call, expected = CONSUMERS[name]
    home = tmp_path / "home"
    monkeypatch.setattr(_paths, "LIONAGI_HOME", home)
    monkeypatch.setenv("LIONAGI_HOME", str(home))
    _no_temp_roots(monkeypatch)

    assert expected(home, call(monkeypatch))


def test_an_accounts_directory_named_by_the_environment_does_not_read_the_home(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(_paths, "LIONAGI_HOME", Path("relative-home"))
    named = tmp_path / "accounts"

    assert (
        subscription_accounts.logins_dir({subscription_accounts.LOGINS_DIR_ENV: str(named)})
        == named
    )
