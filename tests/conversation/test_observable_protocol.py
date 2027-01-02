# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""What is an item, and its id.

Anything with an `id` is an `Observable`, whatever it inherits. That is the design: an item was once asked to
inherit the class, and what users had written was no item any more.
"""

from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from lionagi import Operation
from lionagi.conversation.element import ID, Element, Observable, validate_order

ONE = UUID("550e8400-e29b-41d4-a716-446655440000")


@pytest.mark.parametrize(
    "item",
    [
        Element(id=ONE),
        Operation(id=ONE, operation="chat"),
        SimpleNamespace(id=ONE),
        SimpleNamespace(id=str(ONE)),
    ],
    ids=["element", "operation", "other", "text"],
)
def test_an_item_is_what_has_an_id(item):
    assert isinstance(item, Observable)
    assert ID.get_id(item) == ONE
    assert validate_order(item) == validate_order([item]) == [ONE]
    assert ID.is_id(item)


@pytest.mark.parametrize("given", [ONE, str(ONE)])
def test_an_id_is_read_as_it_is_or_from_its_text(given):
    assert ID.get_id(given) == ONE
    assert ID.is_id(given) and not isinstance(given, Observable)


@pytest.mark.parametrize("wrong", ["no id", 5, None, SimpleNamespace(name="x")], ids=str)
def test_what_has_no_id_is_refused(wrong):
    assert not isinstance(wrong, Observable) and not ID.is_id(wrong)
    with pytest.raises(ValueError):
        ID.get_id(wrong)


def test_an_order_is_flat_and_keeps_its_places():
    one, two, three, four = Element(), SimpleNamespace(id=uuid4()), uuid4(), uuid4()
    order = [one, (two, [three, None]), str(four), {one.id}]
    assert validate_order(order) == [one.id, two.id, three, four, one.id]
    assert validate_order({three: 1, four: 2}) == [three, four]
    assert validate_order(None) == validate_order([]) == []
    with pytest.raises(ValueError, match="Invalid item in order"):
        validate_order([one, 5])
