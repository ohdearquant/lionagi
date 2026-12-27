# Shared test configuration for the repository.

# Run directory isolation: must stay above every other import in this file,
# since lionagi._paths binds LIONAGI_HOME/RUNS_ROOT at import time. See
# docs/internals/ci.md#run-directory-isolation for why the redirect is
# unconditional and what LIONAGI_TEST_HOME is for.
import atexit
import os
import shutil
import sys
import tempfile


def _remove_test_home(root):
    """Delete the suite's temporary root; report to stderr rather than raise if it survives.

    Runs from ``atexit`` after the session pytest reported on is over, so a
    raised exception here has no test to attach to. Only OSError/RecursionError
    (permissions, a busy file, a full disk, or rmtree exhausting the stack on a
    deep tree) are turned into a message; anything else is a bug in this
    function, not a cleanup failure, and is left to propagate.
    """
    try:
        shutil.rmtree(root)
    except (OSError, RecursionError) as e:
        sys.stderr.write(
            f"\nlionagi tests: could not remove the temporary run directory {root}\n"
            f"  {e}\n"
            "  It is still on disk; remove it by hand.\n"
        )


if os.environ.get("LIONAGI_TEST_HOME"):
    os.environ["LIONAGI_HOME"] = os.environ["LIONAGI_TEST_HOME"]
else:
    _TEST_LIONAGI_HOME = tempfile.mkdtemp(prefix="lionagi-tests-")
    os.environ["LIONAGI_HOME"] = _TEST_LIONAGI_HOME
    atexit.register(_remove_test_home, _TEST_LIONAGI_HOME)

# A machine-wide agent cap exported by the calling shell would make every test that spawns a
# CLI child wait for, or be refused, a slot held by work outside the suite. Tests that exercise
# admission set their own caps.
for _name in [
    name
    for name in os.environ
    if name.startswith("LIONAGI_MAX_SUBAGENTS") or name == "LIONAGI_SUBAGENT_ADMIT_WAIT_SECONDS"
]:
    del os.environ[_name]

# The provider layer reads $CODEX_HOME (global codex config and config
# profiles). Tests must never see the developer's real ~/.codex OR an
# externally exported CODEX_HOME: a machine-local model_reasoning_effort would
# change what the builders emit for an effort-less codex spawn, so the
# replacement is unconditional. Tests that need a config write into this
# directory or monkeypatch CODEX_HOME themselves.
_TEST_CODEX_HOME = tempfile.mkdtemp(prefix="lionagi-tests-codex-")
os.environ["CODEX_HOME"] = _TEST_CODEX_HOME
atexit.register(_remove_test_home, _TEST_CODEX_HOME)

# Discovery reads the user-level `.lionagi` (profiles, MCP config, settings)
# through $HOME on every call, so a run that keeps the developer's HOME hands
# any test that builds a profiled agent the real directory. The replacement is
# unconditional, made before anything imports lionagi, and inherited by every
# child process the suite starts. Tests that need a user-level directory write
# into this one or monkeypatch HOME themselves.
_TEST_USER_HOME = os.path.realpath(tempfile.mkdtemp(prefix="lionagi-tests-home-"))
os.environ["HOME"] = _TEST_USER_HOME
atexit.register(_remove_test_home, _TEST_USER_HOME)

if "lionagi._paths" in sys.modules:
    # The constants are already bound to the old value, so the redirect above
    # did nothing and every run-directory write in this session lands in the
    # real one. Fail here rather than let the suite report itself as isolated.
    raise RuntimeError(
        "lionagi._paths was imported before tests/_shared_conftest.py could redirect "
        "LIONAGI_HOME; the run directory used by this session is not isolated."
    )

# A key in a developer's own dotenv file is no key of the suite's.
import lionagi.config as _config  # noqa: E402

_config.settings._dotenv_files = ()

import asyncio
import json
import signal
import socket
import subprocess
import types

import pytest


