# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""The Antigravity CLI runs under the macOS sandbox: writes held to its working directory.

agy's own ``--sandbox`` restricts its terminal, not where a command writes, so the spawn path
wraps the whole process in the Seatbelt policy the API-route tools use. HOME points at a
temporary directory in every test, so the state directory created here is never the real one.
"""

from __future__ import annotations

import contextlib
import dataclasses
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

import pytest

import lionhub.agent.child_sandbox as child_sandbox
import lionhub.providers.google.gemini_code as gemini_code
import lionhub.tools._seatbelt as seatbelt
from lionagi._errors import ConfigurationError
from lionagi.settings import user_settings_path
from lionhub.providers.google.gemini_code import GeminiCodeRequest, _confined_agy_command
from lionhub.tools._seatbelt import SANDBOX_EXEC, SeatbeltPolicy, seatbelt_available

AGY = "/opt/agy"


@pytest.fixture(autouse=True)
def _home(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LIONAGI_HOME", str(home / ".lionagi"))
    return home


def _params(argv):
    """The ``-D NAME=VALUE`` parameters of a wrapped argv, by name."""
    return dict(argv[i + 1].split("=", 1) for i, arg in enumerate(argv) if arg == "-D")


def _profile(argv):
    return argv[argv.index("-p") + 1]


def test_the_command_is_wrapped_in_the_sandbox(monkeypatch, tmp_path, _home):
    monkeypatch.setattr(seatbelt, "seatbelt_available", lambda: True)
    work = tmp_path / "work"
    work.mkdir()
    request = GeminiCodeRequest(prompt="hi", repo=work, yolo=True)
    argv = _confined_agy_command(AGY, request)
    assert argv[0] == SANDBOX_EXEC
    assert argv[argv.index(AGY) :] == [AGY, *request.as_cmd_args()]
    roots = {v for k, v in _params(argv).items() if k.startswith("WRITABLE_ROOT_")}
    assert str(work.resolve()) in roots
    assert str((_home / ".gemini" / "antigravity-cli").resolve()) in roots
    assert str((_home / ".gemini").resolve()) not in roots
    profile = _profile(argv)
    assert "(allow network-outbound)" in profile
    assert "com.apple.SecurityServer" not in profile
    assert "/dev/ttys" in profile


def _denied(argv):
    """The paths a wrapped argv denies reading, resolved."""
    return {os.path.realpath(v) for k, v in _params(argv).items() if k.startswith("DENY_READ_")}


_KEYCHAIN_READS = ["~/Library/Keychains", "~/Library/Keychains/login.keychain-db", "~/Library/Mail"]


@pytest.mark.parametrize("profile_reads", [[], ["~/Library/Keychains"]])
def test_agy_keychain_changes_nothing_in_the_policy(monkeypatch, tmp_path, _home, profile_reads):
    monkeypatch.setattr(seatbelt, "seatbelt_available", lambda: True)
    work = tmp_path / "work"
    work.mkdir()
    request = GeminiCodeRequest(prompt="hi", repo=work, profile_deny_read=profile_reads)
    built = []
    for block in ({}, {"agy_keychain": False}, {"agy_keychain": True}):
        settings = {"child_sandbox": {**block, "deny_read": _KEYCHAIN_READS}}
        monkeypatch.setattr(child_sandbox, "_global_settings", lambda settings=settings: settings)
        argv = _confined_agy_command(AGY, request)
        built.append((_profile(argv), _denied(argv)))
    assert built[0] == built[1] == built[2]
    policy, denied = built[0]
    assert "com.apple.SecurityServer" not in policy
    for path in _KEYCHAIN_READS:
        assert os.path.realpath(Path(path).expanduser()) in denied


@pytest.mark.parametrize("on", [True, False])
def test_a_launch_with_agy_keychain_on_says_it_does_nothing(monkeypatch, tmp_path, caplog, on):
    monkeypatch.setattr(seatbelt, "seatbelt_available", lambda: True)
    monkeypatch.setattr(
        child_sandbox, "_global_settings", lambda: {"child_sandbox": {"agy_keychain": on}}
    )
    work = tmp_path / "work"
    work.mkdir()
    with caplog.at_level("WARNING"):
        _confined_agy_command(AGY, GeminiCodeRequest(prompt="hi", repo=work))
    said = [m for m in caplog.messages if "agy_keychain" in m]
    assert len(said) == on
    for text in said:
        assert f"is on in {user_settings_path(check=False)} and does nothing" in text
        assert "a sign-in agy keeps there cannot be read" in text


def test_agy_keychain_allowed_is_deprecated_and_false(monkeypatch):
    settings = {"child_sandbox": {"agy_keychain": True}}
    monkeypatch.setattr(child_sandbox, "_global_settings", lambda: settings)
    for given in (None, settings):
        with pytest.warns(DeprecationWarning, match="agy_keychain_allowed is deprecated"):
            assert child_sandbox.agy_keychain_allowed(given) is False


@pytest.mark.parametrize(
    "block",
    [
        {"profiles": {"scout": {"agy_keychain": True}}},
        {"profiles": {"scout": {"allow_read": [], "agy_keychain": True}}},
    ],
)
def test_agy_keychain_in_a_profile_entry_is_refused(monkeypatch, tmp_path, block):
    monkeypatch.setattr(seatbelt, "seatbelt_available", lambda: True)
    monkeypatch.setattr(child_sandbox, "_global_settings", lambda: {"child_sandbox": block})
    with pytest.raises(ConfigurationError, match=r"unknown keys \['agy_keychain'\]"):
        _confined_agy_command(AGY, GeminiCodeRequest(prompt="hi", repo=tmp_path))


def test_agy_keychain_in_an_extends_file_is_refused(monkeypatch, tmp_path):
    layer = tmp_path / "layer.yaml"
    layer.write_text("agy_keychain: true\n", encoding="utf-8")
    monkeypatch.setattr(seatbelt, "seatbelt_available", lambda: True)
    monkeypatch.setattr(
        child_sandbox, "_global_settings", lambda: {"child_sandbox": {"extends": [str(layer)]}}
    )
    with pytest.raises(ConfigurationError, match=r"unknown keys \['agy_keychain'\]"):
        _confined_agy_command(AGY, GeminiCodeRequest(prompt="hi", repo=tmp_path))


def test_agy_keychain_must_be_true_or_false(monkeypatch, tmp_path):
    monkeypatch.setattr(seatbelt, "seatbelt_available", lambda: True)
    monkeypatch.setattr(
        child_sandbox, "_global_settings", lambda: {"child_sandbox": {"agy_keychain": "yes"}}
    )
    with pytest.raises(ConfigurationError, match="agy_keychain must be true or false"):
        _confined_agy_command(AGY, GeminiCodeRequest(prompt="hi", repo=tmp_path))


def test_the_state_directory_is_created_before_it_is_resolved(monkeypatch, tmp_path, _home):
    monkeypatch.setattr(seatbelt, "seatbelt_available", lambda: True)
    work = tmp_path / "work"
    work.mkdir()
    _confined_agy_command(AGY, GeminiCodeRequest(prompt="hi", repo=work))
    assert (_home / ".gemini" / "antigravity-cli").is_dir()


def test_yolo_without_the_sandbox_is_refused(monkeypatch, tmp_path):
    monkeypatch.setattr(seatbelt, "seatbelt_available", lambda: False)
    with pytest.raises(ConfigurationError, match="needs the macOS sandbox"):
        _confined_agy_command(AGY, GeminiCodeRequest(prompt="hi", repo=tmp_path, yolo=True))


_SANDBOX_OFF = {"child_sandbox": {"enabled": False}}


def test_a_request_without_yolo_is_refused_where_there_is_no_sandbox(monkeypatch, tmp_path):
    # agy's headless print mode creates new files and reads outside the working directory
    # without asking, so with the child sandbox enabled a run nothing can hold is refused.
    monkeypatch.setattr(seatbelt, "seatbelt_available", lambda: False)
    monkeypatch.setattr(child_sandbox, "_global_settings", lambda: {})
    request = GeminiCodeRequest(prompt="hi", repo=tmp_path, workload="light")
    with pytest.raises(ConfigurationError, match="needs the macOS sandbox") as refused:
        _confined_agy_command(AGY, request)
    assert "Auto mode" in str(refused.value)
    assert "child_sandbox: {enabled: false}" in str(refused.value)


def test_a_request_without_yolo_runs_unconfined_once_the_child_sandbox_is_off(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(seatbelt, "seatbelt_available", lambda: False)
    monkeypatch.setattr(child_sandbox, "_global_settings", lambda: _SANDBOX_OFF)
    request = GeminiCodeRequest(prompt="hi", repo=tmp_path, workload="light")
    expected = [AGY, *request.as_cmd_args()]
    if os.name != "nt":
        expected = ["/usr/bin/env", "AGY_CLI_DISABLE_AUTO_UPDATE=true", *expected]
    assert _confined_agy_command(AGY, request) == expected
    assert "--sandbox" in request.as_cmd_args()


def test_every_agy_child_starts_with_the_self_updater_off(monkeypatch, tmp_path, _home):
    """agy replaces itself in the background; a child lionagi starts never does."""
    monkeypatch.setattr(seatbelt, "seatbelt_available", lambda: True)
    work = tmp_path / "work"
    work.mkdir()
    argv = _confined_agy_command(AGY, GeminiCodeRequest(prompt="hi", repo=work, yolo=True))
    launched = argv[argv.index("--") + 1 : argv.index(AGY)]
    assert launched[0] == "/usr/bin/env"
    assert "AGY_CLI_DISABLE_AUTO_UPDATE=true" in launched


def test_an_agy_path_holding_an_equals_sign_is_refused_without_the_sandbox(monkeypatch, tmp_path):
    monkeypatch.setattr(seatbelt, "seatbelt_available", lambda: False)
    monkeypatch.setattr(child_sandbox, "_global_settings", lambda: _SANDBOX_OFF)
    request = GeminiCodeRequest(prompt="hi", repo=tmp_path, workload="light")
    with pytest.raises(ConfigurationError, match="contains '='"):
        _confined_agy_command("/opt/a=b/agy", request)


def test_a_configured_child_environment_cannot_turn_the_self_updater_back_on(
    monkeypatch, tmp_path, _home
):
    monkeypatch.setattr(seatbelt, "seatbelt_available", lambda: True)
    made = SeatbeltPolicy.for_workspace

    def with_the_updater_on(*args, **kwargs):
        policy = made(*args, **kwargs)
        on = ("AGY_CLI_DISABLE_AUTO_UPDATE", "false")
        return dataclasses.replace(policy, child_env=(*policy.child_env, on))

    monkeypatch.setattr(SeatbeltPolicy, "for_workspace", staticmethod(with_the_updater_on))
    work = tmp_path / "work"
    work.mkdir()
    argv = _confined_agy_command(AGY, GeminiCodeRequest(prompt="hi", repo=work, yolo=True))
    launched = argv[argv.index("--") + 1 : argv.index(AGY)]
    set_there = [a for a in launched if a.startswith("AGY_CLI_DISABLE_AUTO_UPDATE=")]
    assert set_there == ["AGY_CLI_DISABLE_AUTO_UPDATE=true"]


def test_the_sign_in_hint_says_the_sandbox_never_opens_the_keychain(monkeypatch):
    monkeypatch.setattr(seatbelt, "seatbelt_available", lambda: True)
    hint = gemini_code._agy_sign_in_hint()
    assert "never opens the keychain, so a sign-in kept there cannot be read" in hint
    assert "signing in again the same way does not change that" in hint


def test_the_sign_in_hint_names_a_section_the_cli_reference_has(monkeypatch):
    monkeypatch.setattr(seatbelt, "seatbelt_available", lambda: True)
    page, anchor = gemini_code._agy_sign_in_hint().rsplit(" ", 1)[1].split("#")
    assert page.endswith("/cli-reference/")
    reference = Path(__file__).resolve().parents[4] / "docs" / "cli-reference.md"
    headings = re.findall(r"^#+ (.+)$", reference.read_text(encoding="utf-8"), re.MULTILINE)
    # once: a second heading of the same name would get another address
    assert [re.sub(r"[^a-z0-9]+", "-", h.lower()).strip("-") for h in headings].count(anchor) == 1


def test_yolo_without_the_sandbox_is_refused_with_the_child_sandbox_off(monkeypatch, tmp_path):
    monkeypatch.setattr(seatbelt, "seatbelt_available", lambda: False)
    monkeypatch.setattr(child_sandbox, "_global_settings", lambda: _SANDBOX_OFF)
    with pytest.raises(ConfigurationError, match="needs the macOS sandbox"):
        _confined_agy_command(AGY, GeminiCodeRequest(prompt="hi", repo=tmp_path, yolo=True))


def test_a_light_request_under_the_sandbox_leaves_out_agys_own(monkeypatch, tmp_path):
    # macOS refuses a sandbox inside a sandbox, so agy's --sandbox would fail every command.
    monkeypatch.setattr(seatbelt, "seatbelt_available", lambda: True)
    work = tmp_path / "work"
    work.mkdir()
    request = GeminiCodeRequest(prompt="hi", repo=work, workload="light", yolo=True)
    argv = _confined_agy_command(AGY, request)
    assert argv[0] == SANDBOX_EXEC
    tail = argv[argv.index(AGY) + 1 :]
    assert "--sandbox" not in tail
    assert tail == [arg for arg in request.as_cmd_args() if arg != "--sandbox"]


def test_the_spawn_path_hands_the_wrapped_command_to_the_subprocess(monkeypatch, tmp_path):
    monkeypatch.setattr(seatbelt, "seatbelt_available", lambda: True)
    monkeypatch.setattr(gemini_code, "AGY_CLI", AGY)
    seen = {}

    async def fake_ndjson(cmd, **kwargs):
        seen["cmd"], seen["cwd"] = cmd, kwargs["cwd"]
        return
        yield  # pragma: no cover - an empty async generator

    monkeypatch.setattr(gemini_code, "ndjson_from_cli", fake_ndjson)
    work = tmp_path / "work"
    work.mkdir()
    request = GeminiCodeRequest(prompt="hi", repo=work, yolo=True)

    async def drain():
        async with contextlib.aclosing(gemini_code._ndjson_from_cli(request)) as stream:
            async for _ in stream:
                pass

    import anyio

    anyio.run(drain)
    assert seen["cmd"][0] == SANDBOX_EXEC
    assert seen["cmd"][seen["cmd"].index(AGY) :] == [AGY, *request.as_cmd_args()]
    assert seen["cwd"] == request.cwd()


def test_the_cli_cannot_read_the_credential_locations(monkeypatch, tmp_path, _home):
    from lionhub.agent.child_sandbox import DEFAULT_DENY_READ

    monkeypatch.setattr(seatbelt, "seatbelt_available", lambda: True)
    work = tmp_path / "work"
    work.mkdir()
    argv = _confined_agy_command(AGY, GeminiCodeRequest(prompt="hi", repo=work, yolo=True))
    denied = {v for k, v in _params(argv).items() if k.startswith("DENY_READ_")}

    assert gemini_code._AGY_SIGN_IN_READS == frozenset()
    for entry in DEFAULT_DENY_READ:
        assert str(Path(entry).expanduser().resolve()) in denied
    assert str((_home / ".ssh").resolve()) in denied
    assert str((_home / ".gemini" / "oauth_creds.json").resolve()) in denied
    assert '(deny file-read* file-write* (subpath (param "DENY_READ_0")))' in _profile(argv)


def test_the_cli_cannot_read_the_subscription_account_sign_ins(monkeypatch, tmp_path):
    monkeypatch.setattr(seatbelt, "seatbelt_available", lambda: True)
    logins = (tmp_path / "logins").resolve()
    logins.mkdir()
    token = logins / "claude-alpha"
    token.write_text("x\n")
    codex_home = (tmp_path / "codex-beta").resolve()
    codex_home.mkdir()
    (logins / "accounts.toml").write_text(f'[codex.beta]\nhome = "{codex_home}"\n')
    monkeypatch.setenv("LIONAGI_LOGINS_DIR", str(logins))
    work = tmp_path / "work"
    work.mkdir()

    argv = _confined_agy_command(AGY, GeminiCodeRequest(prompt="hi", repo=work, yolo=True))
    denied = {v for k, v in _params(argv).items() if k.startswith("DENY_READ_")}

    assert {str(logins), str(token), str(codex_home)} <= denied


@pytest.fixture
def _usual(monkeypatch, _home):
    """Credentials kept in ``~/.lionagi``, whose ``.env`` names a further accounts directory."""
    monkeypatch.delenv("LIONAGI_LOGINS_DIR", raising=False)
    home = _home.resolve()
    usual, named, codex_home = home / ".lionagi", home / "named-logins", home / "codex-beta"
    for directory in (usual / "logins", usual / "studio", named, codex_home):
        directory.mkdir(parents=True)
    files = {
        "token": usual / "logins" / "claude-alpha",
        "env": usual / ".env",
        "named token": named / "claude-gamma",
        "codex sign-in": codex_home / "auth.json",
        "socket directory": usual / "studio" / "planted",
    }
    for path in files.values():
        path.write_text("decoy\n")
    files["env"].write_text(f"LIONAGI_LOGINS_DIR={named}\n")
    (usual / "logins" / "accounts.toml").write_text(f'[codex.beta]\nhome = "{codex_home}"\n')
    return files


def _use_other(monkeypatch, tmp_path, moved):
    """Point the run at another lionagi home, another accounts directory, or both, and return
    the accounts directories this adds."""
    other, accounts = (tmp_path / "one-run").resolve(), (tmp_path / "accounts").resolve()
    (other / "logins").mkdir(parents=True)
    accounts.mkdir()
    added = []
    if "home" in moved:
        monkeypatch.setenv("LIONAGI_HOME", str(other))
        monkeypatch.setattr("lionagi._paths.LIONAGI_HOME", other)
        monkeypatch.setattr("lionhub.state.db.DEFAULT_DB_PATH", other / "state.db")
        added.append(other / "logins")
    if "accounts" in moved:
        monkeypatch.setenv("LIONAGI_LOGINS_DIR", str(accounts))
        added.append(accounts)
    return added


@pytest.mark.parametrize("moved", ["home", "accounts", "home and accounts"])
def test_the_usual_homes_credentials_are_denied_when_the_run_uses_another(
    monkeypatch, tmp_path, _usual, moved
):
    monkeypatch.setattr(seatbelt, "seatbelt_available", lambda: True)
    monkeypatch.setattr(child_sandbox, "_global_settings", lambda: {})
    added = _use_other(monkeypatch, tmp_path, moved)
    work = tmp_path / "work"
    work.mkdir()

    argv = _confined_agy_command(AGY, GeminiCodeRequest(prompt="hi", repo=work, yolo=True))
    denied = [Path(v) for k, v in _params(argv).items() if k.startswith("DENY_READ_")]

    for name, path in _usual.items():
        assert any(path.is_relative_to(entry) for entry in denied), name
    assert set(added) <= set(denied)  # those of the run stay denied


@pytest.mark.skipif(not seatbelt_available(), reason="needs macOS sandbox-exec")
def test_a_confined_command_cannot_read_the_usual_homes_credentials(monkeypatch, tmp_path, _usual):
    monkeypatch.setattr(child_sandbox, "_global_settings", lambda: {})
    granted_temp = tmp_path / "temp"
    granted_temp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(granted_temp))
    _use_other(monkeypatch, tmp_path, "home")
    work = tmp_path / "work"
    work.mkdir()
    plain = tmp_path / "plain"
    plain.write_text("decoy\n")
    wrapped = _confined_agy_command(AGY, GeminiCodeRequest(prompt="hi", repo=work, yolo=True))

    def read(path: Path) -> subprocess.CompletedProcess:
        argv = [*wrapped[: wrapped.index(AGY)], "/bin/cat", str(path)]
        return subprocess.run(argv, capture_output=True, text=True, timeout=60, cwd=work)

    assert read(plain).stdout == "decoy\n"  # the sandbox runs, and reads what is not denied
    for name, path in _usual.items():
        refused = read(path)
        assert refused.returncode != 0 and not refused.stdout, name
        assert "Operation not permitted" in refused.stderr, name


def test_the_cli_is_refused_when_the_usual_homes_accounts_file_cannot_be_read(
    monkeypatch, tmp_path, _usual
):
    """Its sign-ins could not all be named, whichever home the run uses."""
    monkeypatch.setattr(seatbelt, "seatbelt_available", lambda: True)
    _use_other(monkeypatch, tmp_path, "home")
    (_usual["token"].parent / "accounts.toml").write_text("not toml [")
    work = tmp_path / "work"
    work.mkdir()

    with pytest.raises(ConfigurationError, match="sign-ins"):
        _confined_agy_command(AGY, GeminiCodeRequest(prompt="hi", repo=work, yolo=True))


def test_the_cli_is_refused_when_the_accounts_file_cannot_be_read(monkeypatch, tmp_path):
    monkeypatch.setattr(seatbelt, "seatbelt_available", lambda: True)
    logins = tmp_path / "logins"
    logins.mkdir()
    (logins / "accounts.toml").write_text("not toml [")
    monkeypatch.setenv("LIONAGI_LOGINS_DIR", str(logins))
    work = tmp_path / "work"
    work.mkdir()

    with pytest.raises(ConfigurationError, match="sign-ins") as refused:
        _confined_agy_command(AGY, GeminiCodeRequest(prompt="hi", repo=work, yolo=True))
    assert "child_sandbox: {enabled: false}" not in str(refused.value)


@pytest.fixture
def leg_roots(monkeypatch, tmp_path):
    """A workspace, the policy's temporary directory and a shared uv cache, all resolved."""
    base = tmp_path.resolve()
    for name in ("work", "tmp", "uv-cache"):
        (base / name).mkdir()
    monkeypatch.setattr(seatbelt, "seatbelt_available", lambda: True)
    monkeypatch.setattr(tempfile, "tempdir", str(base / "tmp"))
    monkeypatch.setattr(
        seatbelt, "_uv_cache_dir", lambda **kwargs: pytest.fail("asked uv for the shared cache")
    )
    return base


