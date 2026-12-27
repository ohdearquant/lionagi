"""What keeps the objects lionagi makes most often cheap to make.

No test here measures time. Each holds the reason a construction is fast: pydantic has no factory of a
private attribute to inspect, and no plain value is checked against a runtime protocol.
"""

import inspect
import threading
from uuid import UUID, uuid4

import pytest

from lionagi.ln._utils import quick_factory
from lionagi.protocols._concepts import Observable
from lionagi.protocols.generic import element
from lionagi.protocols.generic.element import ID, Element, _is_observable, validate_order
from lionagi.protocols.generic.flow import Flow
from lionagi.protocols.generic.pile import Pile
from lionagi.protocols.generic.progression import Progression
from lionagi.protocols.graph.graph import Graph
from lionagi.protocols.messages import Message
from lionagi.session.branch import Branch
from lionagi.session.exchange import Exchange
from lionagi.session.session import Session


class Duck:
    def __init__(self):
        self.id = uuid4()


class NamedText(str):
    id = "6f1c2e58-2f3c-4f0e-9a53-0d9c5b1f7a10"


class KeyedMapping(dict):
    id = "6f1c2e58-2f3c-4f0e-9a53-0d9c5b1f7a11"


class OwnUUID(UUID):
    pass


@pytest.mark.parametrize(
    "cls", [Progression, Pile, Flow, Graph, Message, Exchange, Branch, Session]
)
def test_no_private_attribute_has_a_factory_pydantic_must_inspect(cls):
    factories = {
        name: private.default_factory
        for name, private in cls.__private_attributes__.items()
        if private.default_factory is not None
    }
    assert [
        name for name, factory in factories.items() if "__signature__" not in vars(factory)
    ] == []


def test_a_quick_factory_calls_its_factory_each_time_and_takes_no_argument():
    made = []
    make = quick_factory(lambda: made.append(1) or len(made))
    assert (make(), make()) == (1, 2)
    assert not inspect.signature(make).parameters
    with pytest.raises(TypeError):
        make({})


@pytest.mark.parametrize(
    ("cls", "names"),
    [
        (Progression, ["_members"]),
        (Pile, ["_lock", "_async_lock"]),
        (Flow, ["_lock", "_progression_names"]),
        (Graph, ["_lock", "_predecessor_cache", "_successor_cache"]),
        (Message, ["_render_cache"]),
        (Exchange, ["_owner_index", "_in_flight", "_in_flight_lock"]),
        (Branch, ["_operations", "_signal_tasks", "_last_context_report", "_earlier", "_lent"]),
        (Branch, ["_turns", "_telling"]),
        (Session, ["_operations"]),
    ],
)
def test_no_two_instances_share_a_private_container_or_lock(cls, names):
    one, other = cls(), cls()
    for name in names:
        assert getattr(one, name) is not None
        assert getattr(one, name) is not getattr(other, name), name


@pytest.mark.parametrize(
    ("cls", "name"),
    [(Pile, "_lock"), (Flow, "_lock"), (Graph, "_lock"), (Exchange, "_in_flight_lock")],
)
def test_one_thread_may_take_the_lock_twice(cls, name):
    lock = getattr(cls(), name)
    with lock:
        assert lock.acquire(blocking=False)
        lock.release()


@pytest.mark.parametrize(
    "value",
    [
        Element(),
        Pile(),
        Progression(),
        Duck(),
        NamedText("a name"),
        KeyedMapping(a=1),
        OwnUUID(int=5),
        uuid4(),
        "text",
        [1],
        (1,),
        {1},
        {"id": 1},
        None,
        7,
        object(),
        Element,
    ],
    ids=lambda value: type(value).__name__,
)
def test_the_short_way_answers_as_the_protocol_does(value):
    assert _is_observable(value) is isinstance(value, Observable)


def test_an_order_of_plain_values_never_asks_the_protocol(monkeypatch):
    class Asked(type):
        def __instancecheck__(cls, value):
            raise AssertionError(f"asked about {type(value).__name__}")

    ids = [uuid4() for _ in range(3)]
    item = Element()
    monkeypatch.setattr(element, "Observable", Asked("Observable", (), {}))
    assert validate_order([ids[0], str(ids[1]), (ids[2], None), item]) == [*ids, item.id]
    assert validate_order({ids[0]: 1, ids[1]: 2}) == ids[:2]
    assert validate_order(ids[0]) == [ids[0]]
    assert validate_order(None) == []
    assert ID.get_id(item) == item.id
    assert ID.get_id(str(ids[0])) == ids[0]
    with pytest.raises(AssertionError, match="asked about Duck"):
        validate_order(Duck())


def test_a_mapping_that_has_an_id_is_one_item():
    keyed = KeyedMapping({str(uuid4()): 1})
    assert validate_order(keyed) == [UUID(keyed.id)]
    assert validate_order([keyed]) == [UUID(keyed.id)]


@pytest.mark.parametrize("value", [3, [3], object()], ids=["int", "list of int", "object"])
def test_a_value_that_names_no_item_is_still_refused(value):
    with pytest.raises(ValueError, match="Invalid item in order"):
        validate_order(value)
    with pytest.raises(ValueError, match="Cannot get ID from item"):
        ID.get_id(value)
