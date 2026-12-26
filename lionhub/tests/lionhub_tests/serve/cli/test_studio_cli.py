# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Tests for `li studio` CLI entry point: bare invocation, start subcommand, port flags, and frontend build staleness."""

from __future__ import annotations

import contextlib
import functools
import logging
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import warnings
from pathlib import Path
from unittest.mock import patch

import pytest

from ..._test_support_repo import lionagi_pyproject

_PYPROJECT = lionagi_pyproject(Path(__file__).resolve())
assert _PYPROJECT is not None, "Studio CLI tests require a LionAGI source checkout"
_REPOSITORY_ROOT = _PYPROJECT.parent

# Real Vite fixture, so the binding tests read actual startup output rather
# than a hand-built one that could hide a parsing defect.
_FRONTEND_DIR = _REPOSITORY_ROOT / "apps" / "studio" / "frontend"
_VITE_BIN = _FRONTEND_DIR / "node_modules" / ".bin" / "vite"
requires_real_vite = pytest.mark.skipif(
    not _VITE_BIN.exists(),
    reason="apps/studio/frontend/node_modules not installed; run `npm install` there first",
)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _stop(proc):
    if proc is None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


@pytest.fixture(autouse=True)
def daemon_probe(monkeypatch):
    """Find no running daemon and a free port, so no test pairs with, or is refused by, a
    real Studio on the developer's port.

    The fixture's value is the real probe, for the tests that aim it at a server of their own.
    """
    import lionhub.serve.cli.studio as studio_cli

    real = studio_cli._code_from_running_daemon
    monkeypatch.setattr(studio_cli, "_code_from_running_daemon", lambda port: None)
    monkeypatch.setattr(studio_cli, "_bind_refusal", lambda host, port: None)
    return real


@contextlib.contextmanager
def _stubbed_serve():
    """Stub uvicorn.run and _ensure_frontend_built; restores env vars that the real CLI mutates (xdist isolation)."""
    saved = {k: os.environ.get(k) for k in ("LIONAGI_STUDIO_FRONTEND_DIST", "LIONAGI_STUDIO_HOST")}
    try:
        with (
            patch("uvicorn.run") as mock_run,
            patch("lionhub.serve.cli.studio._ensure_frontend_built", return_value=False),
        ):
            yield mock_run
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


@pytest.mark.skipif(not hasattr(signal, "SIGPIPE"), reason="no SIGPIPE")
@pytest.mark.parametrize("mode", ["backend", "dev"])
def test_the_daemon_serves_with_sigpipe_ignored(mode, tmp_path, monkeypatch):
    """`li` sets SIGPIPE to its default action for piped output; a daemon serving in that process
    would be killed by the first client that closes before a write reaches it. Both places that
    serve check it: the backend every hosted or `--no-frontend` start ends in, and `--dev`."""
    import lionhub.serve.cli.studio as studio_mod

    seen = []
    saved = signal.getsignal(signal.SIGPIPE)
    try:
        signal.signal(signal.SIGPIPE, signal.SIG_DFL)
        with _stubbed_serve() as mock_run:
            mock_run.side_effect = lambda *a, **k: seen.append(signal.getsignal(signal.SIGPIPE))
            if mode == "backend":
                from lionhub.serve.cli.main import main

                assert main(["studio", "--no-open"]) == 0
            else:
                monkeypatch.setattr(studio_mod.shutil, "which", lambda name: "/usr/bin/node")
                monkeypatch.setattr(studio_mod, "_ensure_apps_importable", lambda: True)
                with patch.object(studio_mod, "_launch_vite_dev", return_value=None):
                    assert studio_mod._start_local("127.0.0.1", 45241, 4000, tmp_path, True) == 0
    finally:
        signal.signal(signal.SIGPIPE, saved)
    assert seen == [signal.SIG_IGN]


def test_studio_bare_invocation_does_not_raise(monkeypatch):
    """``main(["studio"])`` must not raise AttributeError when argparse omits --port/--host/--frontend-mode."""
    # Prevent the real uvicorn server (and a real frontend build) from starting.
    with _stubbed_serve() as mock_run:
        from lionhub.serve.cli.main import main

        # Should complete without AttributeError or SystemExit.
        result = main(["studio"])

    assert result == 0
    mock_run.assert_called_once()


def test_studio_start_explicit_subcommand_does_not_raise(monkeypatch):
    """``main(["studio", "start"])`` must also work (regression guard)."""
    with _stubbed_serve() as mock_run:
        from lionhub.serve.cli.main import main

        result = main(["studio", "start"])

    assert result == 0
    mock_run.assert_called_once()


def test_studio_start_with_port_flag(monkeypatch):
    """``main(["studio", "start", "--port", "9000"])`` passes port to uvicorn."""
    with _stubbed_serve() as mock_run:
        from lionhub.serve.cli.main import main

        result = main(["studio", "start", "--port", "9000"])

    assert result == 0
    _, kwargs = mock_run.call_args
    assert kwargs.get("port") == 9000


def test_studio_bare_uses_default_port(monkeypatch):
    """Bare ``li studio`` must fall back to port 8765 (or env override)."""
    monkeypatch.delenv("LIONAGI_STUDIO_PORT", raising=False)
    with _stubbed_serve() as mock_run:
        from lionhub.serve.cli.main import main

        result = main(["studio"])

    assert result == 0
    _, kwargs = mock_run.call_args
    assert kwargs.get("port") == 8765


# frontend-mode flags: --web (default) / --docker / --no-frontend


def test_studio_bare_defaults_to_hosted_web_mode(capsys):
    """Bare ``li studio`` prints the hosted URL and starts the backend only."""
    with _stubbed_serve() as mock_run:
        from lionhub.serve.cli.main import main

        result = main(["studio"])

    assert result == 0
    mock_run.assert_called_once()
    out = capsys.readouterr().out
    assert any(line == "Lion Studio: https://lion-studio.khive.ai" for line in out.splitlines())
    assert "127.0.0.1:8765" in out


def test_studio_web_flag_matches_default(capsys):
    """``li studio --web`` is explicit but behaves identically to bare invocation."""
    with _stubbed_serve() as mock_run:
        from lionhub.serve.cli.main import main

        result = main(["studio", "--web"])

    assert result == 0
    mock_run.assert_called_once()
    out = capsys.readouterr().out
    assert any(line == "Lion Studio: https://lion-studio.khive.ai" for line in out.splitlines())


def test_studio_web_does_not_build_local_frontend():
    """--web must never call the local frontend builder."""
    with (
        patch("uvicorn.run"),
        patch("lionhub.serve.cli.studio._ensure_frontend_built") as mock_build,
    ):
        from lionhub.serve.cli.main import main

        result = main(["studio", "--web"])

    assert result == 0
    mock_build.assert_not_called()


