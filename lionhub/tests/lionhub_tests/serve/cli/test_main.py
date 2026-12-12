# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Tests for lionhub.serve.cli.main — _handle_play_shortcut."""

import json
import subprocess
import sys

import pytest
import yaml

from lionagi._feature_errors import MissingFeatureError
from lionhub.orchestration.job import EXIT_CODE_ENVIRONMENT_ERROR
from lionhub.serve.cli.main import _handle_play_shortcut, main
from lionhub.state.lifecycle.callbacks import DEFAULT_TERMINAL_CALLBACKS


def test_main_resolves_notify_settings_project_dir_from_cwd_flag(monkeypatch):
    """`li <cmd> --cwd DIR ...` must resolve notify.on_terminal against DIR's
    own .lionagi/settings.yaml, not the shell's own cwd -- the bootstrap
    call happens before argparse has parsed --cwd for any subcommand, so
    main() pre-scans argv for it the same way it already does for -v."""
    calls: list[dict] = []

    def _spy(*, project_dir=None):
        calls.append({"project_dir": project_dir})
        return False

    monkeypatch.setattr(
        "lionhub.state.lifecycle.notify_settings.register_settings_terminal_callback",
        _spy,
    )
    main(["skill", "--cwd", "/some/project", "definitely-not-a-real-skill-xyz"])
    assert calls == [{"project_dir": "/some/project"}]


def test_main_resolves_notify_settings_project_dir_from_cwd_equals_form(monkeypatch):
    calls: list[dict] = []

    def _spy(*, project_dir=None):
        calls.append({"project_dir": project_dir})
        return False

    monkeypatch.setattr(
        "lionhub.state.lifecycle.notify_settings.register_settings_terminal_callback",
        _spy,
    )
    main(["skill", "--cwd=/other/project", "definitely-not-a-real-skill-xyz"])
    assert calls == [{"project_dir": "/other/project"}]


def test_main_resolves_notify_settings_project_dir_last_of_repeated_cwd_flags(monkeypatch):
    """`--cwd /a --cwd /b` must resolve against /b -- argparse itself honors the
    last occurrence of a repeated flag, so the pre-argparse notify-bootstrap scan
    must mirror that precedence instead of taking the first match."""
    calls: list[dict] = []

    def _spy(*, project_dir=None):
        calls.append({"project_dir": project_dir})
        return False

    monkeypatch.setattr(
        "lionhub.state.lifecycle.notify_settings.register_settings_terminal_callback",
        _spy,
    )
    main(
        [
            "skill",
            "--cwd",
            "/a",
            "--cwd",
            "/b",
            "definitely-not-a-real-skill-xyz",
        ]
    )
    assert calls == [{"project_dir": "/b"}]


def test_main_resolves_notify_settings_project_dir_last_of_mixed_cwd_forms(monkeypatch):
    """Mixed `--cwd DIR` / `--cwd=DIR` forms still resolve to whichever occurs
    last in argv, regardless of which form it uses."""
    calls: list[dict] = []

    def _spy(*, project_dir=None):
        calls.append({"project_dir": project_dir})
        return False

    monkeypatch.setattr(
        "lionhub.state.lifecycle.notify_settings.register_settings_terminal_callback",
        _spy,
    )
    main(
        [
            "skill",
            "--cwd=/a",
            "--cwd",
            "/b",
            "definitely-not-a-real-skill-xyz",
        ]
    )
    assert calls == [{"project_dir": "/b"}]

    calls.clear()
    main(
        [
            "skill",
            "--cwd",
            "/a",
            "--cwd=/b",
            "definitely-not-a-real-skill-xyz",
        ]
    )
    assert calls == [{"project_dir": "/b"}]


def test_main_notify_settings_project_dir_none_without_cwd_flag(monkeypatch):
    calls: list[dict] = []

    def _spy(*, project_dir=None):
        calls.append({"project_dir": project_dir})
        return False

    monkeypatch.setattr(
        "lionhub.state.lifecycle.notify_settings.register_settings_terminal_callback",
        _spy,
    )
    main(["skill", "definitely-not-a-real-skill-xyz"])
    assert calls == [{"project_dir": None}]


