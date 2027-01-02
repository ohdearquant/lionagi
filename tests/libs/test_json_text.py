# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""The text ``json_dumps`` writes."""

import collections
import dataclasses
import datetime as dt
import enum
import types
import uuid

import pytest

from lionagi.ln import json_dumps
from lionagi.protocols.generic.element import Element


class Color(enum.Enum):
    RED = "red"
    PAIR = (1, 2.5)


class Level(enum.IntEnum):
    HIGH = 7


class Size(enum.StrEnum):
    BIG = "big"


class Word(str):
    def __str__(self):
        return "another"


class Count(int):
    def __int__(self):
        return 9


class Ratio(float):
    def __repr__(self):
        return "another"


class Moment(dt.datetime):
    pass


Pair = collections.namedtuple("Pair", "a b")


@dataclasses.dataclass
class Point:
    x: object = None
    _seen: int = 1
    y: object = 2


IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
WHEN = dt.datetime(2024, 3, 9, 7, 5, 1)
ID = uuid.UUID(int=0x1234)


# value, the options that are on, text
WRITTEN = [
    (
        {"b": 1, "a": [1, 2.5, None, True, False], "c": {}},
        (),
        '{"b":1,"a":[1,2.5,null,true,false],"c":{}}',
    ),
    (
        {"b": 1, "a": [1, [], {}, {"x": 2}]},
        ("pretty",),
        '{\n  "b": 1,\n  "a": [\n    1,\n    [],\n    {},\n    {\n      "x": 2\n    }\n  ]\n}',
    ),
    ({"b": 1, "a": {"d": 2, "c": 3}}, ("sort_keys",), '{"a":{"c":3,"d":2},"b":1}'),
    ({"a": 1}, ("append_newline",), '{"a":1}\n'),
    ("caf\u00e9 \u6d77 \U0001f600 / \u2028 \x7f", (), '"caf\xe9 \u6d77 \U0001f600 / \u2028 \x7f"'),
    ('quote " and backslash \\\\', (), '"quote \\" and backslash \\\\\\\\"'),
    (
        "".join(map(chr, range(32))),
        (),
        '"\\u0000\\u0001\\u0002\\u0003\\u0004\\u0005\\u0006\\u0007\\b\\t\\n\\u000b\\f\\r\\u000e\\u000f\\u0010\\u0011\\u0012\\u0013\\u0014\\u0015\\u0016\\u0017\\u0018\\u0019\\u001a\\u001b\\u001c\\u001d\\u001e\\u001f"',
    ),
    (Word("word"), (), '"word"'),
    (Count(1), (), "1"),
    (
        [
            0.1,
            100.0,
            1e15,
            1e16,
            1.5e22,
            1e-4,
            1e-5,
            -1.5e-5,
            1e-6,
            2.5e-7,
            1e-9,
            1e-10,
            5e-324,
            -0.0,
        ],
        (),
        "[0.1,100.0,1000000000000000.0,1e+16,1.5e+22,0.0001,1e-05,-1.5e-05,1e-06,2.5e-07,1e-09,1e-10,5e-324,-0.0]",
    ),
    ([float("nan"), float("inf"), float("-inf")], (), "[null,null,null]"),
    (
        [2**64, -(2**63) - 1, 10**30],
        (),
        "[18446744073709551616,-9223372036854775809,1000000000000000000000000000000]",
    ),
    ([Pair(1, 2), types.MappingProxyType({"a": 1}), Ratio(0.5)], (), '[[1,2],{"a":1},0.5]'),
    (
        [Moment(2024, 3, 9), dt.time(1, tzinfo=dt.UTC)],
        (),
        '["2024-03-09T00:00:00","01:00:00+00:00"]',
    ),
    (
        [
            WHEN,
            WHEN.replace(microsecond=1200),
            WHEN.replace(tzinfo=dt.UTC),
            WHEN.replace(tzinfo=IST),
            WHEN.replace(year=33),
        ],
        (),
        '["2024-03-09T07:05:01","2024-03-09T07:05:01.001200","2024-03-09T07:05:01+00:00","2024-03-09T07:05:01+05:30","0033-03-09T07:05:01"]',
    ),
    (
        [WHEN, WHEN.replace(tzinfo=dt.UTC), WHEN.replace(tzinfo=IST)],
        ("naive_utc",),
        '["2024-03-09T07:05:01+00:00","2024-03-09T07:05:01+00:00","2024-03-09T07:05:01+05:30"]',
    ),
    (
        [WHEN, WHEN.replace(tzinfo=dt.UTC), WHEN.replace(tzinfo=IST)],
        ("utc_z",),
        '["2024-03-09T07:05:01","2024-03-09T07:05:01Z","2024-03-09T07:05:01+05:30"]',
    ),
    (
        [WHEN, WHEN.replace(tzinfo=dt.UTC)],
        ("naive_utc", "utc_z"),
        '["2024-03-09T07:05:01Z","2024-03-09T07:05:01Z"]',
    ),
    (
        [WHEN.date(), WHEN.time(), dt.time(1, 2, 3, 450000), ID],
        (),
        '["2024-03-09","07:05:01","01:02:03.450000","00000000-0000-0000-0000-000000001234"]',
    ),
    ([Color.RED, Color.PAIR, Level.HIGH], (), '["red",[1,2.5],7]'),
    ([Point(1.5), Point(Point(None))], (), '[{"x":1.5,"y":2},{"x":{"x":null,"y":2},"y":2}]'),
    (
        {
            1: "a",
            None: "b",
            1.5: "c",
            1e-07: "d",
            WHEN: "f",
            ID: "g",
            Color.RED: "h",
            Level.HIGH: "i",
        },
        (),
        '{"1":"a","null":"b","1.5":"c","1e-07":"d","2024-03-09T07:05:01":"f","00000000-0000-0000-0000-000000001234":"g","red":"h","7":"i"}',
    ),
    (
        {True: 1, False: 2, dt.date(2024, 3, 9): 3, dt.time(4, 5): 4},
        (),
        '{"true":1,"false":2,"2024-03-09":3,"04:05:00":4}',
    ),
    ({10: 1, 9: 2, "a": 3}, ("sort_keys",), '{"10":1,"9":2,"a":3}'),
    ({Word("k"): 1, Size.BIG: 2}, (), '{"k":1,"big":2}'),
    ({Count(1): Count(2), 2**64: 3}, (), '{"1":2,"18446744073709551616":3}'),
]