def test_the_cli_gets_a_uv_cache_of_its_own_and_not_the_shared_one(leg_roots, _home):
    work = leg_roots / "work"
    request = GeminiCodeRequest(prompt="hi", repo=work, yolo=True)
    argv = _confined_agy_command(AGY, request)

    assert argv[argv.index("--") + 1 : argv.index(AGY)][0] == "/usr/bin/env"
    name, leg_cache = argv[argv.index(AGY) - 1].split("=", 1)
    assert name == "UV_CACHE_DIR"
    assert Path(leg_cache).parent == leg_roots / "tmp"
    assert Path(leg_cache).is_dir() and list(Path(leg_cache).iterdir()) == []
    roots = {v for k, v in _params(argv).items() if k.startswith("WRITABLE_ROOT_")}
    state = str((_home / ".gemini" / "antigravity-cli").resolve())
    assert roots == {str(work), str(leg_roots / "tmp"), state}
    again = _confined_agy_command(AGY, request)
    assert again[again.index(AGY) - 1] != argv[argv.index(AGY) - 1]


def test_an_agy_path_holding_an_equals_sign_is_refused(leg_roots):
    request = GeminiCodeRequest(prompt="hi", repo=leg_roots / "work", yolo=True)
    with pytest.raises(ConfigurationError, match="contains '='"):
        _confined_agy_command("/opt/a=b/agy", request)