def test_main_notify_settings_ignores_cwd_after_end_of_options_sentinel(monkeypatch):
    """A literal '--cwd VALUE' occurring only after '--' (e.g. inside a
    scheduled action_prompt's free-form text) must not be picked up, mirroring
    the existing -v/--verbose sentinel-respecting scan."""
    calls: list[dict] = []

    def _spy(*, project_dir=None):
        calls.append({"project_dir": project_dir})
        return False

    monkeypatch.setattr(
        "lionhub.state.lifecycle.notify_settings.register_settings_terminal_callback",
        _spy,
    )
    main(["skill", "definitely-not-a-real-skill-xyz", "--", "--cwd", "/should/not/be/used"])
    assert calls == [{"project_dir": None}]


@pytest.mark.parametrize(
    "filter_value",
    [
        "session",
        {"unexpected": True},
        {"kinds": 0},
        {"kinds": ["not-a-terminal-entity"]},
    ],
    ids=["non-mapping", "unknown-key", "non-list-kinds", "unknown-kind"],
)
def test_main_bootstrap_disables_invalid_notify_filter(tmp_path, filter_value):
    settings_dir = tmp_path / ".lionagi"
    settings_dir.mkdir()
    (settings_dir / "settings.yaml").write_text(
        yaml.safe_dump(
            {
                "notify": {
                    "on_terminal": {
                        "enabled": True,
                        "adapter": {"kind": "exec", "argv": ["echo", "ok"]},
                        "filter": filter_value,
                    }
                }
            }
        )
    )

    name = "notify.settings.on_terminal"
    DEFAULT_TERMINAL_CALLBACKS.unregister(name)
    try:
        main(["skill", f"--cwd={tmp_path}", "definitely-not-a-real-skill-xyz"])
        assert name not in DEFAULT_TERMINAL_CALLBACKS
    finally:
        DEFAULT_TERMINAL_CALLBACKS.unregister(name)


def test_handle_play_shortcut_rewrites_name_to_flow_argv():
    """play <name> [flags] is rewritten to o flow -p <name> [flags]."""
    result = _handle_play_shortcut(["play", "triage", "--x"])
    assert result == ["o", "flow", "-p", "triage", "--x"]


def test_handle_play_shortcut_resume_passthrough():
    """play --resume <id> [...] is rewritten to o flow --resume <id> [...] verbatim."""
    result = _handle_play_shortcut(["play", "--resume", "abc123", "--allow-degraded-context"])
    assert result == ["o", "flow", "--resume", "abc123", "--allow-degraded-context"]


def test_handle_play_shortcut_rejects_flag_before_name(monkeypatch):
    """play --bad returns exit code 1 because flag comes before name."""
    import lionhub.orchestration.console as log_mod

    monkeypatch.setattr(log_mod, "log_error", lambda *a, **kw: None)
    result = _handle_play_shortcut(["play", "--bad"])
    assert result == 1


def test_handle_play_shortcut_passthrough_for_non_play():
    """Non-play first arg returns argv unchanged."""
    argv = ["agent", "x"]
    result = _handle_play_shortcut(argv)
    assert result == argv


# ADR-0064 D3: `li play check` pre-flight artifact contract


def test_play_check_no_args_prints_usage(capsys):
    """`li play check` (no name) returns 1 and prints usage."""
    result = _handle_play_shortcut(["play", "check"])
    captured = capsys.readouterr()
    assert result == 1
    assert "Usage: li play check" in captured.out


def test_play_check_missing_playbook_returns_error(caplog):
    """Unknown playbook name surfaces the resolution error and returns 1."""
    import logging

    # Other tests in the suite call configure_cli_logging() which sets
    # propagate=False on this channel; restore default so caplog captures.
    err_logger = logging.getLogger("lionagi.cli.error")
    err_logger.handlers.clear()
    err_logger.propagate = True

    with caplog.at_level(logging.ERROR, logger="lionagi.cli.error"):
        result = _handle_play_shortcut(["play", "check", "no-such-playbook-xyz"])
    assert result == 1
    assert any(
        "no-such-playbook-xyz" in rec.message or "not found" in rec.message
        for rec in caplog.records
    ), (
        f"expected error about missing playbook; got log records={[r.message for r in caplog.records]!r}"
    )


