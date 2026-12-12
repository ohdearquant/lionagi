# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""A keyset cursor decodes only what encode_cursor wrote for the same list and
filters; anything else is the route's validation error, never a server error."""

from __future__ import annotations

import base64

import pytest

from lionagi._errors import ValidationError
from lionhub.serve.daemon.services._keyset_cursor import decode_cursor, encode_cursor

FILTERS = ["skill", None, "active"]


def _raw(payload: str) -> str:
    return base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=")


def _decode(cursor: str) -> tuple[float, str]:
    return decode_cursor(cursor, anchor="created_at", filters=FILTERS, what="run")


def test_a_cursor_reads_back_the_position_it_was_written_with():
    cursor = encode_cursor(
        anchor="created_at", position=1765400000.25, row_id="run-1", filters=FILTERS
    )
    assert _decode(cursor) == (1765400000.25, "run-1")


def test_an_integer_position_reads_as_a_float():
    cursor = encode_cursor(anchor="created_at", position=12, row_id="run-1", filters=FILTERS)
    position, _ = _decode(cursor)
    assert position == 12.0
    assert isinstance(position, float)


def test_the_hand_written_payload_shape_is_the_written_one():
    """The control for the refusals below: their payload, with a real position,
    is accepted."""
    payload = '{"created_at":12.5,"filters":["skill",null,"active"],"id":"run-1","v":1}'
    assert _decode(_raw(payload)) == (12.5, "run-1")


@pytest.mark.parametrize(
    "position",
    ["1" + "0" * 400, "1e999", "-1e999", "NaN", "Infinity", "-Infinity", "true", '"12"', "null"],
    ids=[
        "integer-past-float-range",
        "overflowing-float",
        "overflowing-negative-float",
        "nan",
        "infinity",
        "negative-infinity",
        "boolean",
        "string",
        "null",
    ],
)
def test_a_position_that_is_not_a_finite_number_is_refused(position):
    payload = f'{{"created_at":{position},"filters":["skill",null,"active"],"id":"run-1","v":1}}'
    with pytest.raises(ValidationError, match="Invalid run cursor"):
        _decode(_raw(payload))


@pytest.mark.parametrize(
    "cursor",
    [
        "%%%not-base64",
        _raw("not json"),
        _raw("[]"),
        _raw("1"),
        _raw("null"),
        _raw('{"created_at":12.5,"filters":["skill",null,"active"],"id":"run-1","v":2}'),
        _raw('{"created_at":12.5,"filters":["other",null,"active"],"id":"run-1","v":1}'),
        _raw('{"started_at":12.5,"filters":["skill",null,"active"],"id":"run-1","v":1}'),
        _raw('{"created_at":12.5,"filters":["skill",null,"active"],"id":"","v":1}'),
        _raw('{"created_at":12.5,"filters":["skill",null,"active"],"id":7,"v":1}'),
    ],
    ids=[
        "not-base64",
        "not-json",
        "array",
        "number",
        "null",
        "other-version",
        "other-filters",
        "other-anchor",
        "empty-id",
        "numeric-id",
    ],
)
def test_a_payload_that_is_not_this_lists_cursor_is_refused(cursor):
    with pytest.raises(ValidationError, match="Invalid run cursor"):
        _decode(cursor)
