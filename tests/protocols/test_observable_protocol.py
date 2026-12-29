# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Guards for the Observable contract: an object conforms by exposing an ``id``.

Observable is a runtime-checkable protocol -- an object conforms by exposing an
``id``, whether or not it inherits anything. These tests are the regression
guard for that behavior: a 2026-07 change briefly made admission nominal
(isinstance required inheritance), and this suite fails under that nominal
variant. Structural admission is the intended design, not a defect -- do not
"fix" these tests toward inheritance-only admission.

What reads an item by its id is ``ID.get_id``, and an order of items is read by
``validate_order``; the admission tests go through them.
"""

from uuid import uuid4

import pytest

from lionagi.operations.node import Operation
from lionagi.protocols._concepts import Observable
from lionagi.protocols.generic.element import ID, Element, validate_order
from lionagi.protocols.generic.log import Log


class _Duck:
    """A duck-typed item: exposes a UUID ``id`` without inheriting anything."""

    def __init__(self):
        self.id = uuid4()


class TestObservableIsStructural:
    """isinstance(obj, Observable) is true for any object exposing an ``id``."""

    def test_element_is_observable(self):
        element = Element()
        assert isinstance(element, Observable)
        assert element.id is not None

    def test_operation_is_observable(self):
        assert isinstance(Operation(operation="chat"), Observable)

    def test_log_is_observable(self):
        assert isinstance(Log(content={"message": "test"}), Observable)

    def test_element_does_not_inherit_observable(self):
        """Conformance is by capability: Element satisfies the protocol without
        inheriting it (a runtime-checkable Protocol cannot be a pydantic base)."""
        assert Observable not in Element.__mro__
        assert isinstance(Element(), Observable)

    def test_duck_typed_object_with_id_is_observable(self):
        """Exposing ``id`` is sufficient -- inheritance is not required.

        This is the regression guard: under nominal-only admission this assertion
        is False.
        """
        assert isinstance(_Duck(), Observable)

    def test_object_without_id_is_not_observable(self):
        class NoId:
            pass

        assert not isinstance(NoId(), Observable)


class TestAdmissionByIdIsStructural:
    """An item is read by its id whether or not it inherits anything."""

    def test_an_element_is_read_by_its_id(self):
        item = Element()
        assert ID.get_id(item) == item.id
        assert validate_order([item]) == [item.id]

    def test_duck_typed_item_with_uuid_id_is_read_by_its_id(self):
        """A class exposing a UUID ``id`` without inheriting is a first-class
        item: its id is read alone and in an order."""
        duck = _Duck()
        assert ID.get_id(duck) == duck.id
        assert validate_order([duck]) == [duck.id]
        assert validate_order(duck) == [duck.id]

    def test_item_without_id_is_rejected(self):
        class Plain:
            pass

        with pytest.raises(ValueError, match="Cannot get ID from item"):
            ID.get_id(Plain())
        with pytest.raises(ValueError, match="Invalid item in order"):
            validate_order([Plain()])


class TestPublicContractMatchesEnforcement:
    """The public Observable export is the exact contract admission enforces.

    ``isinstance`` against the protocol and reading an item by its id give the
    same answer for an object that only exposes an ``id``.
    """

    def test_public_symbol_is_the_admission_contract(self):
        from lionagi.protocols._concepts import Observable as PublicObservable

        duck = _Duck()
        try:
            ID.get_id(duck)
            admitted = True
        except (ValueError, TypeError):
            admitted = False

        assert isinstance(duck, PublicObservable) == admitted
        assert admitted is True

    def test_public_symbol_identity(self):
        from lionagi.protocols._concepts import Observable as PublicObservable

        assert PublicObservable is Observable
