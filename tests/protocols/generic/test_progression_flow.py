"""Progression behavior tests: move, swap, sub, reversed and indexing."""

import pytest

from lionagi._errors import ItemExistsError, ItemNotFoundError
from lionagi.protocols.generic.element import Element
from lionagi.protocols.generic.progression import Progression


@pytest.fixture()
def four_elem_prog():
    elems = [Element() for _ in range(4)]
    p = Progression(order=[e.id for e in elems])
    return p, elems


class TestProgressionMove:
    def test_move_to_later_position(self, four_elem_prog):
        p, elems = four_elem_prog
        first_id = p[0]
        p.move(0, 2)
        assert first_id in list(p.order)
        assert len(p) == 4

    def test_move_to_earlier_position(self, four_elem_prog):
        p, elems = four_elem_prog
        last_id = p[3]
        p.move(3, 0)
        assert list(p.order)[0] == last_id

    def test_move_preserves_length(self, four_elem_prog):
        p, elems = four_elem_prog
        p.move(0, 3)
        assert len(p) == 4

    def test_move_negative_from_index(self, four_elem_prog):
        p, elems = four_elem_prog
        last_id = p[-1]
        p.move(-1, 0)
        assert list(p.order)[0] == last_id

    def test_move_middle_element(self, four_elem_prog):
        p, elems = four_elem_prog
        mid_id = p[1]
        p.move(1, 3)
        assert mid_id in list(p.order)
        assert len(p) == 4


class TestProgressionSwap:
    def test_swap_adjacent(self, four_elem_prog):
        p, elems = four_elem_prog
        id0, id1 = p[0], p[1]
        p.swap(0, 1)
        assert p[0] == id1 and p[1] == id0

    def test_swap_first_and_last(self, four_elem_prog):
        p, elems = four_elem_prog
        id_first, id_last = p[0], p[3]
        p.swap(0, 3)
        assert p[0] == id_last and p[3] == id_first

    def test_swap_same_index_noop(self, four_elem_prog):
        p, elems = four_elem_prog
        original = list(p.order)
        p.swap(2, 2)
        assert list(p.order) == original

    def test_swap_negative_indices(self, four_elem_prog):
        p, elems = four_elem_prog
        id_last, id_penultimate = p[-1], p[-2]
        p.swap(-1, -2)
        assert p[-1] == id_penultimate and p[-2] == id_last

    def test_swap_preserves_length(self, four_elem_prog):
        p, elems = four_elem_prog
        p.swap(0, 2)
        assert len(p) == 4


class TestProgressionSub:
    def test_sub_removes_shared_ids(self, four_elem_prog):
        p, elems = four_elem_prog
        result = p - [elems[0].id, elems[1].id]
        result_ids = list(result.order)
        assert elems[0].id not in result_ids
        assert elems[1].id not in result_ids
        assert elems[2].id in result_ids
        assert elems[3].id in result_ids

    def test_sub_returns_new_progression(self, four_elem_prog):
        p, elems = four_elem_prog
        result = p - [elems[0].id]
        assert isinstance(result, Progression)
        assert len(p) == 4
        assert len(result) == 3

    def test_sub_single_element(self, four_elem_prog):
        p, elems = four_elem_prog
        result = p - elems[2]
        result_ids = list(result.order)
        assert elems[2].id not in result_ids
        assert len(result) == 3

    def test_sub_all_elements(self, four_elem_prog):
        p, elems = four_elem_prog
        all_ids = [e.id for e in elems]
        result = p - all_ids
        assert len(result) == 0


class TestProgressionReversed:
    def test_reversed_returns_progression(self, four_elem_prog):
        p, elems = four_elem_prog
        assert isinstance(reversed(p), Progression)

    def test_reversed_correct_order(self, four_elem_prog):
        p, elems = four_elem_prog
        original = list(p.order)
        assert list(reversed(p).order) == original[::-1]

    def test_reversed_does_not_mutate_original(self, four_elem_prog):
        p, elems = four_elem_prog
        original = list(p.order)
        _ = reversed(p)
        assert list(p.order) == original

    def test_last_id_via_reversed(self, four_elem_prog):
        p, elems = four_elem_prog
        rev = reversed(p)
        assert list(rev.order)[0] == elems[3].id


class TestProgressionNegativeIndex:
    def test_neg1_is_last(self, four_elem_prog):
        p, elems = four_elem_prog
        assert p[-1] == elems[3].id

    def test_neg2_is_second_to_last(self, four_elem_prog):
        p, elems = four_elem_prog
        assert p[-2] == elems[2].id

    def test_neg_len_is_first(self, four_elem_prog):
        p, elems = four_elem_prog
        assert p[-4] == elems[0].id

    def test_out_of_range_raises(self, four_elem_prog):
        p, elems = four_elem_prog
        with pytest.raises(ItemNotFoundError):
            _ = p[-10]


class TestProgressionValidateIndex:
    def test_negative_converted_to_positive(self):
        elems = [Element() for _ in range(3)]
        p = Progression(order=[e.id for e in elems])
        assert p._validate_index(-1) == 2

    def test_empty_progression_raises(self):
        p = Progression()
        with pytest.raises(ItemNotFoundError):
            p._validate_index(0)

    def test_out_of_range_raises(self):
        elems = [Element() for _ in range(2)]
        p = Progression(order=[e.id for e in elems])
        with pytest.raises(ItemNotFoundError):
            p._validate_index(5)

    def test_allow_end_permits_len(self):
        elems = [Element() for _ in range(3)]
        p = Progression(order=[e.id for e in elems])
        assert p._validate_index(3, allow_end=True) == 3
