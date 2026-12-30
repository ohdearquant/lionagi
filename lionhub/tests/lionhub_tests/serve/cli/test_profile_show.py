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
    assert result["data"]["cli_model"]["name"] == "Gemini Hydrogen (High)"
    assert result["data"]["cli_model"]["availability"] == "unknown"
    assert result["data"]["cli_model"]["reason"] == "the Antigravity CLI 'agy' was not found"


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
        '  fail-noisy) echo "signed in as account-marker-7f3a" >&2; cat "$HOME/list"; exit 2 ;;\n'
        '  warning) echo "synthetic diagnostic" >&2 ;;\n'
        # A process of the CLI's group that outlives it and holds none of its pipes.
        "  helper|helper-warning)\n"
        "    sleep 30 </dev/null >/dev/null 2>&1 & echo $! > helper\n"
        "    n=0\n"
        '    while test ! -f observed && test "$n" -lt 500; do n=$((n+1)); sleep 0.01; done\n'
        '    if test "$(cat mode)" = helper-warning; then echo "synthetic diagnostic" >&2; fi ;;\n'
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


_MATCH = {"id": "hydrogen-high", "label": "Gemini Hydrogen (High)"}
_OTHER = {"id": "hydrogen-low", "label": "Gemini Hydrogen (Low)"}


_UNREAD = "what the CLI printed is not a complete, recognized model list"


@pytest.mark.parametrize(
    ("mode", "listing", "availability", "reason"),
    [
        ("normal", listing(_MATCH), "available", "the account's model list names it"),
        ("normal", listing(_OTHER), "unavailable", "read now, does not name it"),
        ("normal", listing({"id": "Gemini Hydrogen (High)"}), "available", "names it"),
        ("normal", listing(), "unknown", _UNREAD),
        ("normal", listing(_MATCH, {}), "unknown", _UNREAD),
        ("normal", listing(_OTHER, next_page_token="more"), "unknown", _UNREAD),
        ("normal", listing(_OTHER, status="ERROR"), "unknown", _UNREAD),
        ("normal", listing(_OTHER, name="agents"), "unknown", _UNREAD),
        ("normal", listing(_OTHER)[:-1], "unknown", _UNREAD),
        ("normal", listing(_OTHER) + "trailing notice", "unknown", _UNREAD),
        ("normal", "", "unknown", _UNREAD),
        ("normal", "The account needs to log in\n", "unknown", _UNREAD),
        (
            "fail",
            listing(_MATCH),
            "unknown",
            "the model listing failed (the CLI exited with status 1)",
        ),
        # agy reports progress on its standard error: a complete listing is read anyway.
        ("warning", listing(_OTHER), "unavailable", "read now, does not name it"),
        ("warning", listing(_MATCH), "available", "the account's model list names it"),
        ("warning", listing(_MATCH, status="ERROR"), "unknown", "wrote to its standard error"),
        ("normal", listing(_MATCH, {"id": "x" * 65537}), "unknown", "more than 64 KiB"),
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
        "diagnostic-names-it",
        "diagnostic-unread",
        "oversize",
    ),
)
def test_checked_model_uses_only_complete_account_output(
    profile, agy, capfd, mode, listing, availability, reason
):
    (profile / "list").write_text(listing)
    (agy / "mode").write_text(mode)
    checked = checked_profile(capfd)
    assert checked["availability"] == availability
    assert reason in checked["reason"]
    assert (agy / "launched").exists()


def test_a_failed_listing_reports_its_status_and_none_of_what_the_cli_wrote(profile, agy, capfd):
    (profile / "list").write_text(listing(_MATCH))
    (agy / "mode").write_text("fail-noisy")
    checked = checked_profile(capfd)
    assert checked["availability"] == "unknown"
    # The CLI's standard error can name the signed-in account, so none of it is passed on.
    assert checked["reason"] == "the model listing failed (the CLI exited with status 2)"


