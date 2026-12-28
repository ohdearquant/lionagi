# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""What ``json_loads`` reads, what it refuses, and where it says the refused part is."""

from __future__ import annotations

import json
import math

import pytest

from lionagi import ln
from lionagi.ln import _json_load


def test_json_decode_error_is_the_standard_class():
    assert ln.JSONDecodeError is json.JSONDecodeError


@pytest.mark.parametrize("input_type", (str, bytes, bytearray))
def test_json_loads_accepts_native_utf8_inputs(input_type):
    text = '{"text":"café","zero":0,"flag":false,"items":[null,"海"]}'
    data = text if input_type is str else input_type(text.encode("utf-8"))

    result = ln.json_loads(data)
    assert result == {
        "text": "café",
        "zero": 0,
        "flag": False,
        "items": [None, "海"],
    }
    assert result["flag"] is False
    assert type(result["zero"]) is int
    assert result["items"][0] is None


@pytest.mark.parametrize(
    "data",
    ("NaN", "Infinity", "-Infinity", "[NaN]", "1e999", '{"x": }', "```json\n{}\n```"),
)
def test_json_loads_refuses_non_json_and_non_finite_input(data):
    with pytest.raises(ln.JSONDecodeError):
        ln.json_loads(data)


@pytest.mark.parametrize("encoding", ("utf-16", "utf-32", "invalid-utf8"))
def test_json_loads_refuses_non_utf8_bytes(encoding):
    data = b'"\xff"' if encoding == "invalid-utf8" else '{"x":1}'.encode(encoding)

    with pytest.raises(ln.JSONDecodeError):
        ln.json_loads(data)


@pytest.mark.parametrize(
    ("data", "pos", "lineno", "colno"),
    (
        ('{"x": }', 6, 1, 7),
        ('\n{"é": }', 7, 2, 7),
        (b'{"x":]', 5, 1, 6),
    ),
)
def test_json_loads_reports_the_position_of_a_syntax_error(data, pos, lineno, colno):
    with pytest.raises(ln.JSONDecodeError) as refused:
        ln.json_loads(data)

    error = refused.value
    assert (error.pos, error.lineno, error.colno) == (pos, lineno, colno)
    assert error.doc == (data if isinstance(data, str) else data.decode())


@pytest.mark.parametrize(
    ("data", "number"),
    (
        ("18446744073709551615", 18446744073709551615),
        ("18446744073709551616", 1.8446744073709552e19),
        ("-9223372036854775808", -9223372036854775808),
        ("-9223372036854775809", -9.223372036854776e18),
        ("0.1", 0.1),
        ("-0.0", -0.0),
        ("123456789012345678901234567890", 1.2345678901234568e29),
        ("999999999999999999", 999999999999999999),
        ("-999999999999999999", -999999999999999999),
        ("9223372036854775807", 9223372036854775807),
        ("1e99", 1e99),
        ("-1.5E+99", -1.5e99),
        ("123456789012345678e99", 1.2345678901234568e116),
        ("1e308", 1e308),
        ("1.7976931348623157e308", 1.7976931348623157e308),
        ("1e-400", 0.0),
    ),
)
def test_json_loads_reads_an_integer_past_64_bits_as_a_float(data, number):
    read = ln.json_loads(data)

    assert type(read) is type(number)
    assert read == number
    assert math.copysign(1.0, read) == math.copysign(1.0, number)


class _RecordingDecoder:
    def __init__(self, decoder, name, used):
        self._decoder = decoder
        self._name = name
        self._used = used

    def decode(self, text):
        self._used.append(self._name)
        return self._decoder.decode(text)


@pytest.mark.parametrize(
    ("data", "checked"),
    (
        (json.dumps({"a": 1, "b": list(range(100)), "s": "hello"}), False),
        ("[999999999999999999, -1.5e99, 0.5, 1e-99]", False),
        ("[1000000000000000000]", True),
        ("[1e100]", True),
        ("[1E-100]", True),
        ('["1234567890123456789"]', True),
    ),
    ids=("short-numbers", "edge-short", "19-digits", "3-digit-exponent", "negative", "in-a-string"),
)
def test_numbers_are_converted_in_python_only_where_one_could_leave_the_contract(
    monkeypatch, data, checked
):
    used = []
    for name in ("_PLAIN_DECODER", "_CHECKED_DECODER"):
        decoder = _RecordingDecoder(getattr(_json_load, name), name, used)
        monkeypatch.setattr(_json_load, name, decoder)

    assert ln.json_loads(data) == json.loads(data)
    assert used == ["_CHECKED_DECODER" if checked else "_PLAIN_DECODER"]


class _ShrinksWhenDecoded(bytearray):
    def decode(self, *args, **kwargs):
        text = super().decode(*args, **kwargs)
        self[:] = b"[1]"
        return text


def test_a_bytearray_is_checked_and_decoded_from_one_copy():
    with pytest.raises(ln.JSONDecodeError):
        ln.json_loads(_ShrinksWhenDecoded(b"[1e999]"))


def test_json_loads_argument_is_positional_only():
    with pytest.raises(TypeError):
        ln.json_loads(data="{}")


