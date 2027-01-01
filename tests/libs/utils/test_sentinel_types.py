# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""`Undefined` and `Unset`: one object each, falsy, and told apart from every other empty value."""

import copy
import pickle
from typing import get_args

import pytest

from lionagi.ln.types import (
    MaybeSentinel,
    MaybeUndefined,
    MaybeUnset,
    Undefined,
    UndefinedType,
    Unset,
    UnsetType,
    is_sentinel,
    not_sentinel,
)


@pytest.mark.parametrize(
    ("one", "kind", "name"), [(Undefined, UndefinedType, "Undefined"), (Unset, UnsetType, "Unset")]
)
def test_each_is_one_object_that_says_its_name(one, kind, name):
    assert kind() is one
    assert copy.copy(one) is copy.deepcopy([one])[0] is pickle.loads(pickle.dumps(one)) is one
    assert repr(one) == str(one) == name and not one
    assert is_sentinel(one) is True and not_sentinel(one) is False


@pytest.mark.parametrize("value", [None, 0, False, "", [], {}, "value", UnsetType], ids=repr)
def test_another_value_is_none_of_them(value):
    assert is_sentinel(value) is False and not_sentinel(value) is True


def test_the_types_of_what_may_be_one():
    assert Undefined is not Unset and Undefined != Unset
    assert get_args(MaybeUndefined[int]) == (int, UndefinedType)
    assert get_args(MaybeUnset[int]) == (int, UnsetType)
    assert get_args(MaybeSentinel[int]) == (int, UndefinedType, UnsetType)