def test_play_check_playbook_with_contract(tmp_path, monkeypatch, capsys):
    """A playbook with `artifacts:` resolves and prints required/optional summary."""
    pb_dir = tmp_path
    pb_path = pb_dir / "fixture.playbook.yaml"
    pb_path.write_text(
        "name: fixture\n"
        "model: claude/sonnet\n"
        "prompt: |\n"
        "  do x\n"
        "artifacts:\n"
        "  expected:\n"
        "    - id: review\n"
        "      path: review.md\n"
        "      required: true\n"
        "      description: Reviewer output\n"
        "    - id: notes\n"
        "      path: notes.md\n"
        "      required: false\n"
    )

    # Redirect the playbook lookup root.
    from lionhub.serve.cli import orchestrate as _orch

    real_resolve = _orch._resolve_playbook_path

    def fake_resolve(name):
        if name == "fixture":
            return pb_path, None
        return real_resolve(name)

    monkeypatch.setattr(_orch, "_resolve_playbook_path", fake_resolve)
    monkeypatch.setattr(
        "lionhub.serve.cli.main._resolve_playbook_path", fake_resolve, raising=False
    )

    result = _handle_play_shortcut(["play", "check", "fixture"])
    out = capsys.readouterr().out
    assert result == 0, f"expected pass, got {result}; output: {out!r}"
    assert "fixture" in out
    assert "1 required" in out and "1 optional" in out
    assert "review" in out and "notes" in out


@pytest.mark.parametrize(
    ("raised", "expected_code", "expected_text"),
    [
        (ModuleNotFoundError("No module named 'thing'", name="thing"), 78, "thing"),
        (
            MissingFeatureError(
                feature="providers",
                missing_distribution="thing-dist",
                install_hint="pip install lionagi[thing]",
                import_root="thing",
            ),
            78,
            "pip install lionagi[thing]",
        ),
        (RuntimeError("profile is malformed"), 1, "could not be loaded"),
    ],
)
def test_play_check_separates_a_missing_module_from_a_bad_profile(
    tmp_path, monkeypatch, caplog, raised, expected_code, expected_text
):
    """`li play check` loads the named agent profile, and that import can fail two ways.

    A malformed profile is a real finding and the check should report it as a
    failure. A profile this installation cannot import is not a finding at all:
    nothing was checked, and returning the same code makes a broken environment
    look like a playbook with a broken profile - which sends someone to edit a
    file that is fine.
    """
    pb_path = tmp_path / "withagent.playbook.yaml"
    pb_path.write_text("name: withagent\nmodel: claude/sonnet\nprompt: do z\nagent: someprofile\n")

    from lionhub.serve.cli import orchestrate as _orch

    def fake_resolve(name):
        return (pb_path, None) if name == "withagent" else _orch._resolve_playbook_path(name)

    def fake_load(name):
        raise raised

    monkeypatch.setattr(_orch, "_resolve_playbook_path", fake_resolve)
    monkeypatch.setattr(
        "lionhub.serve.cli.main._resolve_playbook_path", fake_resolve, raising=False
    )
    monkeypatch.setattr("lionhub.orchestration.spawn.load_agent_profile", fake_load)

    with caplog.at_level("ERROR"):
        result = _handle_play_shortcut(["play", "check", "withagent"])

    assert result == expected_code
    assert expected_text in caplog.text


_PLAY_CHECK_NOT_INSTALLED = (
    "playbook 'withagent' references agent profile 'someprofile', which needs {missing}, "
    "and it is not installed in this environment. Nothing was checked and no run was "
    "started. Install the missing dependency, then re-run.{guidance}"
)