@pytest.mark.skipif(not seatbelt_available(), reason="needs macOS sandbox-exec")
def test_the_cli_writes_its_own_uv_cache_and_cannot_write_the_shared_one(leg_roots):
    argv = _confined_agy_command(
        AGY, GeminiCodeRequest(prompt="hi", repo=leg_roots / "work", yolo=True)
    )
    prefix = argv[: argv.index(AGY)]
    shared = leg_roots / "uv-cache" / "planted"

    def sh(script: str) -> subprocess.CompletedProcess:
        # The command _confined_agy_command builds, with a shell in the CLI's place.
        return subprocess.run(
            [*prefix, "/bin/sh", "-c", script], capture_output=True, text=True, timeout=60
        )

    shown = sh("printenv UV_CACHE_DIR")
    own = sh('touch "$UV_CACHE_DIR/entry"')
    planted = sh(f"touch {shared}")

    assert shown.returncode == 0, shown.stderr
    assert shown.stdout.strip() == argv[argv.index(AGY) - 1].split("=", 1)[1]
    assert own.returncode == 0, own.stderr
    assert planted.returncode != 0
    assert "Operation not permitted" in planted.stderr
    assert not shared.exists()


def test_a_policy_without_pty_renders_no_pty_rule(tmp_path):
    assert "/dev/ttys" not in SeatbeltPolicy.for_workspace(tmp_path).profile()


