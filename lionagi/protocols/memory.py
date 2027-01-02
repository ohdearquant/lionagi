# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""What a program remembers beside the messages: an item, a query, the methods of a store, and a store that
keeps its items in a dict (ADR-0092)."""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from .generic.element import ID, Element

__all__ = (
    "MemoryItem",
    "MemoryQuery",
    "MemoryStore",
    "InMemoryStore",
)


class MemoryItem(Element):
    """A single stored memory record."""

    content: Any = None
    tags: list[str] = Field(default_factory=list)
    # `metadata` (inherited from Element) carries provenance: branch_id, source, etc.


class MemoryQuery(BaseModel):
    """What to search for. How it is matched, and in which order, each store says for itself."""

    model_config = ConfigDict(extra="forbid")

    text: str | None = None
    tags: list[str] | None = None
    filters: dict[str, Any] | None = None
    limit: int = Field(default=20, ge=0)


@runtime_checkable
class MemoryStore(Protocol):
    """Structural contract every memory backend (default or pluggable) satisfies."""

    async def store(self, item: MemoryItem) -> UUID: ...

    async def retrieve(self, item_id: UUID) -> MemoryItem | None: ...

    async def search(self, query: MemoryQuery) -> list[MemoryItem]: ...


class InMemoryStore:
    """Default MemoryStore: its items in a dict by id, in the order they came, with substring/tag search."""

    def __init__(self) -> None:
        self._items: dict[UUID, MemoryItem] = {}

    async def store(self, item: MemoryItem) -> UUID:
        if not isinstance(item, MemoryItem):
            raise TypeError(f"a memory store holds MemoryItems, not {type(item).__name__}")
        self._items[item.id] = item
        return item.id

    async def retrieve(self, item_id: UUID) -> MemoryItem | None:
        try:
            return self._items.get(ID.get_id(item_id))
        except ValueError:
            return None

    async def search(self, query: MemoryQuery) -> list[MemoryItem]:
        results = list(self._items.values())

        if query.text:
            needle = query.text.lower()
            results = [r for r in results if needle in str(r.content).lower()]

        if query.tags:
            wanted = set(query.tags)
            results = [r for r in results if wanted & set(r.tags)]

        if query.filters:
            results = [
                r for r in results if all(r.metadata.get(k) == v for k, v in query.filters.items())
            ]

        return results[: query.limit]