@pytest.mark.parametrize(("value", "options", "text"), WRITTEN)
def test_a_value_is_written_as(value, options, text):
    assert json_dumps(value, **dict.fromkeys(options, True)) == text


@pytest.mark.parametrize(
    ("value", "message"),
    [
        (b"abc", "Type is not JSON serializable: bytes"),
        (object(), "Type is not JSON serializable: object"),
        ({(1, 2): 3}, "Dict key has no JSON text: tuple"),
        (chr(0xD800), "str is not valid UTF-8: surrogates not allowed"),
    ],
)
def test_a_value_without_a_json_form_is_refused(value, message):
    with pytest.raises(TypeError) as refused:
        json_dumps(value)
    assert str(refused.value) == message


def test_what_default_raises_is_the_cause_of_the_refusal():
    def default(value):
        raise KeyError("no form")

    with pytest.raises(TypeError, match="Type is not JSON serializable: object") as refused:
        json_dumps([object()], default=default)
    assert isinstance(refused.value.__cause__, KeyError)


@pytest.mark.usefixtures("no_collection")
def test_a_default_that_never_ends_is_refused():
    with pytest.raises(TypeError, match="Recursion limit reached"):
        json_dumps(object(), default=lambda value: object())


def test_the_microseconds_of_a_time_keep_their_leading_zeros():
    value = dt.time(8, 56, 43, 19922)
    assert json_dumps(value) == '"08:56:43.019922"'
    assert dt.time.fromisoformat(json_dumps(value, as_loaded=True)) == value


def test_two_keys_with_one_text_are_written_once():
    assert json_dumps({1: "a", "1": "b"}) == '{"1":"b"}'


def test_a_key_that_is_not_finite_is_null():
    assert json_dumps({float("nan"): 1}) == '{"null":1}'


@pytest.mark.parametrize("wrap", [lambda value: [value], lambda value: {"a": value}])
@pytest.mark.usefixtures("no_collection")
def test_a_value_is_nested_as_deep_as_python_follows(wrap):
    value = 1
    for _ in range(300):
        value = wrap(value)
    assert json_dumps(value, as_loaded=True) == value
    for _ in range(10_000):
        value = wrap(value)
    with pytest.raises(TypeError, match="Recursion limit reached"):
        json_dumps(value)


def test_what_an_element_holds_is_saved_and_loaded():
    held = {1: 2**70, Size.BIG: Pair(1, {None: 1e-07})}
    saved = Element(metadata={"held": held}).to_json()
    assert Element.from_json(saved).metadata["held"] == {"1": 2**70, "big": [1, {"null": 1e-07}]}