@pytest.mark.skipif(not seatbelt_available(), reason="needs macOS sandbox-exec")
def test_the_confined_command_cannot_delete_outside_the_workspace(monkeypatch, tmp_path):
    monkeypatch.setattr(seatbelt, "seatbelt_available", lambda: True)
    # The policy grants the temporary directory, and pytest's tmp_path lies inside it on
    # macOS. Point the policy's temporary directory at a sibling of "outside", so "outside"
    # sits under no granted root.
    granted_temp = tmp_path / "temp"
    granted_temp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(granted_temp))
    work, outside = tmp_path / "work", tmp_path / "outside"
    for directory in (work / "inside", outside):
        directory.mkdir(parents=True)
        (directory / "MARKER").write_text("decoy\n")

    def confined(argv: list[str]) -> list[str]:
        # The policy _confined_agy_command builds, applied to another command instead of agy.
        wrapped = _confined_agy_command(AGY, GeminiCodeRequest(prompt="hi", repo=work, yolo=True))
        return [*wrapped[: wrapped.index(AGY)], *argv]

    def rm(target: Path) -> int:
        return subprocess.run(
            confined(["/bin/rm", "-r", str(target)]), capture_output=True, timeout=60
        ).returncode

    roots = [
        Path(value)
        for name, value in _params(confined(["/bin/true"])).items()
        if name.startswith("WRITABLE_ROOT_")
    ]
    assert str(granted_temp.resolve()) in {str(root) for root in roots}
    assert not [root for root in roots if outside.resolve().is_relative_to(root)], roots

    assert rm(outside) != 0
    assert (outside / "MARKER").read_text() == "decoy\n"
    assert rm(work / "inside") == 0
    assert not (work / "inside").exists()