def test_studio_web_opens_browser_when_interactive(monkeypatch):
    """A TTY session opens the hosted URL unless --no-open is set."""
    import lionhub.serve.cli.studio as studio_cli

    monkeypatch.setattr(studio_cli.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(studio_cli.sys.stdout, "isatty", lambda: True)
    with patch("webbrowser.open") as mock_open, patch("uvicorn.run"):
        from lionhub.serve.cli.main import main

        result = main(["studio", "--web"])

    assert result == 0
    mock_open.assert_called_once()
    assert mock_open.call_args.args[0].startswith("https://lion-studio.khive.ai/#pair=")


def test_studio_web_no_open_flag_suppresses_browser(monkeypatch):
    """--no-open skips opening a browser even in an interactive session."""
    import lionhub.serve.cli.studio as studio_cli

    monkeypatch.setattr(studio_cli.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(studio_cli.sys.stdout, "isatty", lambda: True)
    with patch("webbrowser.open") as mock_open, patch("uvicorn.run"):
        from lionhub.serve.cli.main import main

        result = main(["studio", "--web", "--no-open"])

    assert result == 0
    mock_open.assert_not_called()


def test_studio_no_frontend_flag_skips_hosted_messaging(capsys):
    """--no-frontend stays backend-only with no hosted-URL messaging."""
    with _stubbed_serve() as mock_run:
        from lionhub.serve.cli.main import main

        result = main(["studio", "--no-frontend"])

    assert result == 0
    mock_run.assert_called_once()
    assert "lion-studio.khive.ai" not in capsys.readouterr().out


def test_studio_docker_flag_invokes_docker_path():
    """--docker dispatches to the Docker launch path, not the hosted or local one."""
    with (
        patch("lionhub.serve.cli.studio._has_docker", return_value=True),
        patch("lionhub.serve.cli.studio._start_docker", return_value=0) as mock_docker,
        patch("uvicorn.run"),
    ):
        from lionhub.serve.cli.main import main

        result = main(["studio", "--docker"])

    assert result == 0
    mock_docker.assert_called_once()


def test_studio_docker_flag_without_docker_installed_errors(capsys):
    """--docker without the docker binary available fails loudly instead of falling back."""
    with patch("lionhub.serve.cli.studio._has_docker", return_value=False), patch("uvicorn.run"):
        from lionhub.serve.cli.main import main

        result = main(["studio", "--docker"])

    assert result == 1
    assert "Docker not found" in capsys.readouterr().err


def test_studio_mode_flags_are_mutually_exclusive():
    """Combining two mode flags (e.g. --web and --docker) is a usage error."""
    import pytest

    from lionhub.serve.cli.main import main

    with pytest.raises(SystemExit) as exc_info:
        main(["studio", "--web", "--docker"])
    assert exc_info.value.code == 2


def test_studio_mode_flag_before_start_is_preserved():
    """`li studio --docker start` must take the Docker path (subparser defaults must not clobber parent flags)."""
    with (
        patch("lionhub.serve.cli.studio._has_docker", return_value=True),
        patch("lionhub.serve.cli.studio._start_docker", return_value=0) as mock_docker,
        patch("uvicorn.run"),
    ):
        from lionhub.serve.cli.main import main

        result = main(["studio", "--docker", "start"])

    assert result == 0
    mock_docker.assert_called_once()


def test_studio_no_open_before_start_is_preserved():
    """`li studio --no-open start` must not open a browser."""
    with (
        _stubbed_serve(),
        patch("webbrowser.open") as mock_open,
        patch("sys.stdout.isatty", return_value=True),
        patch("sys.stdin.isatty", return_value=True),
    ):
        from lionhub.serve.cli.main import main

        result = main(["studio", "--no-open", "start"])

    assert result == 0
    mock_open.assert_not_called()


def test_studio_port_before_start_is_preserved():
    """`li studio --port 9001 start` keeps the parent-level port."""
    with _stubbed_serve() as mock_run:
        from lionhub.serve.cli.main import main

        result = main(["studio", "--port", "9001", "start"])

    assert result == 0
    assert mock_run.call_args.kwargs.get("port") == 9001


def test_studio_no_docker_flag_is_deprecated_warn_and_ignore(capsys):
    """--no-docker no longer exists as a mode; it must warn and fall through to hosted mode."""
    with _stubbed_serve() as mock_run:
        from lionhub.serve.cli.main import main

        result = main(["studio", "--no-docker"])

    assert result == 0
    mock_run.assert_called_once()
    err = capsys.readouterr().err
    assert "--no-docker is deprecated and ignored" in err


def test_studio_no_docker_flag_before_start_is_preserved(capsys):
    """`li studio --no-docker start` still warns and preserves parent-level flag handling."""
    with _stubbed_serve() as mock_run:
        from lionhub.serve.cli.main import main

        result = main(["studio", "--no-docker", "start"])

    assert result == 0
    mock_run.assert_called_once()
    assert "--no-docker is deprecated and ignored" in capsys.readouterr().err


def test_studio_no_docker_combines_with_a_real_mode_flag(capsys):
    """--no-docker must be ignorable alongside a real mode flag, not itself a mode.

    Pins that --no-docker lives outside the mode mutual-exclusion group: `--no-docker --docker`
    warns-and-ignores and still dispatches to the Docker path (a regression that moved the flag
    into the exclusion group would make this a usage error instead)."""
    with (
        patch("lionhub.serve.cli.studio._has_docker", return_value=True),
        patch("lionhub.serve.cli.studio._start_docker", return_value=0) as mock_docker,
        patch("uvicorn.run"),
    ):
        from lionhub.serve.cli.main import main

        result = main(["studio", "--no-docker", "--docker"])

    assert result == 0
    mock_docker.assert_called_once()
    assert "--no-docker is deprecated and ignored" in capsys.readouterr().err


def test_studio_cross_level_mode_flags_are_mutually_exclusive():
    """Mode flags split across parser levels (`li studio --docker start --web`) must be rejected."""
    import pytest

    from lionhub.serve.cli.main import main

    for argv in (
        ["studio", "--docker", "start", "--web"],
        ["studio", "--web", "start", "--docker"],
        ["studio", "--no-frontend", "start", "--dev"],
    ):
        with pytest.raises(SystemExit) as exc_info:
            main(argv)
        assert exc_info.value.code == 2


# studio cwd / module resolution


def test_find_repo_root_returns_path_from_source_checkout():
    """_find_repo_root returns a path when run from the source tree."""
    from lionhub.serve.cli.studio import _find_repo_root

    root = _find_repo_root()
    # In CI / source checkout the apps/studio dir exists → root is not None.
    # In a pure wheel install it will be None — both are valid outcomes.
    if root is not None:
        assert (root / "apps" / "studio").is_dir()


def test_find_repo_root_characterization(monkeypatch, tmp_path):
    import lionagi
    import lionhub.serve.cli.studio as studio_cli

    assert studio_cli._find_repo_root() == _REPOSITORY_ROOT
    package_dir = tmp_path / "site-packages" / "lionagi"
    package_dir.mkdir(parents=True)
    monkeypatch.setattr(lionagi, "__file__", str(package_dir / "__init__.py"))
    assert studio_cli._find_repo_root() is None


def test_ensure_apps_importable_from_non_repo_cwd(tmp_path, monkeypatch):
    """_ensure_apps_importable returns False when outside the repo (no apps/ dir)."""
    import lionhub.serve.cli.studio as studio_mod

    # Fake _find_repo_root to return None (simulating installed wheel).
    monkeypatch.setattr(studio_mod, "_find_repo_root", lambda: None)
    result = studio_mod._ensure_apps_importable()
    assert result is False


def test_ensure_apps_importable_adds_repo_root_to_sys_path(monkeypatch):
    """_ensure_apps_importable adds repo root to sys.path when in source tree."""
    import sys

    import lionhub.serve.cli.studio as studio_mod

    fake_root = monkeypatch.getfixturevalue("tmp_path") if False else None
    # Use a real Path-like object to avoid monkeypatching Path.
    from pathlib import Path

    fake_root = Path("/tmp/fake-lion-repo")

    def fake_find_repo_root():
        return fake_root

    monkeypatch.setattr(studio_mod, "_find_repo_root", fake_find_repo_root)
    # Remove it if already present so we can observe the insertion.
    root_str = str(fake_root)
    if root_str in sys.path:
        sys.path.remove(root_str)

    result = studio_mod._ensure_apps_importable()
    assert result is True
    assert root_str in sys.path


# _is_build_stale staleness predicate


def test_ensure_apps_importable_adds_the_application_source_root_in_a_checkout(
    monkeypatch, tmp_path
):
    """In a checkout the Studio application is importable from its source root under apps/."""
    import sys

    import lionhub.serve.cli.studio as studio_mod

    app_source = tmp_path / "apps" / "studio" / "backend" / "src"
    app_source.mkdir(parents=True)
    monkeypatch.setattr(studio_mod, "_find_repo_root", lambda: tmp_path)
    monkeypatch.setattr(
        sys, "path", [p for p in sys.path if p not in (str(tmp_path), str(app_source))]
    )

    assert studio_mod._ensure_apps_importable() is True
    assert str(app_source) in sys.path
    assert str(tmp_path) in sys.path


def test_ensure_apps_importable_adds_no_application_root_a_checkout_lacks(monkeypatch, tmp_path):
    import sys

    import lionhub.serve.cli.studio as studio_mod

    monkeypatch.setattr(studio_mod, "_find_repo_root", lambda: tmp_path)
    monkeypatch.setattr(sys, "path", [p for p in sys.path if p != str(tmp_path)])

    assert studio_mod._ensure_apps_importable() is True
    assert str(tmp_path / "apps" / "studio" / "backend" / "src") not in sys.path


# The Studio application probe: absent is reported before the server starts, and a present
# application is left for the server to import.


def test_an_absent_application_is_reported_before_the_server_starts(monkeypatch, capsys):
    import importlib.util

    import lionhub.serve.cli.studio as studio_mod

    real_find_spec = importlib.util.find_spec
    monkeypatch.setattr(
        importlib.util,
        "find_spec",
        lambda name, *args: None if name == "lionagi_studio.app" else real_find_spec(name, *args),
    )

    assert studio_mod._studio_application_missing() is True
    err = capsys.readouterr().err
    assert "the Studio application (lionagi_studio.app) is not installed." in err
    assert "pip install 'lionagi[studio]'" in err


def test_an_application_whose_package_cannot_be_located_is_reported_with_the_reason(
    monkeypatch, capsys
):
    import importlib.util

    import lionhub.serve.cli.studio as studio_mod

    def find_spec(name, *args):
        raise ModuleNotFoundError("No module named 'lionagi_studio'")

    monkeypatch.setattr(importlib.util, "find_spec", find_spec)

    assert studio_mod._studio_application_missing() is True
    err = capsys.readouterr().err
    assert "is not installed (ModuleNotFoundError: No module named 'lionagi_studio')." in err


def test_the_probe_finds_the_installed_application_without_importing_it():
    script = (
        "import sys\n"
        "from lionhub.serve.cli.studio import _studio_application_missing\n"
        "print(_studio_application_missing(), 'lionagi_studio.app' in sys.modules)\n"
    )
    result = subprocess.run(  # noqa: S603 -- this interpreter and the package under test
        [sys.executable, "-B", "-c", script],
        cwd=tempfile.gettempdir(),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["False", "False"], result.stdout


def test_the_backend_launch_stops_before_the_server_when_the_application_is_absent(monkeypatch):
    import uvicorn

    import lionhub.serve.cli.studio as studio_mod

    monkeypatch.setattr(studio_mod, "_studio_application_missing", lambda: True)

    def run(*args, **kwargs):
        raise AssertionError("the server started without an application")

    monkeypatch.setattr(uvicorn, "run", run)
    assert studio_mod._start_backend_only("127.0.0.1", _free_port()) == 1


def test_the_hosted_launch_stops_before_a_link_when_the_application_is_absent(monkeypatch, capsys):
    """Bare `li studio` reports the absent application before it mints a pairing code or prints
    and opens a link that no server would answer."""
    import uvicorn

    import lionhub.serve.cli.studio as studio_mod
    import lionhub.serve.daemon.launch_access as launch_access

    monkeypatch.setattr(studio_mod, "_studio_application_missing", lambda: True)

    def refuse(*args, **kwargs):
        raise AssertionError("a pairing code was minted or the server started")

    monkeypatch.setattr(launch_access, "mint_pairing_code", refuse)
    monkeypatch.setattr(uvicorn, "run", refuse)
    assert studio_mod._start_hosted("127.0.0.1", _free_port(), no_open=True) == 1
    assert "Lion Studio" not in capsys.readouterr().out


# ``li studio --no-frontend`` with ``lionagi_studio.app`` present but failing when imported. The
# launcher's probe finds the module, and the server's own import of the app string fails.
_LI_STUDIO_WITH_A_BROKEN_APPLICATION = """
import importlib.abc, importlib.machinery, socket, sys

kind = sys.argv[1]


class Loader(importlib.abc.Loader):
    def create_module(self, spec):
        return None

    def exec_module(self, module):
        if kind == "import-error":
            raise ImportError("broken on purpose")
        if kind == "missing-dependency":
            raise ModuleNotFoundError("No module named 'absent_dep'", name="absent_dep")
        raise RuntimeError("broken on purpose")


class Finder(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "lionagi_studio.app":
            return importlib.machinery.ModuleSpec(fullname, Loader())
        return None


sys.meta_path.insert(0, Finder())
# The test may itself run under an agent; the launch it checks is not refused for that.
import lionhub.providers._subagent_admission as admission

admission._INHERITED_AGENT_DEPTH = 0
admission._ancestor_agent_depth = lambda: (0, None)
with socket.socket() as probe:
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
from lionhub.serve.cli.main import main

sys.exit(main(["studio", "--no-frontend", "--port", str(port)]))
"""


@pytest.mark.parametrize(
    ("kind", "exit_code", "reported"),
    [
        ("import-error", 1, "ImportError: broken on purpose"),
        ("runtime-error", 1, "RuntimeError: broken on purpose"),
        ("missing-dependency", 78, "absent_dep is not installed in this environment"),
    ],
)
def test_li_studio_exits_non_zero_when_the_application_fails_to_import(
    tmp_path, kind, exit_code, reported
):
    env = {key: value for key, value in os.environ.items() if key != "LIONAGI_AGENT_DEPTH"}
    env.update(HOME=str(tmp_path), LIONAGI_HOME=str(tmp_path / ".lionagi"))
    result = subprocess.run(  # noqa: S603 -- this interpreter and the CLI under test
        [sys.executable, "-B", "-c", _LI_STUDIO_WITH_A_BROKEN_APPLICATION, kind],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    output = result.stdout + result.stderr
    assert result.returncode == exit_code, output
    assert reported in output, output
    assert "Uvicorn running" not in output, output


_STUDIO_MARKER_TIME = 1_700_000_000


def _write_marker(frontend_dir):
    """Create dist/index.html with a fixed mtime."""
    dist = frontend_dir / "dist"
    dist.mkdir(exist_ok=True)
    marker = dist / "index.html"
    marker.write_text("<!doctype html>")
    os.utime(marker, (_STUDIO_MARKER_TIME, _STUDIO_MARKER_TIME))


def test_is_build_stale_returns_true_when_dist_absent(tmp_path):
    """dist/index.html absent → stale (no prior build)."""
    from lionhub.serve.cli.studio import _is_build_stale

    assert _is_build_stale(tmp_path) is True


def test_is_build_stale_returns_false_when_no_source_newer_than_marker(tmp_path):
    from lionhub.serve.cli.studio import _is_build_stale

    _write_marker(tmp_path)
    older = _STUDIO_MARKER_TIME - 2
    for relative, contents in (("package.json", "{}"), ("index.html", "<html/>")):
        source = tmp_path / relative
        source.write_text(contents)
        os.utime(source, (older, older))

    assert _is_build_stale(tmp_path) is False


@pytest.mark.parametrize(
    ("relative", "contents", "stale"),
    [
        pytest.param(
            "package.json",
            "{}",
            True,
            id="test_is_build_stale_returns_true_when_source_file_newer_than_marker",
        ),
        pytest.param(
            "src/routes/index.tsx",
            "export const Route = null",
            True,
            id="test_is_build_stale_detects_nested_source_change",
        ),
        pytest.param(
            "public/logo.svg",
            "<svg/>",
            False,
            id="test_is_build_stale_ignores_unrelated_directories",
        ),
        pytest.param(
            "vite.config.mts",
            "export default {}",
            True,
            id="test_is_build_stale_vite_config_change_triggers_rebuild",
        ),
        pytest.param(
            "package-lock.json",
            "{}",
            True,
            id="test_is_build_stale_package_lock_change_triggers_rebuild",
        ),
        pytest.param(
            "tsconfig.json", "{}", True, id="test_is_build_stale_tsconfig_change_triggers_rebuild"
        ),
        pytest.param(
            "tailwind.config.ts",
            "export default {}",
            True,
            id="test_is_build_stale_tailwind_config_triggers_rebuild",
        ),
        pytest.param(
            "postcss.config.cjs",
            "module.exports = {}",
            True,
            id="test_is_build_stale_postcss_config_triggers_rebuild",
        ),
    ],
)
def test_is_build_stale_after_frontend_file_changes(tmp_path, relative, contents, stale):
    from lionhub.serve.cli.studio import _is_build_stale

    _write_marker(tmp_path)
    source = tmp_path / relative
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text(contents)
    newer = _STUDIO_MARKER_TIME + 2
    os.utime(source, (newer, newer))

    assert _is_build_stale(tmp_path) is stale


# _needs_npm_install tests


def test_needs_npm_install_when_node_modules_absent(tmp_path):
    """node_modules/ absent → install required."""
    from lionhub.serve.cli.studio import _needs_npm_install

    assert _needs_npm_install(tmp_path) is True


def test_needs_npm_install_when_vite_bin_absent(tmp_path):
    """node_modules/ present but .bin/vite absent → install required."""
    from lionhub.serve.cli.studio import _needs_npm_install

    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / ".bin").mkdir()
    # vite binary intentionally not created

    assert _needs_npm_install(tmp_path) is True


@pytest.mark.parametrize(
    ("relative", "offset", "install"),
    [
        pytest.param("package.json", -2, False, id="test_needs_npm_install_false_when_up_to_date"),
        pytest.param("package.json", 2, True, id="test_needs_npm_install_when_package_json_newer"),
        pytest.param(
            "package-lock.json", 2, True, id="test_needs_npm_install_when_package_lock_newer"
        ),
    ],
)
def test_needs_npm_install_by_manifest_age(tmp_path, relative, offset, install):
    from lionhub.serve.cli.studio import _needs_npm_install

    node_modules = tmp_path / "node_modules"
    bin_dir = node_modules / ".bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "vite").write_text("#!/bin/sh")
    install_marker = node_modules / ".package-lock.json"
    install_marker.write_text("{}")
    os.utime(install_marker, (_STUDIO_MARKER_TIME, _STUDIO_MARKER_TIME))

    manifest = tmp_path / relative
    manifest.write_text("{}")
    modified = _STUDIO_MARKER_TIME + offset
    os.utime(manifest, (modified, modified))

    assert _needs_npm_install(tmp_path) is install


def test_ensure_frontend_built_installs_when_vite_missing(tmp_path, monkeypatch):
    """_ensure_frontend_built triggers npm install when .bin/vite is absent."""
    from unittest.mock import MagicMock, patch

    import lionhub.serve.cli.studio as studio_mod

    # Set up a node_modules without vite (triggers _needs_npm_install)
    nm = tmp_path / "node_modules"
    nm.mkdir()
    (nm / ".bin").mkdir()
    # No vite binary

    install_calls = []
    build_calls = []

    def fake_run(cmd, **kwargs):
        if "install" in cmd:
            install_calls.append(cmd)
            # Simulate successful install: create vite binary + install marker
            (nm / ".bin" / "vite").write_text("#!/bin/sh")
            (nm / ".package-lock.json").write_text("{}")
        elif "vite" in cmd and "build" in cmd:
            build_calls.append(cmd)
            # Simulate successful build: create dist/index.html
            dist = tmp_path / "dist"
            dist.mkdir(exist_ok=True)
            (dist / "index.html").write_text("<!doctype html>")
        result = MagicMock()
        result.returncode = 0
        return result

    monkeypatch.setattr(studio_mod.subprocess, "run", fake_run)

    result = studio_mod._ensure_frontend_built(tmp_path)

    assert result is True
    assert len(install_calls) == 1, "npm install must be called once"


def test_vite_dev_argv_binds_the_same_host_used_for_the_printed_url():
    """The spawn argv and the printed URL must come from one host/port source of truth."""
    from lionhub.serve.cli.studio import _vite_dev_argv

    argv = _vite_dev_argv(5174, "127.0.0.1")

    assert argv == ["npx", "vite", "--port", "5174", "--host", "127.0.0.1"]


def test_vite_dev_argv_uses_the_given_host_not_a_hardcoded_default():
    from lionhub.serve.cli.studio import _vite_dev_argv

    argv = _vite_dev_argv(3000, "0.0.0.0")

    assert "--host" in argv
    assert argv[argv.index("--host") + 1] == "0.0.0.0"


def test_parse_vite_local_url_extracts_bound_address():
    from lionhub.serve.cli.studio import _parse_vite_local_url

    line = "  ➜  Local:   http://127.0.0.1:5174/\n"

    assert _parse_vite_local_url(line) == "http://127.0.0.1:5174"


def test_parse_vite_local_url_reflects_an_auto_incremented_port():
    """Vite bumps to the next free port when the requested one is taken; the
    parsed URL must reflect that real port, not the one that was requested."""
    from lionhub.serve.cli.studio import _parse_vite_local_url

    line = "  ➜  Local:   http://127.0.0.1:5175/\n"

    assert _parse_vite_local_url(line) == "http://127.0.0.1:5175"


def test_parse_vite_local_url_ignores_unrelated_lines():
    from lionhub.serve.cli.studio import _parse_vite_local_url

    assert _parse_vite_local_url("  VITE v5.4.10  ready in 328 ms\n") is None
    assert _parse_vite_local_url("  ➜  Network: use --host to expose\n") is None
    assert _parse_vite_local_url("") is None


def test_parse_vite_local_url_strips_ansi_color_codes():
    """npx/Vite can color this line even with a piped (non-TTY) stdout; the
    escape codes sit right around `Local:` and the URL and must not defeat
    the match, or every colored run silently falls back to a guessed URL."""
    from lionhub.serve.cli.studio import _parse_vite_local_url

    line = "  \x1b[32m➜\x1b[39m  \x1b[1mLocal\x1b[22m:   \x1b[36mhttp://127.0.0.1:5174/\x1b[39m\n"

    assert _parse_vite_local_url(line) == "http://127.0.0.1:5174"


def test_await_vite_ready_url_returns_the_parsed_startup_address():
    from unittest.mock import MagicMock

    from lionhub.serve.cli.studio import _await_vite_ready_url

    proc = MagicMock()
    proc.stdout = iter(
        [
            "  VITE v5.4.10  ready in 328 ms\n",
            "  ➜  Local:   http://127.0.0.1:5175/\n",
        ]
    )

    url = _await_vite_ready_url(proc, host="127.0.0.1", timeout=5.0)

    assert url == "http://127.0.0.1:5175"


def test_await_vite_ready_url_returns_none_when_nothing_matches():
    """If Vite never logs a Local: line before the timeout (crash, unexpected
    output format), report failure honestly instead of guessing a URL nothing
    may be listening on."""
    from unittest.mock import MagicMock

    from lionhub.serve.cli.studio import _await_vite_ready_url

    proc = MagicMock()
    proc.stdout = iter(["  some unrelated output\n"])

    url = _await_vite_ready_url(proc, host="127.0.0.1", timeout=1.0)

    assert url is None


def test_await_vite_ready_url_uses_the_first_of_multiple_network_lines(caplog):
    """Vite can print more than one Network: line (multiple interfaces);
    selection must be deterministic (the first one) and the caller must be
    told a choice was made rather than silently picking one."""
    from unittest.mock import MagicMock

    from lionhub.serve.cli.studio import _await_vite_ready_url

    proc = MagicMock()
    proc.stdout = iter(
        [
            "  ➜  Local:   http://localhost:5175/\n",
            "  ➜  Network: http://192.168.1.10:5175/\n",
            "  ➜  Network: http://100.64.0.5:5175/\n",
        ]
    )

    with caplog.at_level(logging.WARNING, logger="lionagi.cli.warn"):
        url = _await_vite_ready_url(proc, host="0.0.0.0", timeout=5.0)

    assert url == "http://192.168.1.10:5175"
    assert any("2 Network" in r.message for r in caplog.records)


def test_studio_cli_uses_core_log_channel_emitters():
    from lionhub.orchestration import console
    from lionhub.serve.cli import studio as studio_cli
    from lionhub.state import log_channels as _log_channels

    assert studio_cli.log_error is _log_channels.log_error
    assert studio_cli.warn is _log_channels.warn
    assert console.log_error is _log_channels.log_error
    assert console.warn is _log_channels.warn


def test_launch_vite_dev_passes_host_through_to_argv_and_returns_the_bound_url(
    tmp_path, monkeypatch
):
    """End-to-end (mocked Popen): the host given to _launch_vite_dev reaches the
    spawn argv, and the returned URL is the one parsed from Vite's own output.

    Wiring only — a non-loopback host selects `Network:`, not `Local:` (see
    the real-Vite tests for that host-selection claim proved against actual
    Vite output rather than a hand-built fixture)."""
    import lionhub.serve.cli.studio as studio_mod

    captured_argv = {}

    class FakeProc:
        def __init__(self):
            self.stdout = iter(
                [
                    "  ➜  Local:   http://localhost:4001/\n",
                    "  ➜  Network: http://192.168.1.50:4001/\n",
                ]
            )

    def fake_popen(argv, **kwargs):
        captured_argv["argv"] = argv
        return FakeProc()

    monkeypatch.setattr(studio_mod.subprocess, "Popen", fake_popen)

    result = studio_mod._launch_vite_dev(tmp_path, 4000, host="0.0.0.0")

    assert result is not None
    proc, url = result
    assert isinstance(proc, FakeProc)
    assert captured_argv["argv"] == ["npx", "vite", "--port", "4000", "--host", "0.0.0.0"]
    assert url == "http://192.168.1.50:4001"


def test_start_local_propagates_selected_backend_to_vite(tmp_path, monkeypatch):
    """The ``--port`` value in scope at the CLI call site must reach the launcher."""
    import lionhub.serve.cli.studio as studio_mod

    monkeypatch.setattr(studio_mod.shutil, "which", lambda name: "/usr/bin/node")
    monkeypatch.setattr(studio_mod, "_ensure_apps_importable", lambda: True)
    with (
        patch("uvicorn.run"),
        patch.object(studio_mod, "_launch_vite_dev", return_value=None) as launch,
    ):
        result = studio_mod._start_local("127.0.0.1", 45241, 4000, tmp_path, dev_mode=True)

    assert result == 0
    launch.assert_called_once_with(
        tmp_path,
        4000,
        host="127.0.0.1",
        api_host="127.0.0.1",
        api_port=45241,
    )


class _ViteProc:
    def terminate(self):
        pass

    def wait(self, timeout=None):
        return 0


def _dev_launch(
    tmp_path, monkeypatch, frontend_url, *, host="127.0.0.1", health=None, probe=None, served=None
):
    import lionhub.serve.cli.studio as studio_mod

    monkeypatch.setattr(studio_mod.shutil, "which", lambda name: "/usr/bin/node")
    monkeypatch.setattr(studio_mod, "_ensure_apps_importable", lambda: True)
    monkeypatch.setattr(
        studio_mod,
        "_daemon_health",
        probe or (lambda port, challenge=None, *, host="127.0.0.1": health),
    )
    with (
        patch("uvicorn.run") as run,
        patch.object(
            studio_mod, "_launch_vite_dev", return_value=(_ViteProc(), frontend_url)
        ) as launch,
    ):
        result = studio_mod._start_local(host, 8765, 3000, tmp_path, dev_mode=True)
    if served is not None:
        served.extend([run, launch])
    return result


def test_a_dev_launch_prints_a_link_that_pairs_only_the_page_vite_reported(
    tmp_path, monkeypatch, capsys, fresh_launch
):
    page = "http://127.0.0.1:3000"
    assert _dev_launch(tmp_path, monkeypatch, page) == 0

    line = next(text for text in capsys.readouterr().out.splitlines() if "#pair=" in text)
    assert f"{page}/#pair=" in line
    assert "it works once" in line
    code = line.split("#pair=", 1)[1]
    assert fresh_launch.is_launch_origin(page)
    assert fresh_launch.redeem_pairing_grant(code, origin="http://localhost:3000") is None
    assert fresh_launch.redeem_pairing_grant(code, origin=page) is not None


@pytest.mark.parametrize(
    ("reported", "origin"),
    [
        ("http://LocalHost:3000", "http://localhost:3000"),
        ("http://127.0.0.1:80", "http://127.0.0.1"),
        ("http://127.0.0.1:3000/", "http://127.0.0.1:3000"),
        ("http://[::1]:3000", "http://[::1]:3000"),
    ],
)
def test_a_dev_link_carries_the_origin_a_browser_sends_for_the_page_vite_reported(
    tmp_path, monkeypatch, capsys, fresh_launch, reported, origin
):
    monkeypatch.delenv("STUDIO_API_URL", raising=False)
    assert _dev_launch(tmp_path, monkeypatch, reported) == 0

    line = next(text for text in capsys.readouterr().out.splitlines() if "#pair=" in text)
    assert f"once: {origin}/#pair=" in line
    code = line.split("#pair=", 1)[1]
    assert fresh_launch.is_launch_origin(origin)
    assert fresh_launch.redeem_pairing_grant(code, origin=origin) is not None


def test_a_dev_launch_refuses_when_a_daemon_already_answers_on_its_port(
    tmp_path, monkeypatch, caplog, fresh_launch
):
    served = []
    with caplog.at_level(logging.WARNING):
        result = _dev_launch(
            tmp_path, monkeypatch, "http://127.0.0.1:3000", health={"status": "ok"}, served=served
        )

    run, launch = served
    assert result == 1
    assert "already running at http://127.0.0.1:8765" in caplog.text
    launch.assert_not_called()
    run.assert_not_called()
    assert fresh_launch._codes == {}


@pytest.mark.parametrize(
    ("bind", "running_at", "refused"),
    [("::1", "::1", True), ("127.0.0.2", "127.0.0.1", False)],
)
def test_a_dev_launch_looks_for_a_running_daemon_on_the_host_it_binds(
    tmp_path, monkeypatch, caplog, fresh_launch, bind, running_at, refused
):
    asked = []

    def probe(port, challenge=None, *, host="127.0.0.1"):
        asked.append((host, port))
        return {"status": "ok"} if host == running_at else None

    with caplog.at_level(logging.WARNING):
        result = _dev_launch(tmp_path, monkeypatch, "http://127.0.0.1:3000", host=bind, probe=probe)

    assert asked == [(bind, 8765)]
    assert result == (1 if refused else 0)
    assert ("already running at http://[::1]:8765" in caplog.text) is refused


@pytest.mark.parametrize(
    ("host", "url"),
    [
        (None, "http://127.0.0.1:8765/health"),
        ("127.0.0.1", "http://127.0.0.1:8765/health"),
        ("0.0.0.0", "http://127.0.0.1:8765/health"),
        ("::", "http://[::1]:8765/health"),
        ("0:0:0:0:0:0:0:1", "http://[::1]:8765/health"),
    ],
)
def test_the_health_probe_asks_where_a_client_reaches_the_bind_host(monkeypatch, host, url):
    import lionhub.serve.cli.studio as studio_mod
    from lionagi.ln import _ssrf
    from lionhub.serve.cli.studio_client import STUDIO_TOKEN_ENV

    monkeypatch.setenv(STUDIO_TOKEN_ENV, "synthetic-health-test")
    asked = []

    def refuse(target, timeout=None):
        asked.append((target.full_url, target.get_header("Authorization")))
        raise OSError("connection refused")

    monkeypatch.setattr(_ssrf, "open_url", refuse)
    kwargs = {} if host is None else {"host": host}

    assert studio_mod._daemon_health(8765, **kwargs) is None
    assert asked == [(url, None)]


@pytest.mark.parametrize(
    ("host", "proxy", "pairs"),
    [
        ("127.0.0.1", "http://127.0.0.1:9999", False),
        ("127.0.0.1", "http://127.0.0.1:8765/", True),
        ("127.0.0.1", "http://127.0.0.1:8765/subpath", False),
        ("127.0.0.1", "http://127.0.0.1:8765/?x=1", False),
        ("127.0.0.1", "http://user@127.0.0.1:8765", False),
        ("127.0.0.1", "http://localhost:8765", False),
        ("0.0.0.0", "http://127.0.0.1:8765", True),
        ("0.0.0.0", None, True),
        ("::", "http://[::1]:8765", True),
        ("::", None, True),
        ("0:0:0:0:0:0:0:1", "http://[::1]:8765", True),
        ("::1", "http://[0:0:0:0:0:0:0:1]:8765", True),
    ],
)
def test_a_dev_launch_prints_a_link_only_when_its_page_reaches_this_daemon(
    tmp_path, monkeypatch, capsys, caplog, fresh_launch, host, proxy, pairs
):
    if proxy is None:
        monkeypatch.delenv("STUDIO_API_URL", raising=False)
    else:
        monkeypatch.setenv("STUDIO_API_URL", proxy)
    with caplog.at_level(logging.WARNING):
        assert _dev_launch(tmp_path, monkeypatch, "http://127.0.0.1:3000", host=host) == 0

    assert ("#pair=" in capsys.readouterr().out) is pairs
    assert bool(fresh_launch._codes) is pairs
    assert ("no pairing link" in caplog.text) is not pairs


def test_a_dev_launch_serves_in_one_process(tmp_path, monkeypatch, fresh_launch):
    monkeypatch.setenv("WEB_CONCURRENCY", "2")
    served = []
    assert _dev_launch(tmp_path, monkeypatch, "http://127.0.0.1:3000", served=served) == 0

    run, _launch = served
    assert run.call_args.kwargs["workers"] == 1


def test_a_dev_launch_whose_page_address_is_unknown_mints_no_code(
    tmp_path, monkeypatch, capsys, fresh_launch
):
    assert _dev_launch(tmp_path, monkeypatch, None) == 0

    assert "#pair=" not in capsys.readouterr().out
    assert fresh_launch._codes == {}
    assert not fresh_launch._launch_origins


def _host_guard_status(host_header: str) -> int:
    """The status the daemon's Host guard gives *host_header* under the bind in the env."""
    pytest.importorskip("fastapi", reason="studio extra not installed")
    import asyncio

    from starlette.requests import Request
    from starlette.responses import JSONResponse

    from lionhub.serve.daemon.app import validate_host_header

    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/pair",
            "headers": [(b"host", host_header.encode())],
        }
    )

    async def call_next(_request):
        return JSONResponse({"ok": True})

    return asyncio.run(validate_host_header(request, call_next)).status_code


@pytest.mark.parametrize(
    ("bind", "reported", "origin"),
    [
        ("0.0.0.0", "http://192.168.1.5:3000/", "http://localhost:3000"),
        ("::", "http://192.168.1.5:3000/", "http://localhost:3000"),
        ("::", "http://[fe80::1]:3000/", "http://localhost:3000"),
        ("0.0.0.0", "http://127.0.0.1:3000/", "http://127.0.0.1:3000"),
        ("192.168.1.5", "http://192.168.1.5:3000/", "http://192.168.1.5:3000"),
        ("192.168.1.5", "http://10.0.0.7:3000/", None),
    ],
)
def test_a_dev_link_opens_its_page_at_a_host_the_daemon_answers(
    tmp_path, monkeypatch, capsys, caplog, fresh_launch, bind, reported, origin
):
    from urllib.parse import urlsplit

    monkeypatch.delenv("STUDIO_API_URL", raising=False)
    monkeypatch.setenv("LIONAGI_STUDIO_HOST", bind)
    with caplog.at_level(logging.WARNING):
        assert _dev_launch(tmp_path, monkeypatch, reported, host=bind) == 0

    links = [text for text in capsys.readouterr().out.splitlines() if "#pair=" in text]
    reported_host = urlsplit(reported).netloc
    if origin is None:
        assert links == []
        assert fresh_launch._codes == {}
        assert "no pairing link" in caplog.text
        assert _host_guard_status(reported_host) == 400
        return
    (line,) = links
    assert f"once: {origin}/#pair=" in line
    assert _host_guard_status(urlsplit(origin).netloc) == 200
    if origin != reported.rstrip("/"):
        assert _host_guard_status(reported_host) == 400
    code = line.split("#pair=", 1)[1]
    assert fresh_launch.redeem_pairing_grant(code, origin=origin) is not None


# A probe that waited for the whole body would block here, so the test bounds itself.
@pytest.mark.timeout(10, method="signal")
def test_the_health_probe_gives_up_on_a_daemon_that_trickles_its_answer():
    import threading

    import lionhub.serve.cli.studio as studio_mod

    stop = threading.Event()
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]

    def trickle():
        try:
            conn, _ = server.accept()
        except OSError:
            return
        with conn:
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 64\r\n\r\n")
            while not stop.wait(0.2):
                try:
                    conn.sendall(b" ")
                except OSError:
                    return

    feeder = threading.Thread(target=trickle, daemon=True)
    feeder.start()
    try:
        started = time.monotonic()
        assert studio_mod._daemon_health(port, deadline_s=0.5) is None
        assert time.monotonic() - started < 2.0
    finally:
        stop.set()
        server.close()
        feeder.join(5)