@pytest.mark.parametrize(
    ("mode", "rows", "reason"),
    [
        ("helper", [_MATCH, {"id": "x" * 65537}], "more than 64 KiB"),
        ("helper-warning", [], "wrote to its standard error"),
    ],
    ids=["oversize", "diagnostic"],
)
def test_a_listing_refused_unread_leaves_no_process_of_its_group(
    profile, agy, capfd, mode, rows, reason, monkeypatch
):
    import asyncio
    import time

    import psutil

    from lionagi.ln._proc import GroupLaunch

    helper = None
    exec_error = GroupLaunch.exec_error

    async def report_after_reap(launch):
        # Hold the exec report until the CLI is gone. Its real helper remains
        # in the group, but a first observation at that point is too late.
        nonlocal helper
        error = await exec_error(launch)
        if error is not None:
            return error
        async with asyncio.timeout(5):
            path = agy / "helper"
            while not path.exists() or not (pid := path.read_text().strip()):
                await asyncio.sleep(0.01)
            leader = psutil.Process(int((agy / "launched").read_text()))
            child = psutil.Process(int(pid))
            assert child.ppid() == leader.pid
            helper = child
            (agy / "observed").touch()
            while leader.is_running():
                await asyncio.sleep(0.01)
        return None

    def ended() -> bool:
        # Track the process observed before the CLI exited, even if its pid
        # has since been reused. A dead helper can remain an unreaped zombie.
        try:
            return not helper.is_running() or helper.status() == psutil.STATUS_ZOMBIE
        except psutil.NoSuchProcess:
            return True

    monkeypatch.setattr(GroupLaunch, "exec_error", report_after_reap)
    (profile / "list").write_text(listing(*rows))
    (agy / "mode").write_text(mode)
    try:
        checked = checked_profile(capfd)
        assert (checked["availability"], reason in checked["reason"]) == ("unknown", True)
        assert helper is not None
        deadline = time.monotonic() + 5
        while not ended() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ended()
    finally:
        if helper is not None and not ended():
            try:
                helper.kill()
            except psutil.NoSuchProcess:
                pass


def test_plain_profile_does_not_start_cli(profile, agy, capfd):
    assert main(["profile", "show", "reviewer"]) == 0
    shown = capfd.readouterr().out
    assert "Gemini Hydrogen (High)" in shown
    assert "not_checked" in shown
    assert not (agy / "launched").exists()


def test_timeout_reaps_model_listing_child(profile, agy, monkeypatch, capfd):
    import psutil

    from lionhub.providers.google import gemini_code

    (agy / "mode").write_text("wait")
    monkeypatch.setattr(gemini_code, "_MODEL_LIST_TIMEOUT", 0.5)
    checked = checked_profile(capfd)
    assert checked["availability"] == "unknown"
    assert checked["reason"] == "the model listing did not finish within 0.5 seconds"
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
    task = asyncio.create_task(_probe_agy_model("Gemini Hydrogen (High)", {}))
    try:
        async with asyncio.timeout(5):
            # the file is there before its pid is
            path = agy / "launched"
            while not path.exists() or not (written := path.read_text().strip()):
                await asyncio.sleep(0.01)
        pid = int(written)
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


# A codex profile is checked as `li agent` checks a new codex run


@pytest.fixture
def codex(profile, tmp_path, monkeypatch):
    """A signed-in codex home as this process's own, and the fake CLI as the codex binary."""
    import lionhub.providers.openai.codex as codex_mod

    from ...providers.test_model_availability import write_fake_codex

    home = tmp_path / "codex-home"
    home.mkdir()
    (home / "config.toml").write_text("")
    (home / "auth.json").write_text("{}")
    monkeypatch.setattr(codex_mod, "CODEX_CLI", str(write_fake_codex(tmp_path / "codex")))
    monkeypatch.setenv("CODEX_HOME", str(home))
    return home.resolve()


def _codex_profile(model: str, directory=None, **keys: str) -> None:
    from pathlib import Path

    directory = directory or Path.cwd() / ".lionagi" / "agents"
    directory.mkdir(parents=True, exist_ok=True)
    lines = [f"model: {model}", *(f"{key}: {value}" for key, value in keys.items())]
    (directory / "coder.md").write_text("---\n" + "\n".join(lines) + "\n---\n")


def _checked_codex(capfd) -> dict:
    assert main(["--machine", "profile", "show", "coder", "--check-availability"]) == 0
    packet = json.loads(capfd.readouterr().out)
    assert packet["ok"], packet
    return packet["data"]["cli_model"]


@pytest.mark.parametrize(
    ("model", "availability", "said"),
    [
        ("gpt-listed", "available", "model list names it"),
        ("gpt-hidden", "available", "model list names it"),
        ("gpt-other", "unavailable", "names 2 models and not this one"),
    ],
    ids=["listed", "hidden", "absent"],
)
def test_a_codex_profile_is_checked_against_the_accounts_list(
    codex, capfd, model, availability, said
):
    _codex_profile(f"codex/{model}")
    checked = _checked_codex(capfd)
    assert (checked["name"], checked["availability"]) == (model, availability)
    assert said in checked["reason"]
    assert (codex / "calls").read_text() == "debug models\n"