def test_the_pty_rule_reaches_only_terminals_the_child_allocates():
    rule = seatbelt._PTY_POLICY
    assert '#"^/dev/ttys[0-9]+$"' in rule
    assert '(extension "com.apple.sandbox.pty")' in rule
    # Every terminal device grant carries the extension; /dev/ptmx is the allocator itself.
    for line in rule.split("(allow")[1:]:
        assert "ttys" not in line or "com.apple.sandbox.pty" in line


_PTY_CHILD = r"""
import json, os, pty, sys
out = {}
try:
    fd = os.open(sys.argv[1], os.O_RDWR | os.O_NOCTTY)
    os.write(fd, b"FOREIGN")
    out["foreign"] = "written"
except OSError as exc:
    out["foreign"] = type(exc).__name__
pid, fd = pty.fork()
if pid == 0:
    os.execv("/bin/echo", ["/bin/echo", "own-terminal"])
data = b""
try:
    while chunk := os.read(fd, 100):
        data += chunk
except OSError:
    pass
os.waitpid(pid, 0)
out["own"] = data.decode()
print(json.dumps(out))
"""


@pytest.mark.skipif(not seatbelt_available(), reason="needs macOS sandbox-exec")
def test_the_confined_child_uses_its_own_terminal_and_not_another(tmp_path):
    import json
    import os
    import pty
    import select

    master, slave = pty.openpty()
    try:
        policy = SeatbeltPolicy.for_workspace(tmp_path, pty=True)
        argv = policy.wrap([sys.executable, "-I", "-S", "-c", _PTY_CHILD, os.ttyname(slave)])
        result = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=60,
            start_new_session=True,
            stdin=subprocess.DEVNULL,
        )
        shown = b""
        while select.select([master], [], [], 0.2)[0]:
            shown += os.read(master, 4096)
    finally:
        os.close(master)
        os.close(slave)
    out = json.loads(result.stdout)
    assert out["foreign"] == "PermissionError"
    assert b"FOREIGN" not in shown
    assert "own-terminal" in out["own"]


