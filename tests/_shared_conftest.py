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

# A store URL exported by the calling shell outranks LIONAGI_HOME, so without this a suite run
# from that shell would open the caller's real store. The settings loader matches environment
# names without regard to case, so every spelling goes. Tests that need the setting set their own.
for _name in [name for name in os.environ if name.upper() == "LIONAGI_STATE_DB_URL"]:
    del os.environ[_name]

# The settings loader also reads `.env` under LIONAGI_HOME, in this process and in every lionagi
# child the suite starts. A test home chosen on purpose may hold one; a store URL in it would
# send the suite to that store, so the session refuses to start rather than read it.
if os.environ.get("LIONAGI_TEST_HOME"):
    from dotenv import dotenv_values

    _home_dotenv = os.path.join(os.environ["LIONAGI_TEST_HOME"], ".env")
    if os.path.isfile(_home_dotenv) and any(
        value is not None and str(key).upper() == "LIONAGI_STATE_DB_URL"
        for key, value in dotenv_values(_home_dotenv).items()
    ):
        raise RuntimeError(
            f"{_home_dotenv} sets LIONAGI_STATE_DB_URL, so the tests would open that store; "
            "remove the line or choose another LIONAGI_TEST_HOME."
        )

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_DOTENV_FILES = (".env", ".env.local", ".secrets.env")


def _refuse_a_store_url_in_dotenv_files(repo_root, workdir):
    """Stop the session when a dotenv file the settings loader reads names a state store.

    The settings loader reads these three files from the working directory of every lionagi
    process: this one, which runs from ``workdir``, and the children the suite starts, many of
    them from ``repo_root``. A store URL in one of them would send those processes to that store
    however LIONAGI_HOME was redirected. Each file is parsed as the loader parses it, so a
    commented-out line, or the name with no value, is no setting, and names are compared without regard to case, as the loader
    compares them. Every file found is named in one message with what to do about it.
    """
    from dotenv import dotenv_values

    found = []
    seen = set()
    for directory, remedy in (
        (repo_root, "move the line out of that file"),
        (workdir, "move the line out of that file or run the tests from another directory"),
    ):
        for name in _DOTENV_FILES:
            path = os.path.realpath(os.path.join(directory, name))
            if path in seen or not os.path.isfile(path):
                continue
            seen.add(path)
            for key, value in dotenv_values(path, encoding="utf-8").items():
                if value is not None and str(key).upper() == "LIONAGI_STATE_DB_URL":
                    found.append(f"  {path} sets {key}: {remedy}.")
    if found:
        raise RuntimeError(
            "A dotenv file names a state store, so the tests and the lionagi processes they start "
            "would open it:\n" + "\n".join(found)
        )


_refuse_a_store_url_in_dotenv_files(_REPO_ROOT, os.getcwd())

# A machine-wide agent cap exported by the calling shell would make every test that spawns a
# CLI child wait for, or be refused, a slot held by work outside the suite. Tests that exercise
# admission set their own caps.
for _name in [
    name
    for name in os.environ
    if name.startswith("LIONAGI_MAX_SUBAGENTS") or name == "LIONAGI_SUBAGENT_ADMIT_WAIT_SECONDS"
]:
    del os.environ[_name]

# A suite run by an agent lionagi started inherits that agent's depth, and lionagi reads it once
# at import, so it goes before anything imports lionagi; _outside_any_agent below covers the rest.
os.environ.pop("LIONAGI_AGENT_DEPTH", None)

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

if "lionagi.config" in sys.modules:
    # Settings are read once, when lionagi.config is first imported, so a store URL the caller
    # exported is already bound and removing it above changed nothing. lionagi.config imports
    # lionagi._paths, so this check goes first to name the settings that were read.
    raise RuntimeError(
        "lionagi.config was imported before tests/_shared_conftest.py could remove "
        "LIONAGI_STATE_DB_URL; this session's settings may name the caller's store."
    )

if "lionagi._paths" in sys.modules:
    # The constants are already bound to the old value, so the redirect above
    # did nothing and every run-directory write in this session lands in the
    # real one. Fail here rather than let the suite report itself as isolated.
    raise RuntimeError(
        "lionagi._paths was imported before tests/_shared_conftest.py could redirect "
        "LIONAGI_HOME; the run directory used by this session is not isolated."
    )

# The check above refuses a session whose dotenv files name a store. This process's settings
# still drop any store URL they hold, before any module binds them, so a store the check did not
# see is not opened by a test here either. Tests that need the setting set their own.
import lionagi.config as _config  # noqa: E402

if _config.settings.LIONAGI_STATE_DB_URL is not None:
    _config.settings = _config.settings.model_copy(update={"LIONAGI_STATE_DB_URL": None})
    _config.AppSettings._instance = _config.settings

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