def test_the_health_probe_reads_a_malformed_http_answer_as_no_daemon(monkeypatch):
    import http.client

    import lionhub.serve.cli.studio as studio_mod
    from lionagi.ln import _ssrf

    def malformed(target, timeout=None):
        raise http.client.BadStatusLine("not http")

    monkeypatch.setattr(_ssrf, "open_url", malformed)

    assert studio_mod._daemon_health(8765) is None


def test_the_health_probe_still_raises_an_error_it_does_not_expect(monkeypatch):
    import lionhub.serve.cli.studio as studio_mod
    from lionagi.ln import _ssrf

    def broken(target, timeout=None):
        raise RuntimeError("not a network failure")

    monkeypatch.setattr(_ssrf, "open_url", broken)

    with pytest.raises(RuntimeError, match="not a network failure"):
        studio_mod._daemon_health(8765)


def test_launch_vite_dev_passes_selected_backend_to_proxy_env(tmp_path, monkeypatch):
    """The backend selected by ``li studio --dev`` must become Vite's proxy target."""
    import lionhub.serve.cli.studio as studio_mod

    captured_env = {}

    class FakeProc:
        stdout = iter(["  ➜  Local:   http://127.0.0.1:4000/\n"])

    def fake_popen(argv, **kwargs):
        captured_env.update(kwargs["env"])
        return FakeProc()

    monkeypatch.delenv("STUDIO_API_URL", raising=False)
    monkeypatch.setattr(studio_mod.subprocess, "Popen", fake_popen)

    result = studio_mod._launch_vite_dev(
        tmp_path,
        4000,
        host="127.0.0.1",
        api_host="127.0.0.1",
        api_port=45241,
    )

    assert result is not None
    assert captured_env["STUDIO_API_URL"] == "http://127.0.0.1:45241"


