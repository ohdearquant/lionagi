"""The stores a runtime test runs on (lionagi ADR-0147 D2): `store()` makes a fresh one of the kind
`STORE_KIND` names, in memory or in SQLite. conftest's `each_store` sets the kind per test, and
closes at the end of each test every SQLite store `store()` made for it (`close_all()`)."""

from lionagi.runtime import InMemoryRunStore, RunStore, SqliteStore

__all__ = ("STORE_KIND", "close_all", "store")

STORE_KIND = "memory"

# The SQLite stores `store()` made that the test has not closed yet. A connection left open until a
# garbage collection closes it is reported, from Python 3.13 on, as an unraisable warning on
# whichever test is running then, and the runtime's tests fail on warnings.
_OPEN: list[SqliteStore] = []


def store() -> RunStore:
    """A fresh store of the kind `STORE_KIND` names; the SQLite one holds its database in memory."""
    if STORE_KIND == "sqlite":
        made = SqliteStore(":memory:")
        _OPEN.append(made)
        return made
    return InMemoryRunStore()


def close_all() -> None:
    """Disconnect every SQLite store `store()` made since the last call."""
    while _OPEN:
        _OPEN.pop().disconnect()
