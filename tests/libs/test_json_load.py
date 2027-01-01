# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""What ``json_loads`` reads, what it refuses, and where it says the refused part is."""

import json

import pytest

from lionagi import ln
from lionagi.libs.schema.minimal_yaml import minimal_yaml
from lionagi.ln import _json_load
from lionagi.protocols.generic.element import Element

BOUND = 512


def _nested(depth, opener="[", inner=""):
    closer = {"[": "]", '{"a":': "}"}[opener]
    return opener * depth + (inner or "1") + closer * depth


def _depth_of(value):
    # Walked in a loop: comparing two values this deep would itself recurse.
    depth = 0
    while isinstance(value, list | dict):
        depth += 1
        [value] = value if isinstance(value, list) else value.values()
    return depth


@pytest.mark.parametrize("given", [str, str.encode, lambda text: bytearray(text.encode())])
@pytest.mark.parametrize(
    ("text", "value"),
    [
        ('{"text":"café","flag":false,"items":[null,"海"]}', "{'text': 'café', 'flag': False, 'items': [None, '海']}"),
        ('{"a": 1, "b": 2, "a": 3}', "{'a': 3, 'b': 2}"),
        (r'"\ud83d\ude00"', "'\U0001f600'"),
        ("0", "0"),
        ("-0.0", "-0.0"),
        ("999999999999999999", "999999999999999999"),
        ("9223372036854775807", "9223372036854775807"),
        # past 64 bits an integer is read as a float
        ("18446744073709551615", "18446744073709551615"),
        ("18446744073709551616", "1.8446744073709552e+19"),
        ("-9223372036854775808", "-9223372036854775808"),
        ("-9223372036854775809", "-9.223372036854776e+18"),
        ("123456789012345678901234567890", "1.2345678901234568e+29"),
        ("123456789012345678e99", "1.2345678901234568e+116"),
        ("-1.5E+99", "-1.5e+99"),
        ("1.7976931348623157e308", "1.7976931348623157e+308"),
        ("1e-400", "0.0"),
    ],
)  # fmt: skip
def test_it_is_read_as(given, text, value):
    assert repr(ln.json_loads(given(text))) == value


@pytest.mark.parametrize(
    ("data", "pos", "match"),
    [
        ('{"x": }', 6, "line 1 column 7"),
        ('\n{"é": }', 7, "line 2 column 7"),
        (b'{"x":]', 5, "line 1 column 6"),
        ("```json\n{}\n```", 0, "Expecting value"),
        ("NaN", 0, "NaN is not valid JSON"),
        ("Infinity", 0, "Infinity is not valid JSON"),
        ('{"NaN": NaN}', 8, "NaN is not valid JSON"),
        (r'["\"NaN", NaN]', 10, "NaN is not valid JSON"),
        ('["Infinity", -Infinity]', 13, "-Infinity is not valid JSON"),
        ('{"x": [1, 11e999]}', 10, "infinity when parsed as double"),
        ("1" * 400, 0, "infinity when parsed as double"),
        ('{"x":1}'.encode("utf-16"), 0, "not valid UTF-8"),
        ('{"x":1}'.encode("utf-32"), 0, "not valid UTF-8"),
        (b'"\xc3\xa9\xff"', 2, "not valid UTF-8"),
        ('"\ud800"', 1, "not valid UTF-8"),
        (r'"\ud800"', 1, "unpaired surrogate"),
        (r'["ok", "\udc00x"]', 8, "unpaired surrogate"),
        (r'{"\ud83d": 1}', 2, "unpaired surrogate"),
        (b"\xef\xbb\xbf{}", 0, "BOM"),
        ("\ufeff{}", 0, "BOM"),
        (_nested(BOUND + 1), BOUND, "recursion depth"),
        (_nested(BOUND + 1, '{"a":'), BOUND * 5, "recursion depth"),
        (_nested(100_000), BOUND, "recursion depth"),
        # the escaped backslash ends its string, so the brackets after it count
        ('["\\\\",' + _nested(BOUND) + "]", 6 + BOUND - 1, "recursion depth"),
    ],
    ids=[
        "no value",
        "no value on line 2",
        "a wrong bracket",
        "a code fence",
        "NaN",
        "Infinity",
        "NaN beside its name",
        "NaN after a quote",
        "-Infinity",
        "a float too large",
        "an integer too large",
        "UTF-16",
        "UTF-32",
        "a byte that is not UTF-8",
        "a lone surrogate",
        "an escaped surrogate",
        "a low surrogate",
        "a surrogate in a key",
        "a BOM in bytes",
        "a BOM in text",
        "lists too deep",
        "objects too deep",
        "lists far too deep",
        "too deep after a backslash",
    ],
)
def test_it_is_refused_where_it_goes_wrong(data, pos, match):
    with pytest.raises(json.JSONDecodeError, match=match) as refused:
        ln.json_loads(data)
    assert refused.value.pos == pos
    assert refused.value.doc == (data if isinstance(data, str) else data.decode(errors="replace"))


