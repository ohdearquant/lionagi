# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""The TOML that is written is what `tomllib` reads back."""

import re
import tomllib
from datetime import date, datetime, time

import pytest

from lionagi.plugins._toml import toml_text

WHOLE = {
    "text": 'a \\ b "c" \n\t \x7f \x01 caf\u00e9 \u6f22',
    "a key.with [signs]": True,
    "": 0.5,
    "whole": [2**63 - 1, -(2**63), 1e300],
    "when": [datetime(2026, 1, 2, 3, 4, 5), date(2026, 1, 2), time(3, 4)],
    "mixed": [1, {"in a": {"list": []}}, [[]]],
    "rows": [{"x": 1, "deep": {"y": [{"z": 2}]}}, {}],
    "table": {"b.c": {"enabled": False}, "empty": {}},
    "after a table": "at the top",
}


@pytest.mark.parametrize("document", [WHOLE, {}])
def test_a_document_reads_back_as_it_was(document):
    assert tomllib.loads(toml_text(document)) == document


@pytest.mark.parametrize(
    ("document", "told"),
    [
        ({"a": [1, None]}, "a: TOML has no form for NoneType"),
        ({"a": {"b": b"x"}}, "a.b: TOML has no form for bytes"),
        ({"a": [2**63]}, "a: 9223372036854775808 is beyond the 64 bits"),
        ({"a": -(2**63) - 1}, "is beyond the 64 bits"),
        ({"a": {1: "x"}}, "a: the key 1 is not text"),
        ({"a": [0, {1: "x"}]}, "a: the key 1 is not text"),
        ({1: "x"}, "the file: the key 1 is not text"),
    ],
)
def test_what_toml_cannot_say_is_refused_by_its_key(document, told):
    with pytest.raises(ValueError, match=re.escape(told)):
        toml_text(document)