@pytest.fixture(autouse=True)
def _no_child_env_notice():
    """The child_env notice is logged by whichever launch comes first in the process, so any test
    that reads the log could find it. Yields a call that lets it through, for a test of the notice."""
    import logging

    def drop(record):
        return not str(record.msg).startswith("child_env: under mode allow-list")

    log = logging.getLogger("lionagi.providers._cli_subprocess")
    log.addFilter(drop)
    yield lambda: log.removeFilter(drop)
    log.removeFilter(drop)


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
def _outside_any_agent(monkeypatch: pytest.MonkeyPatch):
    """Run every test as if the suite had been started by hand, outside any agent.

    A suite an agent runs inherits that agent's depth and runs under its
    process, so every test that starts a CLI child in this process would be refused as a nested
    agent. Tests of that refusal set their own depth and ancestry. A test that starts lionagi in
    a subprocess is not covered: the child reads its real ancestry and, under an agent, is
    refused, which is the behaviour, not a fault of the test.
    """
    # setenv first so teardown also removes a depth a test's stamp writes straight into
    # os.environ: delenv alone records nothing to restore when the name was absent.
    monkeypatch.setenv("LIONAGI_AGENT_DEPTH", "0")
    monkeypatch.delenv("LIONAGI_AGENT_DEPTH")
    try:
        from lionhub.providers import _subagent_admission
    except ImportError:
        # Without the hub nothing in this process starts a CLI agent, so no admission state
        # is left to clear.
        return

    monkeypatch.setattr(_subagent_admission, "_INHERITED_AGENT_DEPTH", 0)
    monkeypatch.setattr(_subagent_admission, "_ancestor_agent_depth", lambda: (0, None))
    monkeypatch.setattr(_subagent_admission, "_child_agent_depth", 1)


@pytest.fixture(autouse=True)
def _contain_the_frontend_dist_variable(monkeypatch: pytest.MonkeyPatch):
    """Stop the CLI's frontend-dist path from following every later test.

    ``studio/cli.py`` sets ``LIONAGI_STUDIO_FRONTEND_DIST`` directly in
    ``os.environ`` on the production start path -- correctly, since the app
    reads it at import to decide whether to mount the SPA. But a test that
    drives that path leaves the variable set for every later test in the same
    worker, and those tests then build an app with the SPA mounted without
    asking for one.

    The failures that causes do not look like leakage. The SPA's 404 handler
    answers unrouted paths with the shell at 200, and mounting it registers an
    extra route, so what shows up is a traversal assertion getting 200 instead
    of 404 in one file and a route-count baseline off by one in another --
    both far from the test that actually set the variable, and both dependent
    on execution order, so neither reproduces when its own file is run alone.

    This removes an inherited value before each test. If the name was already
    absent, ``delenv`` records no original value to restore, so a later raw
    write to ``os.environ`` must be cleaned up by that test. Tests that want
    the SPA mounted should use ``monkeypatch.setenv`` so teardown restores the
    prior value.
    """
    monkeypatch.delenv("LIONAGI_STUDIO_FRONTEND_DIST", raising=False)


@pytest.fixture(autouse=True)
def _no_child_sandbox_by_default(monkeypatch: pytest.MonkeyPatch):
    """Keep the CLI child sandbox out of tests that do not ask for it.

    The sandbox is on by default, so every Claude Code argv would gain a ``--settings`` flag
    and a ``claude --version`` probe, and the policy would be read from the developer's own
    ``~/.lionagi/settings.yaml``. This makes the settings source answer "disabled" for each
    test. Tests of the sandbox itself pass their settings explicitly or restore the real
    source.
    """
    try:
        import importlib

        child_sandbox = importlib.import_module("lionhub.agent.child_sandbox")
    except ImportError:
        return
    monkeypatch.setattr(
        child_sandbox, "_global_settings", lambda: {"child_sandbox": {"enabled": False}}
    )