@pytest.mark.parametrize(
    ("raised", "missing", "guidance"),
    [
        (ModuleNotFoundError("No module named 'thing'", name="thing"), "thing", ""),
        (
            MissingFeatureError(
                feature="providers",
                missing_distribution="thing-dist",
                install_hint="pip install lionagi[thing]",
                import_root="thing",
            ),
            "thing",
            " Guidance: pip install lionagi[thing]",
        ),
        (
            MissingFeatureError(
                feature="providers",
                missing_distribution="lionagi",
                install_hint=(
                    "the bundled provider hub is missing from this installation; "
                    "reinstall the matching lionagi release to restore it"
                ),
                import_root="lionhub",
            ),
            "lionhub",
            " Guidance: the bundled provider hub is missing from this installation; "
            "reinstall the matching lionagi release to restore it",
        ),
    ],
    ids=["missing-module", "install-command-hint", "sentence-hint"],
)
def test_play_check_names_what_is_missing_then_gives_the_guidance(
    tmp_path, monkeypatch, raised, missing, guidance
):
    """The report names what the profile needs; the hint of a typed error follows it as its own
    sentence, whether the hint is a short install command or a whole sentence."""
    pb_path = tmp_path / "withagent.playbook.yaml"
    pb_path.write_text("name: withagent\nmodel: claude/sonnet\nprompt: do z\nagent: someprofile\n")

    from lionhub.serve.cli import orchestrate as _orch

    def fake_resolve(name):
        return (pb_path, None) if name == "withagent" else _orch._resolve_playbook_path(name)

    def fake_load(name):
        raise raised

    reported: list[str] = []
    monkeypatch.setattr(_orch, "_resolve_playbook_path", fake_resolve)
    monkeypatch.setattr(
        "lionhub.serve.cli.main._resolve_playbook_path", fake_resolve, raising=False
    )
    monkeypatch.setattr("lionhub.orchestration.spawn.load_agent_profile", fake_load)
    monkeypatch.setattr("lionhub.serve.cli.main.log_error", reported.append)

    assert _handle_play_shortcut(["play", "check", "withagent"]) == EXIT_CODE_ENVIRONMENT_ERROR
    assert reported == [_PLAY_CHECK_NOT_INSTALLED.format(missing=missing, guidance=guidance)]


def test_play_check_playbook_without_contract(tmp_path, monkeypatch, capsys):
    """A playbook without `artifacts:` exits 0 and reports verification skipped."""
    pb_path = tmp_path / "plain.playbook.yaml"
    pb_path.write_text("name: plain\nmodel: claude/sonnet\nprompt: do y\n")

    from lionhub.serve.cli import orchestrate as _orch

    def fake_resolve(name):
        return (pb_path, None) if name == "plain" else _orch._resolve_playbook_path(name)

    monkeypatch.setattr(_orch, "_resolve_playbook_path", fake_resolve)
    monkeypatch.setattr(
        "lionhub.serve.cli.main._resolve_playbook_path", fake_resolve, raising=False
    )

    result = _handle_play_shortcut(["play", "check", "plain"])
    out = capsys.readouterr().out
    assert result == 0
    assert "no `artifacts:` block declared" in out


# `li play <name> --help` surfaces forwarded global flags


def test_play_help_shows_common_flags(tmp_path, monkeypatch, capsys):
    """li play <name> --help must surface the forwarded li o flow flags."""
    pb_path = tmp_path / "mypb.playbook.yaml"
    pb_path.write_text(
        "name: mypb\nmodel: claude/sonnet\ndescription: My playbook\nprompt: do something\n"
    )

    from lionhub.serve.cli import orchestrate as _orch

    monkeypatch.setattr(_orch, "_resolve_playbook_path", lambda n: (pb_path, None))

    result = _handle_play_shortcut(["play", "mypb", "--help"])
    out = capsys.readouterr().out
    assert result == 0
    # Forwarded flags must appear in help output.
    assert "--bypass" in out
    assert "--team-mode" in out
    assert "--timeout" in out


def test_play_flag_before_name_includes_usage(caplog):
    """li play --flag returns 1 and the error message includes a usage line."""
    import logging

    err_logger = logging.getLogger("lionagi.cli.error")
    err_logger.handlers.clear()
    err_logger.propagate = True

    with caplog.at_level(logging.ERROR, logger="lionagi.cli.error"):
        result = _handle_play_shortcut(["play", "--bypass"])

    assert result == 1
    full_msg = " ".join(r.message for r in caplog.records)
    assert "Usage" in full_msg or "li play" in full_msg


# package-init laziness: lionhub.serve.cli must not eagerly import main


