# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""A memory store: what each one does, lionagi's or another, and how the one of lionagi searches.

Another store may find things in its own way and later than they were stored, so only storing and reading are asked
of both.
"""

from uuid import uuid4

import pytest
from pydantic import ValidationError

from lionagi.protocols.generic.element import Element
from lionagi.protocols.memory import InMemoryStore, MemoryItem, MemoryQuery, MemoryStore


class Another:
    """A store that shares nothing with lionagi's."""

    def __init__(self):
        self.held = {}

    async def store(self, item):
        self.held[item.id] = item
        return item.id

    async def retrieve(self, item_id):
        return self.held.get(item_id)

    async def search(self, query):
        return [*self.held.values()][: query.limit]


@pytest.mark.parametrize("kind", [InMemoryStore, Another])
async def test_what_is_stored_is_read_back(kind):
    store = kind()
    assert isinstance(store, MemoryStore)
    item = MemoryItem(content={"k": "v"}, tags=["a"])
    assert await store.store(item) == item.id
    read = await store.retrieve(item.id)
    assert (read.id, read.content, read.tags) == (item.id, {"k": "v"}, ["a"])
    assert await store.retrieve(uuid4()) is None


async def test_the_store_of_lionagi_holds_items_alone_and_reads_an_id_in_any_form():
    store, item = InMemoryStore(), MemoryItem(content="x")
    with pytest.raises(TypeError, match="holds MemoryItems, not Element"):
        await store.store(Element())
    await store.store(item)
    for given in (item.id, str(item.id), item):
        assert await store.retrieve(given) is item
    assert await store.retrieve("no id") is None


@pytest.mark.parametrize(
    ("query", "found"),
    [
        ({}, "fox turtle number"),
        ({"limit": 2}, "fox turtle"),
        ({"text": "QUICK"}, "fox"),
        ({"text": "7"}, "number"),
        ({"text": "bird"}, ""),
        ({"tags": ["wild", "other"]}, "fox turtle"),
        ({"filters": {"from": "a"}}, "fox number"),
        ({"filters": {"from": "a", "n": 1}}, "number"),
        ({"text": "the", "tags": ["slow"], "filters": {"from": "b"}}, "turtle"),
        ({"text": "the", "tags": ["slow"], "filters": {"from": "a"}}, ""),
    ],
)
async def test_it_searches_by_text_tags_and_metadata(query, found):
    store = InMemoryStore()
    items = {
        "fox": MemoryItem(content="The quick fox", tags=["wild"], metadata={"from": "a"}),
        "turtle": MemoryItem(content="the turtle", tags=["wild", "slow"], metadata={"from": "b"}),
        "number": MemoryItem(content={"n": 7}, metadata={"from": "a", "n": 1}),
    }
    for item in items.values():
        await store.store(item)
    assert await store.search(MemoryQuery(**query)) == [items[name] for name in found.split()]


async def test_a_search_gives_twenty_unless_it_is_told_another_number():
    store = InMemoryStore()
    for n in range(21):
        await store.store(MemoryItem(content=n))
    assert len(await store.search(MemoryQuery())) == 20


@pytest.mark.parametrize("wrong", [{"tag": ["a"]}, {"limit": -1}])
def test_a_query_that_says_something_wrong_is_an_error(wrong):
    with pytest.raises(ValidationError, match=next(iter(wrong))):
        MemoryQuery(**wrong)
