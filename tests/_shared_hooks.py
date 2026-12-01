# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Session-wide pytest hooks shared by the core, hub and Studio test roots."""

import inspect
import json
import os
import sys

import pytest

from scripts.quarantine import apply_quarantine_markers, load_manifest

_QUARANTINE = load_manifest()


def pytest_collection_modifyitems(items):
    """Apply quarantine markers from the checked-in exact-nodeid manifest."""
    apply_quarantine_markers(items, _QUARANTINE, pytest.mark.flaky_quarantine)


def pytest_pycollect_makeitem(collector, name, obj):
    """Mark every coroutine test not written for anyio as an asyncio test.

    pytest-asyncio runs in strict mode (see pyproject.toml), so it only takes
    tests that carry its marker, and anyio's plugin keeps the ones marked
    ``anyio`` or taking ``anyio_backend`` as an argument. This marks the rest
    before the test item is built, the same way anyio's plugin attaches its
    fixture, so that no coroutine test is left without a runner. A test that
    reaches ``anyio_backend`` only through another fixture is not seen here and
    is marked asyncio; mark such a test ``anyio``.
    """
    if not collector.istestfunction(obj, name):
        return
    func = obj.hypothesis.inner_test if hasattr(obj, "hypothesis") else obj
    if not inspect.iscoroutinefunction(func):
        return
    own_marks = {mark.name for mark in getattr(obj, "pytestmark", ())}
    if own_marks & {"anyio", "asyncio"}:
        return
    if collector.get_closest_marker("anyio") or collector.get_closest_marker("asyncio"):
        return
    if "anyio_backend" in inspect.signature(func).parameters:
        return
    pytest.mark.asyncio(obj)


_RSS_LOG_DIR = os.environ.get("PYTEST_RSS_LOG")
if _RSS_LOG_DIR:
    import resource

    # ru_maxrss is in bytes on macOS and kilobytes on Linux.
    _RSS_DIV = 1024 if sys.platform == "darwin" else 1
    os.makedirs(_RSS_LOG_DIR, exist_ok=True)

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_protocol(item):
        worker = os.environ.get("PYTEST_XDIST_WORKER", "main")
        log_path = os.path.join(_RSS_LOG_DIR, f"rss-{worker}.jsonl")

        def record(**sample):
            with open(log_path, "a") as log:
                log.write(json.dumps({"worker": worker, "test": item.nodeid, **sample}) + "\n")

        # Write before yielding so a killed worker still identifies the interrupted test.
        before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        record(phase="start", peak_kb=before // _RSS_DIV)
        yield
        after = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        record(phase="end", peak_kb=after // _RSS_DIV, delta_kb=(after - before) // _RSS_DIV)


def pytest_addoption(parser):
    parser.addoption(
        "--skip-missing-deps",
        action="store_true",
        default=False,
        help="Skip (instead of fail) tests that error solely due to a missing optional dependency.",
    )


_MISSING_DEP_HINTS = ("not installed", "is required for", "no module named")

# Optional packages whose absence should be skipped (not failed) under --skip-missing-deps.
# Bounds the captured-output scan so an unrelated assertion can't be silently masked.
_OPTIONAL_DEPS = (
    "pandas",
    "fastmcp",
    "ollama",
    "xmltodict",
    "matplotlib",
)


def _missing_optional_dep(exc):
    """Return the dep message if exc (or its cause chain) names a missing OPTIONAL extra, else None.

    Gated on _OPTIONAL_DEPS: a missing required/internal import (e.g. a typo or a
    broken core dependency like orjson) is NOT a missing-optional-dep and must still
    fail loudly rather than be silently skipped.
    """
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        low = str(exc).lower()
        is_missing = isinstance(exc, ModuleNotFoundError) or any(
            h in low for h in _MISSING_DEP_HINTS
        )
        if is_missing and any(d in low for d in _OPTIONAL_DEPS):
            return str(exc)
        exc = exc.__cause__ or exc.__context__
    return None


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()
    if not item.config.getoption("--skip-missing-deps", default=False):
        return
    if not report.failed:
        return
    reason = _missing_optional_dep(call.excinfo.value) if call.excinfo is not None else None
    if reason is None:
        # Some paths swallow the ImportError and only log it (e.g. DataLogger.dump),
        # so the failure surfaces as a plain assertion. Scan captured output, but only
        # treat it as a missing-dep skip when a known optional extra is named alongside.
        captured = "\n".join(content for _, content in report.sections).lower()
        if any(h in captured for h in _MISSING_DEP_HINTS) and any(
            d in captured for d in _OPTIONAL_DEPS
        ):
            reason = "missing optional dependency (captured in test output)"
    if reason:
        report.outcome = "skipped"
        report.longrepr = (
            str(item.fspath),
            (item.location[1] or 0) + 1,
            f"Skipped: missing optional dependency ({reason})",
        )