def test_cli_package_init_is_lazy():
    """Importing lionhub.serve.cli (or any submodule of it, e.g. via
    lionhub.serve.cli.studio) must not pull in lionhub.serve.cli.main through the lazy
    package export. `from lionhub.serve.cli import main` still resolves to the callable
    via the package's lazy __getattr__ re-export."""
    import subprocess
    import sys

    code = (
        "import sys; import lionhub.serve.cli; "
        "assert 'lionhub.serve.cli.main' not in sys.modules, 'eager main import'; "
        "import lionhub.serve.cli.studio; "
        "assert 'lionhub.serve.cli.main' not in sys.modules, 'studio pulled main'; "
        "from lionhub.serve.cli import main; assert callable(main), type(main); "
        "import types; "
        "assert not isinstance(main, types.ModuleType), type(main)"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=120
    )
    assert result.returncode == 0, result.stderr


def test_cli_package_getattr_raises_for_unknown_attr():
    """The package's __getattr__ only special-cases `main`; anything
    else must raise AttributeError like a normal missing attribute."""
    import subprocess
    import sys

    code = (
        "import lionhub.serve.cli as pkg\n"
        "try:\n"
        "    pkg.not_a_real_attribute\n"
        "except AttributeError:\n"
        "    pass\n"
        "else:\n"
        "    raise SystemExit('expected AttributeError for unknown attr')\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=120
    )
    assert result.returncode == 0, result.stderr


def test_command_registry_loaders_expose_parser_and_handler():
    """Every registry entry resolves before a command-specific parse needs it."""
    from lionhub.serve.cli.catalog import build_cli_parser, iter_cli_seeds

    for seed in iter_cli_seeds():
        build = build_cli_parser(seed)
        assert build.registration is not None
        assert callable(build.registration.cli.parser_factory)
        assert callable(build.registration.handler)


@pytest.mark.parametrize("event", ["PreToolUse", "Stop"])
def test_hooks_run_handles_bad_arguments_at_the_li_entry_point(event, monkeypatch, capsys):
    """The console script calls main() with argv on sys.argv, including its own name."""
    from lionhub.hooks.dispatch import FAIL_OPEN_ENV

    monkeypatch.delenv(FAIL_OPEN_ENV, raising=False)
    monkeypatch.setattr(sys, "argv", ["li", "hooks", "run", event, "--harness", "unknown"])
    code = main()
    captured = capsys.readouterr()
    assert "bad arguments" in captured.err
    if event == "PreToolUse":
        assert code == 0
        assert json.loads(captured.out)["hookSpecificOutput"]["permissionDecision"] == "deny"
    else:
        assert (code, captured.out) == (1, "")


def _hooks_process(module, home, *argv):
    import os
    from pathlib import Path

    # Resolve the same source roots in a fresh interpreter with an empty project and user home.
    root = Path(__file__).resolve().parents[5]
    return subprocess.run(
        [sys.executable, "-m", module, *argv],
        cwd=home,
        env={
            "HOME": str(home),
            "LIONAGI_HOME": str(home / ".lionagi"),
            "LIONAGI_PROJECT_SEARCH_ROOT": str(home),
            "PATH": os.defpath,
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONPATH": os.pathsep.join([str(root), str(root / "lionhub/src")]),
        },
        input="{}",
        capture_output=True,
        text=True,
        timeout=120,
    )


