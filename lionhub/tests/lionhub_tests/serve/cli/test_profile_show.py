# SPDX-License-Identifier: Apache-2.0
"""Local and account-checked model diagnostics through the versioned CLI surface."""

from __future__ import annotations

import json

import pytest

from lionhub.serve.cli.main import main


@pytest.fixture
def profile(tmp_path, monkeypatch):
    home = tmp_path / "login"
    repo = tmp_path / "repo"
    agents = repo / ".lionagi" / "agents"
    agents.mkdir(parents=True)
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LIONAGI_HOME", str(home / ".lionagi"))
    monkeypatch.chdir(repo)
    (agents / "reviewer.md").write_text("---\nmodel: gemini-code/gemini-4-hydrogen\n---\n")
    return home


def test_show_cli_and_machine_report_missing_program_as_unknown(profile, monkeypatch, capfd):
    from lionhub.providers.google import gemini_code

    monkeypatch.setattr(gemini_code, "AGY_CLI", None)
    assert main(["profile", "show", "reviewer", "--check-availability", "--machine"]) == 0
    result = json.loads(capfd.readouterr().out)
    assert result["ok"], result
    assert result["data"]["cli_model"]["name"] == "Gemini 4 Hydrogen (High)"
    assert result["data"]["cli_model"]["availability"] == "unknown"


@pytest.fixture
def agy(profile, monkeypatch):
    """An inert executable with a per-login result file and a launch witness."""
    from pathlib import Path

    from lionhub.providers.google import gemini_code
    from lionhub.tools import _seatbelt

    # Exercise the supported native-policy path on any CI host. Separate coverage pins
    # the macOS wrapper and the refusal when the configured sandbox cannot be provided.
    monkeypatch.setattr(_seatbelt, "seatbelt_available", lambda: False)
    (profile / ".lionagi").mkdir(exist_ok=True)
    (profile / ".lionagi" / "settings.yaml").write_text("child_sandbox: {enabled: false}\n")
    binary = Path.cwd() / "test-agy"
    binary.write_text(
        "#!/bin/sh\n"
        'echo "$$" > launched\n'
        'test "$#" -eq 2 && test "$1" = --output-format=json && test "$2" = models || exit 5\n'
        'test "$GEMINI_API_KEY" = synthetic-login || exit 6\n'
        'test -z "${ANTHROPIC_API_KEY:-}" || exit 7\n'
        'case "$(cat mode)" in\n'
        "  wait) exec sleep 30 ;;\n"
        '  orphan) sleep 30 & echo $! > helper; cat "$HOME/list"; exit 0 ;;\n'
        '  fail) cat "$HOME/list"; exit 1 ;;\n'
        '  warning) echo "synthetic diagnostic" >&2 ;;\n'
        "esac\n"
        'cat "$HOME/list"\n'
    )
    binary.chmod(0o700)
    monkeypatch.setattr(gemini_code, "AGY_CLI", str(binary))
    monkeypatch.setenv("GEMINI_API_KEY", "synthetic-login")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "synthetic-other-provider")
    return Path.cwd()


def checked_profile(capfd):
    assert main(["--machine", "profile", "show", "reviewer", "--check-availability"]) == 0
    packet = json.loads(capfd.readouterr().out)
    assert packet["ok"], packet
    return packet["data"]["cli_model"]


def listing(*rows, name="models", status="SUCCESS", **extra):
    return json.dumps(
        {"status": status, "command": {"name": name, "data": {"models": rows, **extra}}}
    )


_MATCH = {"id": "hydrogen-high", "label": "Gemini 4 Hydrogen (High)"}
_OTHER = {"id": "hydrogen-low", "label": "Gemini 4 Hydrogen (Low)"}


@pytest.mark.parametrize(
    ("mode", "listing", "availability"),
    [
        ("normal", listing(_MATCH), "available"),
        ("normal", listing(_OTHER), "unavailable"),
        ("normal", listing({"id": "Gemini 4 Hydrogen (High)"}), "available"),
        ("normal", listing(), "unknown"),
        ("normal", listing(_MATCH, {}), "unknown"),
        ("normal", listing(_OTHER, next_page_token="more"), "unknown"),
        ("normal", listing(_OTHER, status="ERROR"), "unknown"),
        ("normal", listing(_OTHER, name="agents"), "unknown"),
        ("normal", listing(_OTHER)[:-1], "unknown"),
        ("normal", listing(_OTHER) + "trailing notice", "unknown"),
        ("normal", "", "unknown"),
        ("normal", "The account needs to log in\n", "unknown"),
        ("fail", listing(_MATCH), "unknown"),
        ("warning", listing(_OTHER), "unknown"),
        ("normal", listing(_MATCH, {"id": "x" * 65537}), "unknown"),
    ],
    ids=(
        "label",
        "absent",
        "id",
        "empty-list",
        "bad-row",
        "pagination",
        "bad-status",
        "wrong-command",
        "truncated",
        "trailing",
        "empty",
        "unsupported",
        "failure",
        "diagnostic",
        "oversize",
    ),
)
def test_checked_model_uses_only_complete_account_output(
    profile, agy, capfd, mode, listing, availability
):
    (profile / "list").write_text(listing)
    (agy / "mode").write_text(mode)
    assert checked_profile(capfd)["availability"] == availability
    assert (agy / "launched").exists()


