# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""The text ``json_dumps`` writes, byte for byte.

Python's own ``json`` writes it. The texts here were recorded from orjson 3.11.8, which wrote it before, so a hash of a
saved value and a message a model reads stay what they were.
"""

import collections
import dataclasses
import datetime as dt
import enum
import uuid

import orjson
import pytest

from lionagi.ln import json_dumpb, json_dumps, json_lines_iter, make_options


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


@dataclasses.dataclass
class Point:
    x: object = None
    _seen: int = 1
    y: object = 2


IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
WHEN = dt.datetime(2024, 3, 9, 7, 5, 1)
ID = uuid.UUID(int=0x1234)


# value, the options that are on, text
RECORDED = [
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
        "[0.1,100.0,1000000000000000.0,1e+16,1.5e+22,0.0001,0.00001,-0.000015,1e-6,2.5e-7,1e-9,1e-10,5e-324,-0.0]",
    ),
    ({"1e-07": "1e-07", "n": 1e-07}, (), '{"1e-07":"1e-07","n":1e-7}'),
    ({"s": '"1e-07', "n": 1e-07}, (), '{"s":"\\"1e-07","n":1e-7}'),
    (1e-9, (), "1e-9"),
    (-1.5e-5, (), "-0.000015"),
    ([float("nan"), float("inf"), float("-inf")], (), "[null,null,null]"),
    (
        [2**63, 2**64 - 1, -(2**63)],
        (),
        "[9223372036854775808,18446744073709551615,-9223372036854775808]",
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
        ("allow_non_str_keys",),
        '{"1":"a","null":"b","1.5":"c","1e-7":"d","2024-03-09T07:05:01":"f","00000000-0000-0000-0000-000000001234":"g","red":"h","7":"i"}',
    ),
    (
        {True: 1, False: 2, dt.date(2024, 3, 9): 3, dt.time(4, 5): 4},
        ("allow_non_str_keys",),
        '{"true":1,"false":2,"2024-03-09":3,"04:05:00":4}',
    ),
    ({10: 1, 9: 2, "a": 3}, ("allow_non_str_keys", "sort_keys"), '{"10":1,"9":2,"a":3}'),
    ({Word("k"): 1, Size.BIG: 2}, ("allow_non_str_keys",), '{"k":1,"big":2}'),
    ({Count(1): Count(2)}, ("allow_non_str_keys",), '{"1":2}'),
]


@pytest.mark.parametrize(("value", "options", "text"), RECORDED)
def test_the_text_is_what_orjson_wrote(value, options, text):
    assert json_dumps(value, **dict.fromkeys(options, True)) == text


@pytest.mark.parametrize(
    ("value", "message"),
    [
        (b"abc", "Type is not JSON serializable: bytes"),
        (object(), "Type is not JSON serializable: object"),
        (collections.namedtuple("Pair", "a b")(1, 2), "Type is not JSON serializable: Pair"),
        (2**64, "Integer exceeds 64-bit range"),
        (-(2**63) - 1, "Integer exceeds 64-bit range"),
        ({1: 2}, "Dict key must be str"),
        ({Word("k"): 1}, "Dict key must be str"),
        ({Size.BIG: 1}, "Dict key must be str"),
        (chr(0xD800), "str is not valid UTF-8: surrogates not allowed"),
        (dt.time(1, tzinfo=dt.UTC), "datetime.time must not have tzinfo set"),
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


def test_a_default_that_never_ends_is_refused():
    with pytest.raises(TypeError, match="default serializer exceeds recursion limit"):
        json_dumps(object(), default=lambda value: object())


def test_the_microseconds_of_a_time_keep_their_leading_zeros():
    """orjson 3.11.8 writes this time as ``08:56:43.19922``, which is another time."""
    value = dt.time(8, 56, 43, 19922)
    assert json_dumps(value) == '"08:56:43.019922"'
    assert dt.time.fromisoformat(json_dumps(value, as_loaded=True)) == value


def test_two_keys_with_one_text_are_written_once():
    assert json_dumps({1: "a", "1": "b"}, allow_non_str_keys=True) == '{"1":"b"}'


def test_a_key_that_is_not_finite_is_null():
    assert json_dumps({float("nan"): 1}, allow_non_str_keys=True) == '{"null":1}'


@pytest.mark.parametrize("wrap", [lambda value: [value], lambda value: {"a": value}])
def test_the_deepest_nesting_is_254(wrap):
    value = 1
    for _ in range(254):
        value = wrap(value)
    assert json_dumps(value, as_loaded=True) == value
    with pytest.raises(TypeError, match="Recursion limit reached"):
        json_dumps(wrap(value))


@pytest.fixture
def orjson_calls(monkeypatch):
    calls = []
    dumps = orjson.dumps

    def counted(*args, **kwargs):
        calls.append(args[0])
        return dumps(*args, **kwargs)

    monkeypatch.setattr(orjson, "dumps", counted)
    return calls


@pytest.mark.parametrize(("value", "options", "text"), RECORDED)
def test_orjson_does_not_write_what_json_can(value, options, text, orjson_calls):
    options = dict.fromkeys(options, True)
    assert json_dumpb(value, **options) == text.encode()
    assert json_dumpb(value, options=make_options(**options)) == text.encode()
    assert orjson_calls == []


def test_the_lines_of_an_iterable_are_written_without_orjson(orjson_calls):
    assert list(json_lines_iter([{"a": 1}, [ID]])) == [
        b'{"a":1}\n',
        b'["00000000-0000-0000-0000-000000001234"]\n',
    ]
    assert list(json_lines_iter([{"b": 1, "a": 2}], options=orjson.OPT_SORT_KEYS)) == [
        b'{"a":2,"b":1}\n'
    ]
    assert orjson_calls == []


def test_a_response_format_is_shown_without_orjson(orjson_calls):
    from lionagi.operations.schema.json_structure import JsonStructure

    text = JsonStructure._format_response_format({"when": WHEN, "n": [1, 2.5]})
    assert '{"when":"2024-03-09T07:05:01","n":[1,2.5]}' in text
    assert orjson_calls == []


@pytest.mark.parametrize(
    ("value", "options", "text"),
    [
        ({"raw": orjson.Fragment(b'{"a": 1}'), "b": 2}, 0, b'{"raw":{"a": 1},"b":2}'),
        (WHEN.replace(microsecond=5), orjson.OPT_OMIT_MICROSECONDS, b'"2024-03-09T07:05:01"'),
    ],
    ids=["a Fragment", "an option json_dumpb does not write"],
)
def test_orjson_writes_what_a_caller_names_it_for(value, options, text, orjson_calls):
    assert json_dumpb(value, options=options) == text
    assert len(orjson_calls) == 1
