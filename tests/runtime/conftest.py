"""The runtime's tests run on each of its own stores. A warning fails the test, and the property tests search as
widely as the run asks."""

import gc
import sys
from pathlib import Path

import pytest
from hypothesis import settings

from tests.runtime import stores

_HERE = Path(__file__).resolve().parent

# The deep check, started by hand, names this profile. It drops the per-example deadline, which a loaded shared
# runner can miss. A run that names none keeps the profile the rest of the suite uses.
settings.register_profile("runtime-deep", max_examples=20_000, deadline=None, print_blob=True)


def pytest_collection_modifyitems(config, items):
    # A garbage collection during a runtime test may find what a test of another folder left open, and pytest
    # tells it to the runtime test. Only a run of the runtime's tests alone fails on it.
    shared = any(_HERE not in Path(item.path).resolve().parents for item in items)
    for item in items:
        if _HERE in Path(item.path).resolve().parents:
            item.add_marker(pytest.mark.filterwarnings("error"))
            if shared:
                item.add_marker(
                    pytest.mark.filterwarnings("default::pytest.PytestUnraisableExceptionWarning")
                )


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
