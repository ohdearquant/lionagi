# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Tests for copy and is_same_dtype of lionagi/ln/_utils.py."""

from typing import Annotated, Optional, Union

import pytest

from lionagi.ln import copy, is_same_dtype

# copy utility


def test_copy_deep_returns_independent_copy():
    original = {"x": [1, 2, 3]}
    clone = copy(original)
    clone["x"].append(99)
    assert original["x"] == [1, 2, 3]


def test_copy_shallow_shares_nested():
    original = {"x": [1, 2]}
    clone = copy(original, deep=False)
    clone["x"].append(99)
    assert original["x"][-1] == 99


def test_copy_num_returns_list():
    original = [1, 2]
    copies = copy(original, num=3)
    assert isinstance(copies, list)
    assert len(copies) == 3
    assert all(c == original for c in copies)
    assert all(c is not original for c in copies)


def test_copy_num_one_returns_single():
    original = {"a": 1}
    result = copy(original, num=1)
    assert isinstance(result, dict)
    assert result == original


def test_copy_rejects_non_positive_copy_count():
    with pytest.raises(ValueError):
        copy({"x": []}, num=0)

    with pytest.raises(ValueError):
        copy({"x": []}, num=-1)


# is_same_dtype — Mapping branch (lines 92-97)


def test_is_same_dtype_with_mapping_same_types():
    assert is_same_dtype({"a": 1, "b": 2, "c": 3}) is True


def test_is_same_dtype_with_mapping_mixed_types():
    assert is_same_dtype({"a": 1, "b": "two"}) is False


def test_is_same_dtype_with_mapping_explicit_dtype():
    assert is_same_dtype({"a": 1, "b": 2}, dtype=int) is True
    assert is_same_dtype({"a": 1, "b": "x"}, dtype=int) is False


def test_is_same_dtype_list_infers_dtype():
    assert is_same_dtype([1, 2, 3]) is True
    assert is_same_dtype([1, "two", 3]) is False
