# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""What ``json_dumps`` makes of a value that JSON has no form for. ``test_json_text.py`` has the forms it has."""

import datetime as dt
import enum
from decimal import Decimal
from pathlib import Path

import pytest

from lionagi.ln import get_json_default, json_dumpb, json_dumps


class Color(enum.Enum):
    RED = 1


class Shown:
    """An object that JSON has no form for."""

    def __init__(self, text=""):
        self.text = text

    def __repr__(self):
        return f"Shown({self.text})"


def _with(**methods):
    """An object with these methods: each gives what is named, or raises it."""

    def method(gives):
        def call(self):
            if isinstance(gives, Exception):
                raise gives
            return gives

        return call

    return type("Owner", (Shown,), {name: method(gives) for name, gives in methods.items()})()


@pytest.mark.parametrize(
    ("value", "options", "text"),
    [
        (Path("/tmp/a.txt"), {}, '"/tmp/a.txt"'),
        (Decimal("12.50"), {}, '"12.50"'),
        (Decimal("12.50"), {"decimal_as_float": True}, "12.5"),
        ({"in": [Path("a"), {"b": {7}}]}, {}, '{"in":["a",{"b":[7]}]}'),
        (set(), {}, "[]"),
        ({3, "b", 1, "a"}, {"deterministic_sets": True}, '[1,3,"a","b"]'),
        (frozenset({3, 1, 2}), {"deterministic_sets": True}, "[1,2,3]"),
        ([Color.RED], {}, "[1]"),
        ([Color.RED], {"enum_as_name": True}, '["RED"]'),
        (
            {Color.RED: Color.RED},
            {"enum_as_name": True, "allow_non_str_keys": True},
            '{"RED":"RED"}',
        ),
        (dt.datetime(2024, 1, 2, 3), {"passthrough_datetime": True}, '"2024-01-02T03:00:00"'),
        (_with(model_dump={"a": 1}), {}, '{"a":1}'),
        (_with(dict={"a": 1}), {}, '{"a":1}'),
        (_with(to_dict={"a": 1}, dict={"b": 1}), {}, '{"a":1}'),
        (_with(model_dump=RuntimeError(), dict={"b": 1}), {}, '{"b":1}'),
        (ValueError("wrong"), {"safe_fallback": True}, '{"type":"ValueError","message":"wrong"}'),
        (Shown("two  spaces"), {"safe_fallback": True}, '"Shown(two  spaces)"'),
        (
            Shown("x" * 20),
            {"safe_fallback": True, "fallback_clip": 10},
            '"Shown(xxxx...(+17 chars)"',
        ),
    ],
)
def test_it_is_written_as(value, options, text):
    assert json_dumps(value, **options) == text
    assert json_dumpb(value, **options) == json_dumps(value, decode=False, **options)


@pytest.mark.parametrize("value", [Shown(), _with(model_dump=RuntimeError(), dict=RuntimeError())])
def test_without_a_form_it_is_refused_unless_a_fallback_is_asked_for(value):
    with pytest.raises(TypeError, match="not JSON serializable"):
        json_dumps(value)
    assert json_dumps(value, safe_fallback=True) == '"Shown()"'


def test_a_default_of_the_callers_own_is_asked():
    assert json_dumps([Shown("a")], default=lambda value: {"own": value.text}) == '[{"own":"a"}]'


def test_a_type_may_be_added_to_the_default_or_replace_it():
    added = {"order": [Shown], "additional": {Shown: lambda value: value.text}}
    default = get_json_default(**added)
    assert (default(Shown("a")), default(Path("b"))) == ("a", "b")

    default = get_json_default(**added, extend_default=False)
    assert default(Shown("a")) == "a"
    with pytest.raises(TypeError, match="not JSON serializable"):
        default(Path("b"))


def test_bytes_cannot_be_read_back_in_the_same_call():
    with pytest.raises(ValueError, match="requires decode=True"):
        json_dumps({}, decode=False, as_loaded=True)
