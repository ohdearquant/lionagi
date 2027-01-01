"""The form `Reason`."""

from decimal import Decimal

import pytest

from lionagi.operations.fields import Reason


def test_each_field_may_be_left_out():
    assert Reason().model_dump() == {"title": None, "content": None, "confidence_score": None}
    given = {"title": "why", "content": "because", "confidence_score": 0.85}
    assert Reason(**given).model_dump() == given


@pytest.mark.parametrize(
    "said, score",
    [
        (0.12345, 0.123),
        (0.9999, 1.0),
        (1, 1.0),
        (0, 0.0),
        (True, 1.0),
        ("just 0.8", 0.8),
        (".5", 0.5),
        ("information: 75%", 0.75),
        ("3/4", 0.75),
        ("+4/5", 0.8),
        ("4.5/5", 0.9),
        ("0.5/10", 0.05),
        ("5e-1%", 0.005),
        ({"value": 0.8}, 0.8),
        (Decimal("0.5"), 0.5),
        ("5e-1", 0.5),
        ("0.9, or 0.2", 0.9),
        (None, None),
        (-0.5, -1),
        (1.5, -1),
        ("-0.5", -1),
        ("8 of 10", -1),
        ("1/0", -1),
        ("high", -1),
        ("NaN", -1),
        ("nan, 0.5", -1),
        ("-inf or 0.5", -1),
        ("4/5j", -1),
        (float("nan"), -1),
        ("1+2j", -1),
        ("1+2j, 0.5", -1),
        ("0.5j", -1),
        ("0.8-adjusted", 0.8),
        ("1" * 200_000 + " j", -1),
        (1 + 2j, -1),
        ({}, -1),
        ([0.5], -1),
    ],
)
def test_the_confidence_of_a_reason_is_a_number_from_0_to_1_or_minus_1(said, score):
    assert Reason(confidence_score=said).confidence_score == score