@pytest.mark.parametrize(
    ("inner", "opener"),
    [
        ("", "["),
        ("", '{"a":'),
        ('"' + "[{" * BOUND + '"', "["),
        ('"\\"' + "[" * BOUND + '"', "["),
        ('"\\\\"', "["),
    ],
    ids=["lists", "objects", "brackets", "after a quote", "a backslash"],
)
def test_it_may_be_nested_to_the_bound_and_brackets_in_a_string_do_not_count(inner, opener):
    assert _json_load._MAX_DEPTH == BOUND
    assert _depth_of(ln.json_loads(_nested(BOUND, opener, inner))) == BOUND


def test_it_takes_text_by_position_only_and_no_memoryview():
    with pytest.raises(TypeError, match="positional-only"):
        ln.json_loads(data="{}")
    with pytest.raises(TypeError, match="str, bytes or bytearray, not memoryview"):
        ln.json_loads(memoryview(b"{}"))
    assert ln.JSONDecodeError is json.JSONDecodeError


@pytest.mark.parametrize(
    ("data", "decoder"),
    [
        ('{"a": 1, "s": "hello"}', "_PLAIN_DECODER"),
        ("[999999999999999999, -1.5e99, 0.5, 1e-99]", "_PLAIN_DECODER"),
        ("[1000000000000000000]", "_CHECKED_DECODER"),
        ("[1e100]", "_CHECKED_DECODER"),
        ("[1E-100]", "_CHECKED_DECODER"),
        ('["1234567890123456789"]', "_CHECKED_DECODER"),
    ],
)
def test_each_number_is_looked_at_only_where_one_could_be_too_large(monkeypatch, data, decoder):
    other = ({"_PLAIN_DECODER", "_CHECKED_DECODER"} - {decoder}).pop()
    monkeypatch.setattr(_json_load, other, None)
    assert ln.json_loads(data) == json.loads(data)


def test_a_bytearray_is_checked_and_decoded_from_one_copy():
    class ShrinksWhenDecoded(bytearray):
        def decode(self, *args, **kwargs):
            text = super().decode(*args, **kwargs)
            self[:] = b"[1]"
            return text

    with pytest.raises(ln.JSONDecodeError):
        ln.json_loads(ShrinksWhenDecoded(b"[1e999]"))


# what reads JSON through it


@pytest.mark.parametrize(
    "value", ["NaN", "Infinity", "-Infinity", "1e999", _nested(BOUND)], ids=range(5)
)
def test_its_readers_refuse_the_same(value):
    data = '{"a": ' + value + "}"
    with pytest.raises(ValueError, match="Invalid JSON string"):
        ln.fuzzy_json(data)
    assert ln.extract_json(data) == ln.extract_json(f"```json\n{data}\n```") == []
    with pytest.raises(json.JSONDecodeError):
        Element.from_json('{"metadata":' + data + "}")
    with pytest.raises(json.JSONDecodeError):
        minimal_yaml(data)


@pytest.mark.parametrize("fence", ["{}", "```json\n{}\n```"])
def test_the_fuzzy_readers_read_to_the_same_bound(fence):
    data = _nested(BOUND)
    assert _depth_of(ln.fuzzy_json(data)) == BOUND
    assert _depth_of(ln.extract_json(fence.replace("{}", data))) == BOUND
