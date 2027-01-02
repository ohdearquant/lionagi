"""The suite's own homes, hooks and fixtures."""

# Above every other import: `lionagi._paths` reads LIONAGI_HOME when it is imported (docs/internals/ci.md).
import atexit
import os
import shutil
import sys
import tempfile

if "lionagi._paths" in sys.modules:
    raise RuntimeError(
        "lionagi was imported before tests/conftest.py could give it a home of the suite's own"
    )

_HOMES = os.path.realpath(tempfile.mkdtemp(prefix="lionagi-tests-"))
atexit.register(shutil.rmtree, _HOMES, ignore_errors=True)
for _name in ("HOME", "LIONAGI_HOME", "CODEX_HOME"):
    os.environ[_name] = os.path.join(_HOMES, _name.lower())
    os.mkdir(os.environ[_name])

import gc  # noqa: E402
import json  # noqa: E402

import pytest  # noqa: E402
from hypothesis import HealthCheck  # noqa: E402
from hypothesis import settings as hypothesis_settings  # noqa: E402

from lionagi.config import settings  # noqa: E402
from lionagi.plugins import PluginRegistry  # noqa: E402
from scripts.quarantine import apply_quarantine_markers, load_manifest  # noqa: E402

pytest_plugins = ["lionagi.testing.pytest_plugin"]

# A key in a developer's own dotenv file is no key of the suite's.
settings._dotenv_files = ()

# Under coverage, or on a shared runner, an example takes longer than the 200 ms it is given.
hypothesis_settings.register_profile(
    "ci", deadline=None, suppress_health_check=[HealthCheck.too_slow]
)
if os.environ.get("CI") or "coverage" in sys.modules or sys.gettrace() is not None:
    hypothesis_settings.load_profile("ci")

_QUARANTINE = load_manifest()


def pytest_collection_modifyitems(items):
    """Marks the tests that tests/quarantine.txt names."""
    apply_quarantine_markers(items, _QUARANTINE, pytest.mark.flaky_quarantine)


_RSS_LOG_DIR = os.environ.get("PYTEST_RSS_LOG")
if _RSS_LOG_DIR:
    import resource

    # ru_maxrss is in bytes on macOS and kilobytes on Linux.
    _RSS_DIV = 1024 if sys.platform == "darwin" else 1
    os.makedirs(_RSS_LOG_DIR, exist_ok=True)

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_protocol(item):
        """Writes down the peak memory before and after a test, for scripts/rss_report.py."""
        worker = os.environ.get("PYTEST_XDIST_WORKER", "main")
        log_path = os.path.join(_RSS_LOG_DIR, f"rss-{worker}.jsonl")

        def record(**sample):
            with open(log_path, "a") as log:
                log.write(json.dumps({"worker": worker, "test": item.nodeid, **sample}) + "\n")

        # Written before the test runs, so a worker that is killed still names the test it was in.
        before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        record(phase="start", peak_kb=before // _RSS_DIV)
        yield
        after = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        record(phase="end", peak_kb=after // _RSS_DIV, delta_kb=(after - before) // _RSS_DIV)


@pytest.fixture
def releases_pass(monkeypatch):
    """Every release of a command-line agent passes its check, and the check is not made."""

    async def once(program, depends, check, *, wait):
        return float("inf"), None

    monkeypatch.setattr("lionagi.backends._kept.once", once)


@pytest.fixture
def no_collection():
    """For a test that takes the interpreter to its recursion limit on purpose. A garbage collection
    that happened to run there would run some other object's finalizer with no stack left, and the
    RecursionError it raises, unraisable, would fail the test by chance. Collection comes back as it
    was, whether the test passed or failed."""
    was = gc.isenabled()
    gc.disable()
    yield
    if was:
        gc.enable()


@pytest.fixture
def plugin_home(monkeypatch, tmp_path):
    """An empty home that is the working directory too, so that only a test's own plugins are found."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LIONAGI_HOME", str(tmp_path / ".lionagi"))
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.fixture
def write_plugin(plugin_home):
    """Writes `~/.lionagi/plugins/<dir_name>/` with its plugin.toml and its files, and returns the directory."""

    def _write(dir_name, manifest_toml, files=None):
        bundle = plugin_home / ".lionagi" / "plugins" / dir_name
        for rel, content in {"plugin.toml": manifest_toml, **(files or {})}.items():
            (bundle / rel).parent.mkdir(parents=True, exist_ok=True)
            (bundle / rel).write_text(content)
        return bundle

    return _write


@pytest.fixture(autouse=True)
def _reset_plugin_registry():
    """The registry keeps what it found for the life of the process, and tests change the home it looks in."""
    PluginRegistry.reset()
    yield
    PluginRegistry.reset()