@pytest.fixture(autouse=True)
def _keep_the_interpreter_default_sigpipe():
    """Stop one test's signal policy from following every later test.

    The CLI sets SIGPIPE to SIG_DFL on entry (so `li ... | head` dies quietly
    when head exits, instead of a traceback), but signal.signal is
    process-wide and permanent, so a test that drives the CLI in-process
    would otherwise hand that disposition to every later test in the worker.
    That matters because Python's default, SIG_IGN, is what several things
    under test rely on -- asyncio's event-loop shutdown writes to its
    self-pipe's write end after the read end is closed, expects the
    resulting OSError, and swallows it. Under SIG_DFL the kernel kills the
    process on that write instead: no traceback, no failing assertion, just
    a worker that stopped, blamed on whichever test it happened to be
    holding. Restoring the disposition after each test keeps that failure
    mode inside the test that actually changes the policy.
    """
    import signal

    previous = signal.getsignal(signal.SIGPIPE)
    try:
        yield
    finally:
        if signal.getsignal(signal.SIGPIPE) is not previous:
            signal.signal(signal.SIGPIPE, previous)


# Hypothesis: coverage instrumentation (5-10x slowdown) makes the default
# 200ms deadline trip on async property tests. Register a "ci" profile with
# no deadline and load it whenever coverage is active or CI=true.
try:
    from hypothesis import HealthCheck, settings

    settings.register_profile(
        "ci",
        deadline=None,
        suppress_health_check=[HealthCheck.too_slow],
    )
    import os as _os

    if _os.environ.get("CI") or "coverage" in sys.modules or sys.gettrace() is not None:
        settings.load_profile("ci")
except ImportError:
    # hypothesis not installed (e.g., light test runs)
    pass


@pytest.fixture
def plugin_home(monkeypatch, tmp_path):
    """Point HOME at a scratch dir and cd into it, so plugin discovery only sees test bundles.

    LIONAGI_HOME names ``.lionagi`` in that dir too, so the user settings file a test writes
    there is the one lionagi reads.
    """
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LIONAGI_HOME", str(tmp_path / ".lionagi"))
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.fixture
def write_plugin(plugin_home):
    """Factory: write_plugin(dir_name, manifest_yaml, files={"rel/path": "content"}) -> bundle dir.

    Writes under the global ``~/.lionagi/plugins/<dir_name>/`` (== ``plugin_home``
    since HOME and cwd are the same scratch dir here).
    """

    def _write(dir_name, manifest_yaml, files=None):
        bundle = plugin_home / ".lionagi" / "plugins" / dir_name
        bundle.mkdir(parents=True, exist_ok=True)
        (bundle / "plugin.yaml").write_text(manifest_yaml)
        for rel, content in (files or {}).items():
            p = bundle / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content)
        return bundle

    return _write


@pytest.fixture(autouse=True)
def _reset_plugin_registry():
    """Reset PluginRegistry's process-lifetime scan cache around every test.

    The registry caches its filesystem scan (keyed off HOME/.lionagi) for the
    life of the process, mirroring EndpointRegistry's ``_ensure_loaded``
    pattern. Tests routinely monkeypatch HOME per-test, so without a reset the
    first test to touch plugin resolution would leak its cached snapshot into
    every later test in the same worker.
    """
    from lionagi.plugins import PluginRegistry

    PluginRegistry.reset()
    yield
    PluginRegistry.reset()


@pytest.fixture
def offline_cli_teardown(monkeypatch):
    """Block process creation, signals and network calls in opted-in teardown tests."""

    def forbid(*_args, **_kwargs):
        raise AssertionError("real subprocess, signal or network operation in an offline CLI test")

    for target, names in (
        (subprocess, ("Popen", "run", "call", "check_call", "check_output")),
        (asyncio, ("create_subprocess_exec", "create_subprocess_shell")),
        (socket.socket, ("connect", "connect_ex", "sendto")),
        (socket, ("create_connection",)),
    ):
        for name in names:
            monkeypatch.setattr(target, name, forbid)
    for name in ("kill", "killpg", "getpgid", "system"):
        monkeypatch.setattr(os, name, forbid, raising=False)
    for name in ("pthread_kill", "raise_signal"):
        if hasattr(signal, name):
            monkeypatch.setattr(signal, name, forbid)