def test_a_codex_home_with_no_sign_in_is_unknown_and_not_asked(codex, capfd):
    (codex / "auth.json").unlink()
    _codex_profile("codex/gpt-listed")
    checked = _checked_codex(capfd)
    assert checked["availability"] == "unknown"
    assert "no sign-in" in checked["reason"]
    assert not (codex / "calls").exists()


def test_a_config_profile_is_checked_as_the_model_and_provider_it_resolves_to(codex, capfd):
    (codex / "routed.config.toml").write_text(
        'model = "vendor/routed-model"\nmodel_provider = "openrouter"\n'
    )
    _codex_profile("codex/routed")
    checked = _checked_codex(capfd)
    assert (checked["name"], checked["availability"]) == ("vendor/routed-model", "unknown")
    assert "model provider 'openrouter'" in checked["reason"]
    assert not (codex / "calls").exists()


def test_a_config_profile_that_cannot_be_read_is_unknown(codex, capfd):
    (codex / "broken.config.toml").write_text("model = [unterminated\n")
    _codex_profile("codex/broken")
    checked = _checked_codex(capfd)
    assert (checked["name"], checked["availability"]) == ("broken", "unknown")
    assert "could not be read" in checked["reason"]
    assert not (codex / "calls").exists()


def test_the_codex_home_the_profile_names_is_the_one_asked(codex, profile, tmp_path, capfd):
    """The profile's own codex home decides, not this process's."""
    (codex / "auth.json").unlink()
    other = tmp_path / "codex-two"
    other.mkdir()
    (other / "config.toml").write_text("")
    (other / "auth.json").write_text("{}")
    _codex_profile(
        "codex/gpt-listed", profile / ".lionagi" / "agents", codex_home=str(other.resolve())
    )
    checked = _checked_codex(capfd)
    assert checked["availability"] == "available"
    assert (other / "calls").read_text() == "debug models\n"
    assert not (codex / "calls").exists()


def test_the_text_report_gives_the_reason(codex, capfd):
    _codex_profile("codex/gpt-other")
    assert main(["profile", "show", "coder", "--check-availability"]) == 0
    shown = capfd.readouterr().out
    assert "CLI model: gpt-other" in shown
    assert "Account availability: unavailable" in shown
    assert "Reason: the account's model list, fetched now, names 2 models" in shown


def test_a_profile_on_no_cli_account_says_no_check_applies(profile, capfd):
    (profile.parent / "repo" / ".lionagi" / "agents" / "api.md").write_text(
        "---\nmodel: openai/gpt-4.1-mini\n---\n"
    )
    assert main(["--machine", "profile", "show", "api", "--check-availability"]) == 0
    packet = json.loads(capfd.readouterr().out)
    assert packet["ok"], packet
    checked = packet["data"]["cli_model"]
    assert (checked["name"], checked["availability"]) == (None, "not_applicable")
    assert "signed-in account" in checked["reason"]
    assert main(["profile", "show", "api", "--check-availability"]) == 0
    shown = capfd.readouterr().out
    assert "CLI model: none" in shown
    assert "Account availability: not_applicable" in shown


def test_a_claude_code_profile_is_unknown_with_the_reason_a_run_gives(profile, capfd):
    (profile.parent / "repo" / ".lionagi" / "agents" / "claude.md").write_text(
        "---\nmodel: claude_code/sonnet\n---\n"
    )
    assert main(["--machine", "profile", "show", "claude", "--check-availability"]) == 0
    packet = json.loads(capfd.readouterr().out)
    assert packet["ok"], packet
    checked = packet["data"]["cli_model"]
    assert (checked["name"], checked["availability"]) == ("sonnet", "unknown")
    assert "no command that lists an account's models" in checked["reason"]


def test_a_codex_profile_shown_without_the_flag_does_not_start_the_cli(codex, capfd):
    _codex_profile("codex/gpt-listed")
    assert main(["--machine", "profile", "show", "coder"]) == 0
    packet = json.loads(capfd.readouterr().out)
    assert packet["ok"], packet
    assert "cli_model" not in packet["data"]
    assert not (codex / "calls").exists()