def test_launch_vite_dev_preserves_operator_proxy_override(tmp_path, monkeypatch):
    """An explicit operator target wins over the CLI-selected host and port."""
    import lionhub.serve.cli.studio as studio_mod

    captured_env = {}

    class FakeProc:
        stdout = iter(["  ➜  Local:   http://127.0.0.1:4000/\n"])

    def fake_popen(argv, **kwargs):
        captured_env.update(kwargs["env"])
        return FakeProc()

    operator_target = "http://127.0.0.1:46117"
    monkeypatch.setenv("STUDIO_API_URL", operator_target)
    monkeypatch.setattr(studio_mod.subprocess, "Popen", fake_popen)

    result = studio_mod._launch_vite_dev(
        tmp_path,
        4000,
        host="127.0.0.1",
        api_host="127.0.0.1",
        api_port=45241,
    )

    assert result is not None
    assert captured_env["STUDIO_API_URL"] == operator_target


def test_launch_vite_dev_warns_and_returns_none_when_npx_missing(tmp_path, monkeypatch, capsys):
    import lionhub.serve.cli.studio as studio_mod

    def fake_popen(argv, **kwargs):
        raise FileNotFoundError("npx not found")

    monkeypatch.setattr(studio_mod.subprocess, "Popen", fake_popen)

    result = studio_mod._launch_vite_dev(tmp_path, 4000, host="127.0.0.1")

    assert result is None
    assert "npx not found" in capsys.readouterr().err