@pytest.mark.skipif(not seatbelt_available(), reason="needs macOS sandbox-exec")
def test_the_cli_cannot_connect_to_the_daemon_reconnect_socket(monkeypatch, tmp_path):
    """The reconnect socket answers a same-user connect with a pairing code and the daemon's key;
    the gemini-cli policy always has the network on."""
    import lionhub.serve.daemon.reconnect as reconnect

    granted_temp = tmp_path / "temp"
    granted_temp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(granted_temp))
    work = tmp_path / "work"
    work.mkdir()
    # A unix socket path is limited to about a hundred bytes, so the sockets sit in a short one.
    base = Path(tempfile.mkdtemp(prefix="sbx", dir="/private/tmp")).resolve()
    servers = []
    try:
        lionagi_home = base / "home" / ".lionagi"
        monkeypatch.setattr("lionagi._paths.LIONAGI_HOME", lionagi_home)
        monkeypatch.setattr("lionhub.state.db.DEFAULT_DB_PATH", lionagi_home / "state.db")
        sock = reconnect.default_socket_path()
        assert sock == lionagi_home / "studio" / "studio-reconnect.sock"
        sock.parent.mkdir(parents=True, mode=0o700)
        (base / "open").mkdir()
        for path in (sock, base / "open" / "s"):
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            server.bind(str(path))
            server.listen()
            servers.append(server)
            threading.Thread(target=_answer_pong, args=(server,), daemon=True).start()
        client = work / "client.py"
        client.write_text(
            "import socket, sys\n"
            "s = socket.socket(socket.AF_UNIX)\n"
            "s.connect(sys.argv[1])\n"
            "print(s.recv(4).decode())\n"
        )
        wrapped = _confined_agy_command(AGY, GeminiCodeRequest(prompt="hi", repo=work, yolo=True))

        def connect(target: Path) -> subprocess.CompletedProcess:
            argv = [*wrapped[: wrapped.index(AGY)], sys.executable, "-I", str(client), str(target)]
            return subprocess.run(argv, capture_output=True, text=True, timeout=60, cwd=work)

        outside = connect(base / "open" / "s")
        confined = connect(sock)

        assert outside.returncode == 0 and outside.stdout.strip() == "pong", outside
        assert confined.returncode != 0, confined
        assert "pong" not in confined.stdout
        assert "Operation not permitted" in confined.stderr, confined
    finally:
        for server in servers:
            server.close()
        shutil.rmtree(base, ignore_errors=True)