@pytest.mark.parametrize("module", ["lionhub.serve.cli", "lionhub.serve.cli.main"])
def test_hooks_run_uses_the_hook_exit_contract_at_module_entry_points(module, tmp_path):
    result = _hooks_process(module, tmp_path, "hooks", "run", "PreToolUse", "--harness", "unknown")
    assert result.returncode == 0, result.stderr
    assert "bad arguments" in result.stderr
    assert json.loads(result.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize("prefix", ["--help", "--version", "--machine"])
def test_leading_root_options_keep_their_own_output(prefix, tmp_path):
    result = _hooks_process(
        "lionhub.serve.cli", tmp_path, prefix, "hooks", "run", "PreToolUse", "--harness", "unknown"
    )
    assert result.returncode == 0, result.stderr
    if prefix == "--machine":
        envelope = json.loads(result.stdout)
        assert not envelope["ok"] and envelope["error"]["kind"] == "unavailable"
    else:
        assert result.stdout.strip()
        assert "hookSpecificOutput" not in result.stdout
    assert "bad arguments" not in result.stderr


def test_version_and_root_help_work_in_fresh_cli_processes():
    for argv in (["--version"], ["--help"]):
        result = subprocess.run(
            [sys.executable, "-m", "lionhub.serve.cli", *argv],
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert result.returncode == 0, result.stderr


def test_leaf_command_parse_error_preserves_full_root_usage():
    result = subprocess.run(
        [sys.executable, "-m", "lionhub.serve.cli", "casts", "--__registry_bogus__"],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 2
    # The root usage in the error must list the whole command set, not just
    # the selected command.
    assert "agent" in result.stderr
    assert "doctor" in result.stderr


def test_broken_command_loader_reports_error_without_traceback(capsys, monkeypatch):
    import lionhub.serve.cli.main as main_module

    def _boom(selected):
        raise ModuleNotFoundError(
            "No module named 'missing_lionagi_command_module'",
            name="missing_lionagi_command_module",
        )

    monkeypatch.setattr(main_module, "build_cli_parser", _boom)
    rc = main_module.main(["agent", "--help"])
    # A module missing from the environment is reported as an unusable
    # environment, not as a failed run: exit 1 here is what a run that started
    # and failed returns, and a caller reading the status could not tell the two
    # apart. The concise report is unchanged — only the status distinguishes.
    assert rc == EXIT_CODE_ENVIRONMENT_ERROR
    err = capsys.readouterr().err
    assert "missing_lionagi_command_module" in err
    assert "Traceback" not in err


def test_a_command_loader_failing_for_another_reason_is_an_ordinary_failure(capsys, monkeypatch):
    """Only a missing module means the environment is unusable.

    The loader boundary splits on the exception type, so the other side of that
    split needs its own case: a command module that imports fine but raises
    while being set up is a defect in this installation's code, not a missing
    piece of it, and reporting it as an unusable environment would send the
    caller off to install something that is already there.
    """
    import lionhub.serve.cli.main as main_module

    def _explode(selected):
        raise RuntimeError("bad module")

    monkeypatch.setattr(main_module, "build_cli_parser", _explode)
    rc = main_module.main(["agent", "--help"])
    assert rc == 1
    err = capsys.readouterr().err
    assert "failed to load" in err
    assert "Traceback" not in err


@pytest.fixture(
    params=[
        ("_load_orchestrate", "orchestrate", "lionhub.serve.cli", ".orchestrate"),
        ("_load_machine", "machine", "lionhub.serve.cli", ".machine"),
        ("run_skill", "skill", "lionhub.serve.cli", ".skill"),
    ],
    ids=["orchestrate", "machine", "skill"],
)
def lazy_main_import(request, tmp_path, monkeypatch):
    """Load actual module files without importing a command's heavy dependencies."""
    from importlib import import_module

    main_module = import_module("lionhub.serve.cli.main")
    loader, leaf, package, requested = request.param
    parent = import_module(package)
    monkeypatch.setattr(parent, "__path__", [str(tmp_path)])
    monkeypatch.setattr(parent, leaf, None, raising=False)
    monkeypatch.syspath_prepend(str(tmp_path))
    for name in ("_main_loader_errors", f"{package}.{leaf}"):
        # Register both the previous presence and absence with monkeypatch.
        monkeypatch.setitem(sys.modules, name, None)
        monkeypatch.delitem(sys.modules, name)
    (tmp_path / "_main_loader_errors.py").write_text(
        "class TaggedImportError(ImportError): pass\n"
        "broken = TaggedImportError('command body broke', "
        "name='forged_optional', path='forged/command.py')\n"
        "missing = ModuleNotFoundError('missing nested dependency', "
        "name='nested_optional', path='dependency/path.py')\n"
    )
    errors = import_module("_main_loader_errors")
    return main_module, loader, tmp_path / f"{leaf}.py", requested, package, leaf, errors


def test_lazy_main_loader_keeps_module_identity_and_skill_arguments(lazy_main_import):
    main_module, loader, path, _, package, leaf, _ = lazy_main_import
    path.write_text(
        "token = object()\n"
        "def run_skill(argv):\n"
        "    global received\n"
        "    received = argv\n"
        "    return 73\n"
    )
    argv = ["chosen-skill", "--", "literal"]
    if loader == "run_skill":
        assert main_module.run_skill(argv) == 73
        loaded = sys.modules[f"{package}.{leaf}"]
        assert loaded.received is argv
    else:
        loaded = getattr(main_module, loader)()
        assert loaded is sys.modules[f"{package}.{leaf}"]
        assert getattr(main_module, loader)() is loaded
    assert loaded.__file__ == str(path)


def test_lazy_main_loader_keeps_plain_import_error_cause(lazy_main_import):
    main_module, loader, path, requested, _, _, errors = lazy_main_import
    path.write_text("from _main_loader_errors import broken\nraise broken\n")
    with pytest.raises(ImportError) as caught:
        if loader == "run_skill":
            main_module.run_skill(["chosen-skill"])
        else:
            getattr(main_module, loader)()
    assert type(caught.value) is ImportError
    assert str(caught.value) == f"Failed to import module {requested}: command body broke"
    assert caught.value.__cause__ is errors.broken
    assert caught.value.name is None
    assert caught.value.path is None
    assert caught.value.msg == str(caught.value)
    assert errors.broken.name == "forged_optional"
    assert errors.broken.path == "forged/command.py"


def test_lazy_main_loader_preserves_original_missing_module(lazy_main_import):
    main_module, loader, path, _, _, _, errors = lazy_main_import
    path.write_text("from _main_loader_errors import missing\nraise missing\n")
    with pytest.raises(ModuleNotFoundError) as caught:
        if loader == "run_skill":
            main_module.run_skill(["chosen-skill"])
        else:
            getattr(main_module, loader)()
    assert caught.value is errors.missing
    assert caught.value.name == "nested_optional"
    assert caught.value.path == "dependency/path.py"
    assert caught.value.msg == "missing nested dependency"
    assert caught.value.__cause__ is None


@pytest.mark.parametrize(
    "lazy_main_import",
    [("run_skill", "skill", "lionhub.serve.cli", ".skill")],
    indirect=True,
    ids=["skill"],
)
def test_skill_handler_import_error_is_outside_the_module_load(lazy_main_import):
    main_module, _, path, _, _, _, errors = lazy_main_import
    path.write_text(
        "from _main_loader_errors import broken\ndef run_skill(argv):\n    raise broken\n"
    )
    with pytest.raises(ImportError) as caught:
        main_module.run_skill(["chosen-skill"])
    assert caught.value is errors.broken
    assert caught.value.__cause__ is None


def test_a_machine_envelope_write_that_stops_partway_still_exits_78(monkeypatch):
    """A short write followed by an error leaves bytes that do not parse; the exit stays 78."""
    import json
    import os

    from lionhub.serve.cli import main as cli_main

    read_fd, write_fd = os.pipe()
    real_write = os.write
    sizes = []

    def short_then_fail(fd, data):
        if fd != write_fd:
            return real_write(fd, data)
        sizes.append(len(data))
        if len(sizes) == 1:
            return real_write(fd, bytes(data[:10]))
        raise OSError("device full")

    class _Stdout:
        def fileno(self):
            return write_fd

    try:
        with monkeypatch.context() as patched:
            patched.setattr(cli_main.os, "write", short_then_fail)
            patched.setattr(cli_main.sys, "stdout", _Stdout())
            code = cli_main._report_broken_environment(
                ModuleNotFoundError("No module named 'absent_pkg'", name="absent_pkg"),
                exit_code=EXIT_CODE_ENVIRONMENT_ERROR,
                argv=["doctor", "--machine"],
            )
    finally:
        os.close(write_fd)
    with os.fdopen(read_fd, "rb") as stream:
        written = stream.read()

    assert code == EXIT_CODE_ENVIRONMENT_ERROR
    # The first write was cut short, and the retry for the rest is the one that failed.
    assert sizes[0] > 10
    assert len(sizes) >= 2
    assert len(written) == 10
    with pytest.raises(json.JSONDecodeError):
        json.loads(written)
