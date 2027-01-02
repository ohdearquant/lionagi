# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""The forms a model fills in, and a list of them."""

import pytest

from lionagi.operations import fields
from lionagi.operations._forms import _listed
from lionagi.operations.fields import (
    ActionRequestModel,
    ActionResponseModel,
    Reason,
)


@pytest.mark.parametrize(
    ("form", "one", "other"),
    [
        (
            ActionRequestModel,
            {"function": "f", "arguments": {"n": 1}},
            {"function": "f", "arguments": {"n": 2}},
        ),
        (
            ActionResponseModel,
            {"function": "f", "output": {"n": 1}},
            {"function": "f", "output": {"n": 2}},
        ),
        (Reason, {"title": "same"}, {"title": "different"}),
    ],
)
def test_a_list_of_the_forms_keeps_the_first_of_those_that_are_equal(form, one, other):
    first, same, distinct = form(**one), form(**one), form(**other)
    listed = _listed([first, same, distinct])
    assert listed == [first, distinct]
    assert listed[0] is first


def test_what_the_module_offers():
    assert {*fields.__all__} == {
        "ActionRequestModel",
        "ActionResponseModel",
        "Reason",
    }
