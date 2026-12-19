"""The stores a runtime test runs on (lionagi ADR-0147 D2): `store()` makes a fresh one of the kind
`STORE_KIND` names, in memory or in SQLite. conftest's `each_store` sets the kind per test."""

from lionagi.runtime import MemoryStore, RunStore, SqliteStore

__all__ = ("STORE_KIND", "store")

STORE_KIND = "memory"


def store() -> RunStore:
    """A fresh store of the kind `STORE_KIND` names; the SQLite one holds its database in memory."""
    if STORE_KIND == "sqlite":
        return SqliteStore(":memory:")
    return MemoryStore()
