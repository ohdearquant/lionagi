"""The runtime's tests (lionagi ADR-0147 Amendment 1 A4). They run on each of the runtime's own
stores, and under the settings the runtime's suite has always kept: a warning fails the test, and
its property tests search as widely as the run asks."""

import gc
import sys
from pathlib import Path

import pytest
from hypothesis import settings

from tests.runtime import stores

_HERE = Path(__file__).resolve().parent

# What a garbage collection during a runtime test finalizes for another module in a shared run: an
# event loop, a socket or a SQLite connection left open there (`with sqlite3.connect(...)` commits
# and does not close, and from Python 3.13 an unclosed connection reports when it is collected), the
# transport asyncio puts round a socket, and a child process another module started with asyncio and
# left unclosed: its transport, its pipes' transports and the pipe files, opened from a descriptor
# number (any file another module opened by number reads the same and is ignored with them, as any
# socket or connection is). The runtime starts no child process, opens no socket and holds no
# descriptor number of its own (`test_leak_filters`), so such a leak is never the runtime's. pytest
# words each as `Exception ignored in:
# <object>`, and a filter's message cannot hold a colon, so `.` stands for it. Python 3.14 words
# them `Exception ignored while finalizing database connection <object>`, `... finalizing socket
# <object>`, `... finalizing file <object>` and `... while calling deallocator <function>`, so those
# wordings are listed too.
# Any other unraisable error stays an error, a file opened by its path among them. The runtime's own
# SQLite stores are closed when each test ends (`_close_stores`).
_DELETERS = (
    r"(BaseEventLoop|BaseSubprocessTransport|_SelectorTransport|_UnixReadPipeTransport"
    r"|_UnixWritePipeTransport)"
)
_LEAKED = (
    *(
        f"ignore:Exception ignored in. {obj}:pytest.PytestUnraisableExceptionWarning"
        for obj in (
            rf"<function {_DELETERS}\.__del__ ",
            r"<socket\.socket ",
            r"<sqlite3\.Connection ",
            r"<_io\.FileIO name=\d+ ",
        )
    ),
    "ignore:Exception ignored while finalizing database connection <sqlite3\\.Connection "
    ":pytest.PytestUnraisableExceptionWarning",
    r"ignore:Exception ignored while finalizing socket <socket\.socket "
    ":pytest.PytestUnraisableExceptionWarning",
    rf"ignore:Exception ignored while calling deallocator <function {_DELETERS}\.__del__ "
    ":pytest.PytestUnraisableExceptionWarning",
    r"ignore:Exception ignored while finalizing file <_io\.FileIO name=\d+ "
    ":pytest.PytestUnraisableExceptionWarning",
)

# The runtime's own job names `runtime-ci` with `--hypothesis-profile`, and the hand-run deep check
# names `runtime-deep`; both drop the per-example deadline, which a loaded shared runner can miss.
# A run that names neither keeps the profile the rest of the suite uses.
settings.register_profile("runtime-ci", max_examples=1_000, deadline=None, print_blob=True)
settings.register_profile("runtime-deep", max_examples=20_000, deadline=None, print_blob=True)


def pytest_collection_modifyitems(config, items):
    # Beside the rest of the suite, a garbage collection during a runtime test can finalize an event
    # loop, a socket, a connection or a child process another module leaked, and the warning lands on
    # that test. In such a run the runtime's tests ignore those and nothing else (`_LEAKED`); run
    # alone, as the runtime's own job runs them, they stay errors.
    shared = any(_HERE not in Path(item.path).resolve().parents for item in items)
    for item in items:
        if _HERE in Path(item.path).resolve().parents:
            item.add_marker(pytest.mark.filterwarnings("error"))
            if shared:
                item.add_marker(pytest.mark.filterwarnings(*_LEAKED))


@pytest.fixture(autouse=True)
def _default_recursion_limit():
    """Some tests nest a value or a program too deeply for the interpreter's default limit. Another test in
    the same process may have loaded a module that raises it for good, as jedi does, which IPython loads."""
    was = sys.getrecursionlimit()
    sys.setrecursionlimit(1000)
    yield
    sys.setrecursionlimit(was)


@pytest.fixture(autouse=True)
def _close_stores():
    """Close each SQLite store the test made through `stores.store()` once the test ends, so no
    connection is left for a later garbage collection to report on another test."""
    yield
    stores.close_all()


@pytest.fixture
def store():
    """A fresh store, of the kind `stores.STORE_KIND` names, for a test that builds an `Actor`."""
    return stores.store()


@pytest.fixture(params=("memory", "sqlite"))
def each_store(request, monkeypatch):
    """The test once on each of the runtime's stores (lionagi ADR-0147 D2): in memory and in SQLite.
    A module of the runtime's tests takes it for every test with `pytestmark`."""
    monkeypatch.setattr(stores, "STORE_KIND", request.param)
    return request.param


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