@requires_real_vite
@pytest.mark.integration
@pytest.mark.slow
def test_vite_proxy_reaches_marker_on_cli_selected_non_default_port(monkeypatch):
    """A real Vite proxy must read the daemon selected by ``--port``, not 8765."""
    import json
    import threading
    import urllib.request
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    import lionhub.serve.cli.studio as studio_mod

    marker = "studio-dev-port-3136"

    class MarkerHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps({"marker": marker}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            return

    daemon = ThreadingHTTPServer(("127.0.0.1", 0), MarkerHandler)
    daemon_thread = threading.Thread(target=daemon.serve_forever, daemon=True)
    daemon_thread.start()
    proc = None
    monkeypatch.delenv("STUDIO_API_URL", raising=False)
    try:
        api_port = daemon.server_address[1]
        assert api_port != 8765
        result = studio_mod._launch_vite_dev(
            _FRONTEND_DIR,
            _free_port(),
            host="127.0.0.1",
            api_host="127.0.0.1",
            api_port=api_port,
        )
        assert result is not None
        proc, url = result
        assert url is not None
        with urllib.request.urlopen(f"{url}/health", timeout=5) as response:
            payload = json.load(response)
        assert payload == {"marker": marker}
    finally:
        _stop(proc)
        daemon.shutdown()
        daemon.server_close()
        daemon_thread.join(timeout=5)


@requires_real_vite
@pytest.mark.integration
@pytest.mark.slow
def test_launch_vite_dev_resolves_the_incremented_port_on_a_real_collision():
    """When the requested port is already bound, real Vite auto-increments to
    the next free one; the returned URL must carry that real port, not the
    one that was requested (a hand-built fixture can't prove auto-increment
    actually happens — this starts a real process against an occupied port)."""
    import lionhub.serve.cli.studio as studio_mod

    requested_port = _free_port()
    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    blocker.bind(("127.0.0.1", requested_port))
    blocker.listen(1)
    proc = None
    try:
        result = studio_mod._launch_vite_dev(_FRONTEND_DIR, requested_port, host="127.0.0.1")
        assert result is not None
        proc, url = result
        assert url is not None
        bound_port = int(url.rsplit(":", 1)[1])
        assert bound_port > requested_port
    finally:
        blocker.close()
        _stop(proc)


@requires_real_vite
@pytest.mark.integration
@pytest.mark.slow
def test_launch_vite_dev_selects_the_local_url_for_a_loopback_host():
    """Real Vite launched with --host 127.0.0.1 only ever prints a Local:
    line; the loopback URL must be selected."""
    import lionhub.serve.cli.studio as studio_mod

    proc = None
    try:
        result = studio_mod._launch_vite_dev(_FRONTEND_DIR, _free_port(), host="127.0.0.1")
        assert result is not None
        proc, url = result
        assert url is not None
        host = url.split("://", 1)[1].rsplit(":", 1)[0]
        assert host in ("127.0.0.1", "localhost")
    finally:
        _stop(proc)


@requires_real_vite
@pytest.mark.integration
@pytest.mark.slow
def test_launch_vite_dev_selects_a_lan_url_for_the_wildcard_host():
    """Real Vite launched with --host 0.0.0.0 prints both a loopback Local:
    line and one or more LAN Network: lines; the selected URL must be a
    Network: address, not the loopback Local: line (r1 finding: LAN binding
    was silently reduced to loopback because only Local: was ever parsed)."""
    import lionhub.serve.cli.studio as studio_mod

    proc = None
    try:
        result = studio_mod._launch_vite_dev(_FRONTEND_DIR, _free_port(), host="0.0.0.0")
        assert result is not None
        proc, url = result
        assert url is not None
        host = url.split("://", 1)[1].rsplit(":", 1)[0]
        assert host not in ("127.0.0.1", "localhost")
    finally:
        _stop(proc)


def test_await_vite_ready_url_returns_fast_and_reports_exit_code_on_early_exit(caplog):
    """A child that exits immediately (crash, missing entry point, bad cwd)
    must not stall the readiness wait for the full timeout — the reader
    thread learns about EOF promptly, and the caller reports the exit code
    plus captured output instead of a generic "check the output" message
    with nothing to check."""
    from lionhub.serve.cli.studio import _await_vite_ready_url

    proc = subprocess.Popen(  # noqa: S603
        [sys.executable, "-c", "print('starting up'); import sys; sys.exit(3)"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    start = time.monotonic()
    with caplog.at_level(logging.WARNING, logger="lionagi.cli.warn"):
        url = _await_vite_ready_url(proc, host="127.0.0.1", timeout=10.0)
    elapsed = time.monotonic() - start
    proc.wait(timeout=5)

    assert url is None
    assert elapsed < 2.0, f"took {elapsed:.2f}s — must not stall for the full timeout"
    messages = [r.message for r in caplog.records]
    assert any("exit code 3" in m for m in messages), messages
    assert any("starting up" in m for m in messages), messages


def test_host_is_loopback_classifies_numeric_and_named_loopback_hosts():
    """The whole 127.0.0.0/8 block is loopback, not just 127.0.0.1, and so
    is any ::1 form — classification must be semantic (via `ipaddress`),
    not an exact-string allowlist."""
    from lionhub.serve.cli.studio import _host_is_loopback

    assert _host_is_loopback("127.0.0.1") is True
    assert _host_is_loopback("127.0.0.2") is True
    assert _host_is_loopback("::1") is True
    assert _host_is_loopback("localhost") is True
    assert _host_is_loopback("LocalHost") is True
    assert _host_is_loopback("Studio.LOCALHOST") is True


def test_host_is_loopback_rejects_wildcard_lan_and_hostname():
    from lionhub.serve.cli.studio import _host_is_loopback

    assert _host_is_loopback("0.0.0.0") is False
    assert _host_is_loopback("::") is False
    assert _host_is_loopback("192.168.1.5") is False
    assert _host_is_loopback("my-machine.example.com") is False


def test_launch_vite_dev_selects_the_local_url_for_a_non_default_loopback_host(
    tmp_path, monkeypatch
):
    """127.0.0.2 is a valid loopback address but not the exact string
    "127.0.0.1"; it must still route to the Local: parser and resolve to
    the address Vite actually printed."""
    import lionhub.serve.cli.studio as studio_mod

    class FakeProc:
        def __init__(self):
            self.stdout = iter(["  ➜  Local:   http://127.0.0.2:4001/\n"])

    monkeypatch.setattr(studio_mod.subprocess, "Popen", lambda argv, **kwargs: FakeProc())

    result = studio_mod._launch_vite_dev(tmp_path, 4000, host="127.0.0.2")

    assert result is not None
    proc, url = result
    assert url == "http://127.0.0.2:4001"


def test_backend_starts_from_a_pip_install_without_apps_tree(monkeypatch, capsys):
    """A wheel install has no apps/ tree next to the package. The backend app
    lives inside the package itself, so backend-only startup (the default
    hosted mode and --no-frontend) must not be gated on finding the repo."""
    import lionhub.serve.cli.studio as studio_mod

    monkeypatch.setattr(studio_mod, "_find_repo_root", lambda: None)
    with _stubbed_serve() as mock_run:
        result = studio_mod._start_backend_only("127.0.0.1", 8765)

    assert result == 0
    mock_run.assert_called_once()
    captured = capsys.readouterr()
    assert "studio backend not found" not in captured.err


# lionagi 2.0.0 stops shipping the application: a launch that serves it says so, once


@pytest.fixture()
def bundled_warning(monkeypatch):
    """The Studio CLI module with no warning given yet and its console line recorded."""
    import lionhub.serve.cli.studio as studio_mod

    lines: list[str] = []
    monkeypatch.setattr(studio_mod, "_bundled_application_warned", False)
    monkeypatch.setattr(studio_mod, "warn", lines.append)
    monkeypatch.setattr(studio_mod, "console_lines", lines, raising=False)
    return studio_mod


def _bundled_warnings(caught) -> list:
    return [
        item
        for item in caught
        if issubclass(item.category, DeprecationWarning)
        and "ships inside lionagi" in str(item.message)
    ]


@pytest.mark.parametrize("argv", [["studio", "--no-open"], ["studio", "--no-frontend"]])
def test_a_launch_says_once_that_2_0_0_stops_shipping_the_application(bundled_warning, argv):
    from lionagi._deprecation import REMOVAL_RELEASE
    from lionagi._moved import HUB_STAYS
    from lionhub.serve.cli.main import main

    with _stubbed_serve() as mock_run, warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        assert main(argv) == 0
    mock_run.assert_called_once()
    found = _bundled_warnings(caught)
    assert len(found) == 1, [str(item.message) for item in caught]
    message = str(found[0].message)
    assert f"lionagi {REMOVAL_RELEASE} no longer includes it" in message
    assert HUB_STAYS in message
    assert found[0].filename == bundled_warning.__file__
    assert bundled_warning.console_lines == [message]


def test_a_second_launch_in_the_same_process_does_not_repeat_it(bundled_warning):
    with _stubbed_serve(), warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        assert bundled_warning._start_backend_only("127.0.0.1", 8765) == 0
        assert bundled_warning._start_backend_only("127.0.0.1", 8765) == 0
    assert len(_bundled_warnings(caught)) == 1
    assert len(bundled_warning.console_lines) == 1


def test_the_dev_launch_says_it_too(bundled_warning, tmp_path, monkeypatch):
    monkeypatch.setattr(bundled_warning.shutil, "which", lambda name: "/usr/bin/node")
    monkeypatch.setattr(bundled_warning, "_ensure_apps_importable", lambda: True)
    with (
        _stubbed_serve() as mock_run,
        patch.object(bundled_warning, "_launch_vite_dev", return_value=None),
        warnings.catch_warnings(record=True) as caught,
    ):
        warnings.simplefilter("always")
        assert bundled_warning._start_local("127.0.0.1", 45241, 4000, tmp_path, True) == 0
    mock_run.assert_called_once()
    assert len(_bundled_warnings(caught)) == 1
    assert len(bundled_warning.console_lines) == 1


def test_an_absent_application_is_reported_without_it(bundled_warning, monkeypatch):
    import uvicorn

    monkeypatch.setattr(bundled_warning, "_studio_application_missing", lambda: True)

    def run(*args, **kwargs):
        raise AssertionError("the server started without an application")

    monkeypatch.setattr(uvicorn, "run", run)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        assert bundled_warning._start_backend_only("127.0.0.1", 8765) == 1
    assert _bundled_warnings(caught) == []
    assert bundled_warning.console_lines == []


def test_pairing_with_a_running_daemon_serves_nothing_and_says_nothing(
    bundled_warning, monkeypatch
):
    import uvicorn

    monkeypatch.setattr(bundled_warning, "_code_from_running_daemon", lambda port: "a-code")

    def run(*args, **kwargs):
        raise AssertionError("a second server started")

    monkeypatch.setattr(uvicorn, "run", run)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        assert bundled_warning._start_hosted("127.0.0.1", 8765, no_open=True) == 0
    assert _bundled_warnings(caught) == []
    assert bundled_warning.console_lines == []


# pairing: `li studio` opens the hosted page with a one-time code, never the bearer


@pytest.fixture()
def fresh_launch(monkeypatch):
    import lionhub.serve.daemon.launch_access as launch_access

    monkeypatch.setattr(launch_access, "_bearer", None)
    monkeypatch.setattr(launch_access, "_codes", {})
    monkeypatch.setattr(launch_access, "_launch_codes", {})
    monkeypatch.setattr(launch_access, "_launch_origins", set())
    return launch_access


def _interactive(monkeypatch):
    import lionhub.serve.cli.studio as studio_cli

    monkeypatch.setattr(studio_cli.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(studio_cli.sys.stdout, "isatty", lambda: True)


def test_studio_opens_the_hosted_page_with_a_code_this_daemon_redeems(monkeypatch, fresh_launch):
    _interactive(monkeypatch)
    with _stubbed_serve() as mock_run, patch("webbrowser.open", return_value=True) as mock_open:
        from lionhub.serve.cli.main import main

        assert main(["studio"]) == 0

    mock_run.assert_called_once()
    (url,) = mock_open.call_args.args
    code = url.split("#pair=", 1)[1]
    bearer = fresh_launch.redeem_pairing_code(code)
    assert bearer is not None
    assert bearer not in url
    assert bearer not in os.environ.values()
    assert "LIONAGI_STUDIO_AUTH_TOKEN" not in os.environ


def test_studio_names_the_daemon_port_when_it_is_not_the_default(monkeypatch, fresh_launch):
    _interactive(monkeypatch)
    with _stubbed_serve(), patch("webbrowser.open", return_value=True) as mock_open:
        from lionhub.serve.cli.main import main

        assert main(["studio", "--port", "8766"]) == 0

    (url,) = mock_open.call_args.args
    assert url.startswith("https://lion-studio.khive.ai/?api=http://127.0.0.1:8766#pair=")


def test_studio_prints_the_paired_link_when_it_opens_no_browser(capsys, fresh_launch):
    with _stubbed_serve(), patch("webbrowser.open") as mock_open:
        from lionhub.serve.cli.main import main

        assert main(["studio", "--no-open"]) == 0

    mock_open.assert_not_called()
    line = next(text for text in capsys.readouterr().out.splitlines() if "#pair=" in text)
    assert "it works once" in line
    assert fresh_launch.redeem_pairing_code(line.split("#pair=", 1)[1]) is not None


def test_studio_pairs_with_a_daemon_already_running_instead_of_starting_one(monkeypatch, capsys):
    import lionhub.serve.cli.studio as studio_cli

    _interactive(monkeypatch)
    monkeypatch.setattr(studio_cli, "_code_from_running_daemon", lambda port: "code-from-daemon")
    with _stubbed_serve() as mock_run, patch("webbrowser.open", return_value=True) as mock_open:
        from lionhub.serve.cli.main import main

        assert main(["studio"]) == 0

    mock_run.assert_not_called()
    mock_open.assert_called_once_with("https://lion-studio.khive.ai/#pair=code-from-daemon")
    assert "already running" in capsys.readouterr().out


def test_studio_stops_when_a_running_daemon_will_not_pair(monkeypatch, capsys):
    import lionhub.serve.cli.studio as studio_cli

    def _refuse(port):
        raise studio_cli._PairingRefusedError("HTTP 404")

    monkeypatch.setattr(studio_cli, "_code_from_running_daemon", _refuse)
    with _stubbed_serve() as mock_run, patch("webbrowser.open") as mock_open:
        from lionhub.serve.cli.main import main

        assert main(["studio"]) == 1

    mock_run.assert_not_called()
    mock_open.assert_not_called()
    assert "HTTP 404" in capsys.readouterr().err


@contextlib.contextmanager
def _loopback_server(routes, prove=None):
    """A real HTTP server on 127.0.0.1 answering ``routes[(method, path)] -> (status, body)``.

    With ``prove``, a request carrying ``?challenge=`` also gets
    ``proof = prove(challenge, port)``, where ``port`` is this server's own port.
    """
    import http.server
    import json
    import threading
    import urllib.parse

    seen = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def _answer(self, method):
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            seen.append((method, self.path, dict(self.headers)))
            path, _, query = self.path.partition("?")
            status, body = routes.get((method, path), (404, {"detail": "Not Found"}))
            challenge = urllib.parse.parse_qs(query).get("challenge", [None])[0]
            if prove is not None and challenge is not None and status == 200:
                body = {**body, "proof": prove(challenge, self.server.server_address[1])}
            payload = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self):
            self._answer("GET")

        def do_POST(self):
            self._answer("POST")

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1], seen
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_a_running_lionagi_daemon_issues_a_code_over_its_reconnect_socket(
    daemon_probe, monkeypatch
):
    """The launcher asks a running daemon for a code over the same-user socket,
    never over HTTP: a program that can only speak HTTP cannot get one."""
    import lionhub.serve.daemon.launch_access as launch_access
    import lionhub.serve.daemon.reconnect as reconnect

    monkeypatch.delenv("LIONAGI_STUDIO_AUTH_TOKEN", raising=False)
    # A unix socket path is bounded at about 100 bytes, shorter than some test
    # temporary directories.
    with tempfile.TemporaryDirectory(prefix="studio-r", dir="/tmp") as directory:
        socket_path = Path(directory) / "r.sock"
        monkeypatch.setattr(reconnect, "default_socket_path", lambda *args: socket_path)
        codes = iter(["abc"])
        channel = reconnect.ReconnectChannel(
            socket_path, lambda: next(codes), _uid_reader=lambda _conn: os.getuid()
        )
        routes = {("GET", "/health"): (200, {"status": "ok"})}
        prove = functools.partial(reconnect.port_proof, channel.key)
        with _loopback_server(routes, prove=prove) as (port, seen):
            launch_access.reset_launch_access()
            channel.start()
            try:
                assert daemon_probe(port) == "abc"
            finally:
                channel.stop()

    assert all(method == "GET" for method, _, _ in seen)
    challenges = [path for _, path, _ in seen if "challenge=" in path]
    assert len(challenges) == 1


@contextlib.contextmanager
def _socket_daemon(monkeypatch, code="code-of-the-socket-daemon"):
    """A real reconnect channel on a short socket path that ``li studio`` will read."""
    import lionhub.serve.daemon.reconnect as reconnect

    with tempfile.TemporaryDirectory(prefix="studio-r", dir="/tmp") as directory:
        socket_path = Path(directory) / "r.sock"
        monkeypatch.setattr(reconnect, "default_socket_path", lambda *args: socket_path)
        channel = reconnect.ReconnectChannel(
            socket_path, lambda: code, _uid_reader=lambda _conn: os.getuid()
        )
        channel.start()
        try:
            yield channel
        finally:
            channel.stop()


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="no unix sockets")
def test_a_daemon_on_the_port_that_does_not_hold_the_sockets_key_gets_no_code(
    daemon_probe, monkeypatch
):
    """Two daemons share one state directory: the socket answers for the first,
    and the second, on the port asked for, cannot prove it holds that key."""
    import secrets

    import lionhub.serve.cli.studio as studio_cli
    import lionhub.serve.daemon.reconnect as reconnect

    other_key = secrets.token_bytes(32)
    routes = {("GET", "/health"): (200, {"status": "ok"})}
    with _socket_daemon(monkeypatch) as channel:
        assert other_key != channel.key
        prove = functools.partial(reconnect.port_proof, other_key)
        with _loopback_server(routes, prove=prove) as (port, _):
            with pytest.raises(studio_cli._PairingRefusedError, match="another daemon") as caught:
                daemon_probe(port)

    assert f"port {port}" in str(caught.value)
    assert "code-of-the-socket-daemon" not in str(caught.value)


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="no unix sockets")
def test_a_listener_relaying_the_sockets_daemon_from_another_port_gets_no_code(
    daemon_probe, monkeypatch
):
    """A listener that forwards the challenge to the real daemon gets back a proof
    for the real daemon's own port, which is not the port the launcher asked."""
    import lionhub.serve.cli.studio as studio_cli
    import lionhub.serve.daemon.reconnect as reconnect

    routes = {("GET", "/health"): (200, {"status": "ok"})}
    with _socket_daemon(monkeypatch) as channel:

        def relayed(challenge, port):
            return reconnect.port_proof(channel.key, challenge, port + 1)

        with _loopback_server(routes, prove=relayed) as (port, _):
            with pytest.raises(studio_cli._PairingRefusedError, match="another daemon"):
                daemon_probe(port)


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="no unix sockets")
def test_a_daemon_that_answers_no_proof_gets_no_code(daemon_probe, monkeypatch):
    import lionhub.serve.cli.studio as studio_cli

    with _socket_daemon(monkeypatch):
        with _loopback_server({("GET", "/health"): (200, {"status": "ok"})}) as (port, _):
            with pytest.raises(studio_cli._PairingRefusedError, match="another daemon"):
                daemon_probe(port)


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="no unix sockets")
def test_a_proof_that_is_not_ascii_is_refused_like_a_wrong_one(daemon_probe, monkeypatch):
    """compare_digest raises on a non-ASCII string, which would end the launch with a traceback
    rather than the refusal."""
    import lionhub.serve.cli.studio as studio_cli

    routes = {("GET", "/health"): (200, {"status": "ok"})}
    with _socket_daemon(monkeypatch):
        with _loopback_server(routes, prove=lambda _challenge, _port: "\u00e9" * 32) as (port, _):
            with pytest.raises(studio_cli._PairingRefusedError, match="another daemon"):
                daemon_probe(port)


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="no unix sockets")
def test_a_reconnect_socket_another_user_serves_gets_no_code(daemon_probe, monkeypatch):
    import lionhub.serve.cli.studio as studio_cli
    import lionhub.serve.daemon.reconnect as reconnect

    other_uid = 0 if os.getuid() != 0 else 1
    routes = {("GET", "/health"): (200, {"status": "ok"})}
    with _socket_daemon(monkeypatch, code="rogue-code") as channel:
        prove = functools.partial(reconnect.port_proof, channel.key)
        with _loopback_server(routes, prove=prove) as (port, _):
            # Control: served as this user, the same socket and listener pair.
            assert daemon_probe(port) == "rogue-code"
            monkeypatch.setattr(reconnect, "peer_uid", lambda _conn: other_uid)
            with pytest.raises(studio_cli._PairingRefusedError, match="runs as user") as caught:
                daemon_probe(port)
    assert "rogue-code" not in str(caught.value)


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="no unix sockets")
def test_li_studio_on_a_port_whose_daemon_does_not_own_the_socket_exits_1_without_a_link(
    daemon_probe, monkeypatch, capsys
):
    import secrets

    import lionhub.serve.cli.studio as studio_cli
    import lionhub.serve.daemon.reconnect as reconnect

    monkeypatch.setattr(studio_cli, "_code_from_running_daemon", daemon_probe)
    routes = {("GET", "/health"): (200, {"status": "ok"})}
    prove = functools.partial(reconnect.port_proof, secrets.token_bytes(32))
    with _socket_daemon(monkeypatch), _loopback_server(routes, prove=prove) as (port, _):
        with _stubbed_serve() as mock_run, patch("webbrowser.open") as mock_open:
            from lionhub.serve.cli.main import main

            assert main(["studio", "--port", str(port)]) == 1

    mock_run.assert_not_called()
    mock_open.assert_not_called()
    captured = capsys.readouterr()
    assert "#pair=" not in captured.out
    assert "another daemon" in captured.err