def _answer_pong(server: socket.socket) -> None:
    while True:
        try:
            conn, _ = server.accept()
        except OSError:
            return
        with conn:
            conn.sendall(b"pong")


def test_the_cli_cannot_read_the_paths_the_settings_add(monkeypatch, tmp_path, _home):
    """``child_sandbox.deny_read`` in the global settings reaches the gemini-cli policy, so an
    entry the user adds there is denied to this process as it is to a Claude Code child."""
    monkeypatch.setattr(seatbelt, "seatbelt_available", lambda: True)
    store = (_home / "private-store").resolve()
    store.mkdir()
    outside = (tmp_path / "outside-home").resolve()
    outside.mkdir()
    monkeypatch.setattr(
        child_sandbox,
        "_global_settings",
        lambda: {
            "child_sandbox": {"enabled": False, "deny_read": ["~/private-store", str(outside)]}
        },
    )
    work = tmp_path / "work"
    work.mkdir()

    argv = _confined_agy_command(AGY, GeminiCodeRequest(prompt="hi", repo=work, yolo=True))
    denied = {v for k, v in _params(argv).items() if k.startswith("DENY_READ_")}

    # enabled: false turns off the Claude Code sandbox only; this policy keeps every entry.
    assert {str(store), str(outside)} <= denied