def test_json_loads_refuses_a_memoryview():
    with pytest.raises(TypeError, match="str, bytes or bytearray, not memoryview"):
        ln.json_loads(memoryview(b"{}"))


def test_json_loads_keeps_the_last_of_duplicate_keys():
    data = '{"a": 1, "b": 2, "a": 3}'

    assert ln.json_loads(data) == {"a": 3, "b": 2}


@pytest.mark.parametrize(
    ("data", "pos"),
    (
        ("NaN", 0),
        ('{"NaN": NaN}', 8),
        ('["Infinity", -Infinity]', 13),
        ('{"x": [1, 11e999]}', 10),
        ("1" * 400, 0),
    ),
)
def test_json_loads_reports_where_a_refused_number_is(data, pos):
    with pytest.raises(ln.JSONDecodeError) as refused:
        ln.json_loads(data)

    assert type(refused.value) is ln.JSONDecodeError
    assert refused.value.pos == pos


@pytest.mark.parametrize(
    "data",
    ('"\\ud800"', '["ok", "\\udc00x"]', '{"\\ud83d": 1}', '"\ud800"'),
    ids=("high-alone", "low-alone", "in-a-key", "raw-in-str"),
)
def test_json_loads_refuses_an_unpaired_surrogate(data):
    with pytest.raises(ln.JSONDecodeError):
        ln.json_loads(data)


def test_json_loads_keeps_a_surrogate_pair():
    assert ln.json_loads('"\\ud83d\\ude00"') == "\U0001f600"


_BOUND = _json_load._MAX_DEPTH


def _nested(depth: int, shape: str = "array") -> str:
    if shape == "array":
        return "[" * depth + "]" * depth
    return '{"a": ' * depth + "1" + "}" * depth


def _depth_of(value) -> int:
    # Walked in a loop: comparing two values this deep would itself recurse.
    depth = 0
    while isinstance(value, list | dict):
        depth += 1
        if not value:
            break
        value = value[0] if isinstance(value, list) else value["a"]
    return depth


def test_the_nesting_bound_is_the_loaders_own():
    assert _BOUND == 512


@pytest.mark.parametrize("shape", ("array", "object"))
def test_json_loads_takes_a_document_nested_to_the_bound(shape):
    assert _depth_of(ln.json_loads(_nested(_BOUND, shape))) == _BOUND


@pytest.mark.parametrize("shape", ("array", "object"))
def test_json_loads_refuses_one_level_past_the_bound_where_it_opens(shape):
    doc = _nested(_BOUND + 1, shape)
    with pytest.raises(ln.JSONDecodeError, match="recursion depth") as refused:
        ln.json_loads(doc)
    opener = "[" if shape == "array" else "{"
    assert doc[refused.value.pos] == opener
    assert doc[: refused.value.pos].count(opener) == _BOUND


def test_json_loads_refuses_a_document_nested_too_deep_as_a_decode_error():
    with pytest.raises(ln.JSONDecodeError, match="recursion depth"):
        ln.json_loads("[" * 100_000 + "]" * 100_000)


@pytest.mark.parametrize(
    "inner",
    ('"' + "[{" * _BOUND + '"', '"\\"' + "[" * _BOUND + '"', '"\\\\"'),
    ids=("brackets", "after-an-escaped-quote", "escaped-backslash"),
)
def test_brackets_inside_a_string_do_not_count(inner):
    doc = "[" * _BOUND + inner + "]" * _BOUND
    assert _depth_of(ln.json_loads(doc)) == _BOUND


def test_a_string_that_ends_in_an_escaped_backslash_closes_before_the_brackets_after_it():
    doc = '["\\\\", ' + _nested(_BOUND) + "]"
    with pytest.raises(ln.JSONDecodeError, match="recursion depth"):
        ln.json_loads(doc)


def test_the_fuzzy_parsers_apply_the_same_bound():
    assert _depth_of(ln.fuzzy_json(_nested(_BOUND))) == _BOUND
    assert _depth_of(ln.extract_json(_nested(_BOUND))) == _BOUND
    assert _depth_of(ln.extract_json("```json\n" + _nested(_BOUND) + "\n```")) == _BOUND
    deep = _nested(_BOUND + 1)
    with pytest.raises(ValueError, match="Invalid JSON string"):
        ln.fuzzy_json(deep)
    assert ln.extract_json(deep) == []
    assert ln.extract_json("```json\n" + deep + "\n```") == []


def test_json_loads_refuses_a_utf8_byte_order_mark():
    with pytest.raises(ln.JSONDecodeError):
        ln.json_loads(b"\xef\xbb\xbf{}")


def test_json_loads_refuses_a_str_that_starts_with_a_byte_order_mark():
    with pytest.raises(ln.JSONDecodeError, match="BOM") as refused:
        ln.json_loads("\ufeff{}")
    assert refused.value.pos == 0


@pytest.mark.parametrize("token", ("NaN", "Infinity", "-Infinity", "1e999"))
def test_the_fuzzy_parsers_refuse_non_finite_numbers(token):
    with pytest.raises(ValueError, match="Invalid JSON string"):
        ln.fuzzy_json('{"a": ' + token + "}")
    assert ln.extract_json('{"a": ' + token + "}") == []
    assert ln.extract_json('```json\n{"a": ' + token + "}\n```") == []