def test_a_running_daemon_without_a_reconnect_socket_refuses(daemon_probe, monkeypatch, tmp_path):
    import lionhub.serve.cli.studio as studio_cli
    import lionhub.serve.daemon.reconnect as reconnect

    monkeypatch.setattr(reconnect, "default_socket_path", lambda *args: tmp_path / "absent.sock")
    with _loopback_server({("GET", "/health"): (200, {"status": "ok"})}) as (port, _):
        with pytest.raises(studio_cli._PairingRefusedError, match="restart the daemon"):
            daemon_probe(port)


def test_a_platform_without_unix_sockets_says_to_restart_the_daemon(daemon_probe, monkeypatch):
    import lionhub.serve.cli.studio as studio_cli
    import lionhub.serve.daemon.reconnect as reconnect

    monkeypatch.setattr(reconnect, "unix_sockets_supported", lambda: False)
    with _loopback_server({("GET", "/health"): (200, {"status": "ok"})}) as (port, _):
        with pytest.raises(studio_cli._PairingRefusedError, match="restart the daemon"):
            daemon_probe(port)


def test_another_program_on_the_port_is_not_a_daemon(daemon_probe):
    with _loopback_server({("GET", "/health"): (200, {"hello": "world"})}) as (port, seen):
        assert daemon_probe(port) is None
    assert all(method == "GET" for method, _, _ in seen)


def test_nothing_listening_is_not_a_daemon(daemon_probe):
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    assert daemon_probe(port) is None


def test_an_older_daemon_without_a_reconnect_socket_refuses(daemon_probe, monkeypatch, tmp_path):
    import lionhub.serve.cli.studio as studio_cli
    import lionhub.serve.daemon.reconnect as reconnect

    monkeypatch.setattr(reconnect, "default_socket_path", lambda *args: tmp_path / "absent.sock")
    with _loopback_server({("GET", "/health"): (200, {"status": "ok"})}) as (port, _):
        with pytest.raises(studio_cli._PairingRefusedError, match="reconnect socket"):
            daemon_probe(port)