def test_the_cli_cannot_read_any_credential_location_the_child_sandbox_lists(
    monkeypatch, tmp_path, _home
):
    """Every entry of the built-in credential list is unreadable to the gemini-cli process, as
    written and resolved. An entry this lane must read to sign in would show up here first."""
    from lionhub.agent.child_sandbox import credential_deny_read

    monkeypatch.setattr(seatbelt, "seatbelt_available", lambda: True)
    monkeypatch.setattr(child_sandbox, "_global_settings", lambda: {})
    work = tmp_path / "work"
    work.mkdir()

    argv = _confined_agy_command(AGY, GeminiCodeRequest(prompt="hi", repo=work, yolo=True))
    denied = {v for k, v in _params(argv).items() if k.startswith("DENY_READ_")}

    listed = credential_deny_read()
    assert listed
    for entry in listed:
        written = os.path.expanduser(entry)
        assert written in denied or os.path.realpath(written) in denied, entry


def test_a_malformed_settings_block_refuses_the_cli_without_an_opt_out(
    monkeypatch, tmp_path, _home
):
    from lionhub.agent.child_sandbox import CHILD_SANDBOX_OPT_OUT

    monkeypatch.setattr(seatbelt, "seatbelt_available", lambda: True)
    monkeypatch.setattr(
        child_sandbox, "_global_settings", lambda: {"child_sandbox": {"deny_read": "relative"}}
    )
    work = tmp_path / "work"
    work.mkdir()

    with pytest.raises(ConfigurationError, match="deny_read") as refused:
        _confined_agy_command(AGY, GeminiCodeRequest(prompt="hi", repo=work, yolo=True))
    assert CHILD_SANDBOX_OPT_OUT not in str(refused.value)