def test_plain_profile_does_not_start_cli(profile, agy, capfd):
    assert main(["profile", "show", "reviewer"]) == 0
    shown = capfd.readouterr().out
    assert "Gemini 4 Hydrogen (High)" in shown
    assert "not_checked" in shown
    assert not (agy / "launched").exists()


def test_timeout_reaps_model_listing_child(profile, agy, monkeypatch, capfd):
    import psutil

    from lionhub.providers.google import gemini_code

    (agy / "mode").write_text("wait")
    monkeypatch.setattr(gemini_code, "_MODEL_LIST_TIMEOUT", 0.5)
    assert checked_profile(capfd)["availability"] == "unknown"
    pid = int((agy / "launched").read_text())
    assert not psutil.pid_exists(pid)


def assert_profile_check_refused(name, message, agy, capfd):
    args = ["profile", "show", name, "--check-availability"]
    assert main([*args, "--machine"]) == 0
    packet = json.loads(capfd.readouterr().out)
    assert packet["ok"] is False
    assert packet["data"] is None
    assert packet["error"]["kind"] == "invalid_input"
    assert message in packet["error"]["message"]
    assert main(args) == 1
    assert message in capfd.readouterr().err
    assert not (agy / "launched").exists()


@pytest.mark.parametrize(
    ("entry", "message"),
    [
        ("relative-path", "deny_read entry 'relative-path' must be an absolute path"),
        ("~/private", "the sandbox is switched off"),
    ],
    ids=["relative-path", "sandbox-off"],
)
def test_probe_respects_profile_read_denial_on_unsupported_host(agy, capfd, entry, message):
    (agy / ".lionagi/agents/reviewer.md").write_text(
        f"---\nmodel: gemini-code/gemini-4-hydrogen\ndeny_read: [{entry}]\n---\n"
    )
    assert_profile_check_refused("reviewer", message, agy, capfd)


def test_named_account_unsupported_by_a_gemini_run_is_never_replaced(profile, agy, capfd):
    global_profiles = profile / ".lionagi/agents"
    global_profiles.mkdir()
    (global_profiles / "alternate.md").write_text(
        "---\nmodel: gemini-code/gemini-4-hydrogen\naccount: synthetic-other\n---\n"
    )
    assert_profile_check_refused(
        "alternate", "the 'gemini_code' provider takes no subscription account", agy, capfd
    )


def test_model_listing_inherits_the_actual_workspace_confinement(profile, agy, monkeypatch, capfd):
    from pathlib import Path

    from lionhub.tools import _seatbelt

    if not Path("/usr/bin/sandbox-exec").is_file():
        pytest.skip("requires the macOS process sandbox")
    monkeypatch.setattr(_seatbelt, "seatbelt_available", lambda: True)
    (profile / ".lionagi/settings.yaml").write_text("child_sandbox: {enabled: true}\n")
    (profile / "list").write_text(listing(_MATCH))
    (agy / "mode").write_text("normal")
    assert checked_profile(capfd)["availability"] == "available"


@pytest.mark.asyncio
async def test_cancelling_the_listing_reaps_the_child(profile, agy):
    import asyncio

    import psutil

    from lionhub.providers.google.gemini_code import _probe_agy_model

    (agy / "mode").write_text("wait")
    task = asyncio.create_task(_probe_agy_model("Gemini 4 Hydrogen (High)", {}))
    try:
        async with asyncio.timeout(5):
            while not (agy / "launched").exists():
                await asyncio.sleep(0.01)
        pid = int((agy / "launched").read_text())
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    # A cancel that lands while the spawn is still being registered returns at once,
    # and a retained cleanup task kills and reaps the child within five seconds.
    async with asyncio.timeout(10):
        while psutil.pid_exists(pid):
            await asyncio.sleep(0.02)


def test_incomplete_stdout_after_leader_exit_cannot_confirm_absence(
    profile, agy, monkeypatch, capfd
):
    from lionhub.providers import _cli_subprocess

    monkeypatch.setattr(_cli_subprocess, "_POST_EXIT_DRAIN_GRACE", 0.1)
    (profile / "list").write_text(listing(_OTHER))
    (agy / "mode").write_text("orphan")
    assert checked_profile(capfd)["availability"] == "unknown"
    assert (agy / "helper").exists()


def test_profile_rejects_caller_supplied_model_inventory(profile, agy, capfd):
    assert main(["--machine", "profile", "show", "reviewer", "--inventory", "models.json"]) == 0
    result = json.loads(capfd.readouterr().out)
    assert result["error"]["kind"] == "invalid_input"
    assert not (agy / "launched").exists()