@pytest.fixture(autouse=True)
def _close_the_scheduler_store():
    """Close the store connection the process-wide scheduler keeps open.

    Any schedule write opens it, and only a daemon shutdown closes it. Left open, its worker
    thread outlives the test's event loop and can fail an unrelated test later on.
    """
    yield
    engine = sys.modules.get("lionhub.orchestration.scheduler.engine")
    service = getattr(getattr(engine, "scheduler", None), "_svc", None)
    if getattr(service, "_db", None) is None:
        return
    import asyncio

    # A loop of its own: asyncio.run would clear the thread's current loop for later tests.
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(service.close())
    finally:
        loop.close()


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
def ensure_fake_lionagi(monkeypatch):
    """Install minimal lionagi stubs if the real package is absent."""
    if "lionagi" in sys.modules:
        # Real lionagi present; do nothing.
        yield
        return

    pkg = types.ModuleType("lionagi")

    # ln: provide lcall (with optional flatten) and json_dumps
    ln_ns = types.SimpleNamespace()

    def lcall(items, func, *args, flatten=False, output_flatten=False, **kwargs):
        results = []
        for x in items:
            r = func(x, *args, **kwargs)
            if (flatten or output_flatten) and isinstance(r, list):
                results.extend(r)
            else:
                results.append(r)
        return results

    ln_ns.lcall = lcall
    ln_ns.json_dumps = staticmethod(lambda d: json.dumps(d))
    pkg.ln = ln_ns

    # utils: is_import_installed
    utils_mod = types.ModuleType("lionagi.utils")

    def is_import_installed(name: str) -> bool:
        try:
            __import__(name)
            return True
        except ImportError:
            return False

    utils_mod.is_import_installed = is_import_installed

    # protocols.graph.node: Node
    protocols_mod = types.ModuleType("lionagi.protocols")
    graph_mod = types.ModuleType("lionagi.protocols.graph")
    node_mod = types.ModuleType("lionagi.protocols.graph.node")

    class Node:
        def __init__(self, content, metadata):
            self.content = content
            self.metadata = metadata

        def __repr__(self):
            return f"Node(content={self.content!r}, metadata={self.metadata!r})"

    node_mod.Node = Node

    sys.modules["lionagi"] = pkg
    sys.modules["lionagi.utils"] = utils_mod
    sys.modules["lionagi.protocols"] = protocols_mod
    sys.modules["lionagi.protocols.graph"] = graph_mod
    sys.modules["lionagi.protocols.graph.node"] = node_mod
    yield


@pytest.fixture(scope="session")
def mod_paths():
    """Resolve module paths from env vars (UUT_CHUNK_MOD, UUT_API_MOD, UUT_SCHEMA_MOD)."""
    import os

    return {
        "chunk_mod": os.getenv("UUT_CHUNK_MOD", "lionhub.tools.chunking.chunk"),
        "api_mod": os.getenv("UUT_API_MOD", "lionhub.tools.chunking.process"),
        "schema_mod": os.getenv(
            "UUT_SCHEMA_MOD",
            "lionagi.libs.schema.load_pydantic_model_from_schema",
        ),
    }


# =============================================================================
# Shared Service Layer Fixtures (Phase 2 Consolidation)
# =============================================================================


@pytest.fixture
def openai_endpoint_config():
    """Standard OpenAI endpoint configuration for testing."""
    from lionagi.service.connections.endpoint_config import EndpointConfig

    return EndpointConfig(
        name="test_endpoint",
        provider="openai",
        endpoint="chat",
        base_url="https://api.openai.com/v1",
        endpoint_params=["chat", "completions"],
        openai_compatible=True,
        api_key="test-key",
    )


@pytest.fixture
def anthropic_endpoint_config():
    """Standard Anthropic endpoint configuration for testing."""
    from lionagi.service.connections.endpoint_config import EndpointConfig

    return EndpointConfig(
        name="anthropic_chat",
        provider="anthropic",
        endpoint="messages",
        base_url="https://api.anthropic.com/v1",
        endpoint_params=["messages"],
        openai_compatible=False,
        api_key="test-key",
    )


@pytest.fixture
def base_imodel():
    """Basic OpenAI iModel instance for testing."""
    from lionagi.service.imodel import iModel

    return iModel(provider="openai", model="gpt-4.1-mini", api_key="test-key")


@pytest.fixture
def anthropic_imodel():
    """Anthropic iModel instance for testing."""
    from lionagi.service.imodel import iModel

    return iModel(
        provider="anthropic",
        model="claude-3-5-sonnet-20241022",
        api_key="test-key",
    )


@pytest.fixture
def mock_sync_response():
    """Standard mock API response for testing (sync shape, for non-service tests)."""
    from unittest.mock import MagicMock

    response = MagicMock()
    response.json.return_value = {
        "choices": [{"message": {"content": "Test response", "role": "assistant"}}],
        "model": "gpt-4.1-mini",
        "usage": {
            "total_tokens": 50,
            "prompt_tokens": 20,
            "completion_tokens": 30,
        },
    }
    return response


@pytest.fixture
def mock_streaming_response():
    """Mock streaming response for testing streaming operations."""

    class MockStreamingResponse:
        def __init__(self):
            self.chunks = [
                {"choices": [{"delta": {"content": "Hello"}}]},
                {"choices": [{"delta": {"content": " world"}}]},
                {"choices": [{"delta": {}}]},  # End marker
            ]

        async def __aiter__(self):
            for chunk in self.chunks:
                yield chunk

    return MockStreamingResponse()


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


@pytest.fixture
def reject_next_cli_task(request):
    """Fail one task creation on the running loop and restore its previous task factory."""

    def install(error):
        loop = asyncio.get_running_loop()
        previous = loop.get_task_factory()
        rejected = []

        def reject(_loop, coro, **_kwargs):
            loop.set_task_factory(previous)
            rejected.append(coro)
            raise error

        def restore():
            if loop.get_task_factory() is reject:
                loop.set_task_factory(previous)

        loop.set_task_factory(reject)
        request.addfinalizer(restore)
        return rejected

    return install
