"""The YAML a model reads."""

import enum
import itertools
import json
import random
import re
from datetime import datetime
from decimal import Decimal
from uuid import UUID

import pytest
import yaml

from lionagi.libs.schema.minimal_yaml import minimal_yaml


def test_a_text_is_read_as_json():
    data = {"person": {"name": "John", "contacts": ["email", 1]}}
    written = "person:\n  name: John\n  contacts:\n  - email\n  - 1\n"
    assert minimal_yaml(json.dumps(data)) == minimal_yaml(data) == written


@pytest.mark.parametrize(
    ("value", "kept"),
    [
        ({"a": 1, "b": None, "c": "", "d": " \n", "e": [], "f": {}, "g": (), "h": set()}, {"a": 1}),
        ({"a": 0, "b": False, "c": 0.0}, {"a": 0, "b": False, "c": 0.0}),
        (["a", "", None, [[], [None]], ["b"]], ["a", ["b"]]),
        ({"a": {"b": {"c": None}, "d": [{}]}, "e": ((), (1, None))}, {"e": [[1]]}),
        ({"a": {(None,), (1, None)}}, {"a": {(1,)}}),
        ({"a": None}, {}),
        ([None], []),
    ],
)
def test_what_is_empty_is_left_out_at_every_depth(value, kept):
    assert minimal_yaml(value) == minimal_yaml(kept, drop_empties=False)


def test_what_is_empty_is_written_when_asked():
    written = minimal_yaml({"a": None, "b": "", "c": [], "d": {}}, drop_empties=False)
    assert written == "a: null\nb: ''\nc: []\nd: {}\n"


@pytest.mark.parametrize(
    "text",
    [
        "def f():\n\treturn 1\n",
        "space before a break  \nnext line\n",
        "a trailing space inside \nlast",
        "caf\u00e9\tna\u00efve\nnext\n",
        "max \U0010ffff\tcode point\nnext\n",
    ],
    ids=[
        "tab",
        "space-before-break",
        "inner-trailing-space",
        "non-ascii-tab",
        "max-code-point",
    ],
)
def test_multiline_whitespace_keeps_block_scalar(text):
    result = minimal_yaml({"text": text})

    assert result.startswith("text: |")
    for line in text.split("\n"):
        if line:
            assert "  " + line in result
    assert yaml.safe_load(result) == {"text": text}


@pytest.mark.parametrize(
    "text",
    [
        "ends with a space\nlast ",
        "ends with a tab\nlast\t",
        "space then breaks \n\n",
        "wide\nspace\u3000",
    ],
    ids=["space", "tab", "space-then-breaks", "ideographic-space"],
)
def test_multiline_text_ending_in_whitespace_stays_quoted(text):
    # Callers strip the rendered document, which would cut the whitespace off a block.
    result = minimal_yaml({"text": text}).strip()

    assert result.startswith('text: "')
    assert yaml.safe_load(result) == {"text": text}


@pytest.mark.parametrize(
    "text",
    [
        "red \x1b[31mtext\nnext\n",
        "a\rb: injected\nc\n",
        "Windows line\r\nendings\r\n",
        "bom \ufeff\tinside\nnext\n",
        "next line\x85here\nend\n",
        "a\x9fb\nc\n",
    ],
    ids=["escape-code", "lone-cr", "crlf", "byte-order-mark", "next-line", "c1-control"],
)
def test_multiline_unsafe_character_stays_quoted(text):
    result = minimal_yaml({"text": text})

    assert result.startswith('text: "')
    assert yaml.safe_load(result) == {"text": text}


@pytest.mark.parametrize(
    "text",
    ["line\u2028sep\tx\nnext\n", "para\u2029graph \nnext\n"],
    ids=["line-separator", "paragraph-separator"],
)
def test_multiline_unicode_line_separator_keeps_block_scalar(text):
    result = minimal_yaml({"text": text})

    assert result.startswith("text: |")
    assert yaml.safe_load(result) == {"text": text}


def test_nested_multiline_value_keeps_block_scalar():
    data = {"tools": [{"name": "run", "body": "def f():\n\treturn 1\n"}]}
    result = minimal_yaml(data)

    assert "  body: |\n    def f():\n    \treturn 1\n" in result
    assert yaml.safe_load(result) == data


@pytest.mark.parametrize(
    "text",
    ["a\x85b", "a\u2028b", "a\u2029b"],
    ids=["next-line", "line-separator", "paragraph-separator"],
)
def test_line_break_without_line_feed_is_double_quoted(text):
    result = minimal_yaml({"text": text})

    assert result.startswith('text: "')
    assert yaml.safe_load(result) == {"text": text}


def test_text_round_trips_exactly():
    alphabet = "a \t\r\n:'\x85\u2028"
    texts = ["".join(chars) for n in range(1, 5) for chars in itertools.product(alphabet, repeat=n)]
    assert len(texts) > 4000

    for text in texts:
        result = minimal_yaml({"t": text}, drop_empties=False)
        assert yaml.safe_load(result) == {"t": text}, (text, result)
        if not text.endswith("\n"):
            # Callers strip the document; only trailing line feeds may be lost to that.
            assert yaml.safe_load(result.strip()) == {"t": text}, (text, result)


# What a reader of YAML 1.1 could take for something else, and what the writer has to put in quotes or in a block.
TEXTS = [
    *(
        "yes",
        "No",
        "null",
        "~",
        "true",
        "1e3",
        "1.5e+3",
        ".5",
        "0x1F",
        "0b1",
        "010",
        "12:30:45",
        "1:2.5",
    ),
    *(
        "2024-01-01",
        "2024-1-1 10:00:00",
        "2024-01-01T10:00:00Z",
        "<<",
        "=",
        ".inf",
        "-.INF",
        ".nan",
    ),
    *("---", "--- a", "...", "- a", "-", "?", "? a", "a: b", "a:", ": a", ":a", "a #b", "a#b"),
    *("", " ", "\n", "\n\n", " a\nb", "a\n", "a\n\n", "a\n ", "x\n\u2028", "\u2028a\nb\u2028"),
    *("k" * 122, "k" * 123, "k" * 200),
]
CHARACTERS = (
    "ab \t\n\r:-#?,[]{}&*!|>'\"%@`~=<.0123456789_xeE+\\TZ\x00\x07\x1b\x7f\x85\xa0\u2028\u2029\u3000"
    "\ufeff\ufffe\ufffd\u00e9\u4e2d\U0001f389\U0010ffff"
)
LEAVES = [None, True, False, 0, -1, 10**30, 1.0, -0.0, 1e16, 1e-7, 1.5e-9, 1e100]
LEAVES += [float("inf"), float("-inf"), float("nan")]


class _Reference(yaml.SafeDumper):
    """The dumper that wrote what a model read in 1.x."""

    def ignore_aliases(self, data):
        return True

    def analyze_scalar(self, scalar):
        analysis = super().analyze_scalar(scalar)
        if analysis.multiline:
            unsafe = r"[\x00-\x08\x0b-\x1f\x7f-\x9f\ud800-\udfff\ufeff\ufffe\uffff]|[^\S\n]\n*\Z"
            analysis.allow_block = not re.search(unsafe, scalar)
            analysis.allow_single_quoted = False
        return analysis


_Reference.add_representer(
    str,
    lambda dumper, text: dumper.represent_scalar(
        "tag:yaml.org,2002:str", text, style="|" if "\n" in text else None
    ),
)


def _reference(value):
    return yaml.dump(
        value,
        Dumper=_Reference,
        default_flow_style=False,
        sort_keys=False,
        allow_unicode=True,
        width=2**31 - 1,
    )


def _text(r):
    if r.random() < 0.45:
        return r.choice(TEXTS)
    return "".join(r.choice(CHARACTERS) for _ in range(r.randint(0, 9)))


def _value(r, depth):
    kind = r.random()
    if depth == 0 or kind < 0.35:
        return (
            _text(r) if r.random() < 0.6 else r.choice([*LEAVES, r.random(), r.randint(-9, 10**9)])
        )
    size = range(r.randint(0, 3))
    if kind < 0.7:
        return {
            _text(r) if r.random() < 0.9 else r.randint(-9, 99): _value(r, depth - 1) for _ in size
        }
    held = [_value(r, depth - 1) for _ in size]
    return tuple(held) if kind > 0.95 else held


class TestSameTextAsPyYAML:
    def test_each_text_alone_in_a_list_as_a_value_and_as_a_key(self):
        texts = [
            *TEXTS,
            *CHARACTERS,
            *(f"a{c}b" for c in CHARACTERS),
            *(f"a\n{c}b" for c in CHARACTERS),
        ]
        for text in texts:
            for value in ([text], {"k": text}, {text: "v"}, [[text], {"k": [text]}]):
                assert minimal_yaml(value, drop_empties=False) == _reference(value), repr(value)

    @pytest.mark.parametrize("seed", range(4))
    def test_values_of_any_depth(self, seed):
        r = random.Random(seed)
        for _ in range(5000):
            value = _value(r, 4)
            if not isinstance(value, str):  # a text is read as JSON
                assert minimal_yaml(value, drop_empties=False) == _reference(value), repr(value)


class _Color(enum.Enum):
    RED = "red"


class TestWhatTheWriterDoesNotKnow:
    @pytest.mark.parametrize(
        ("value", "text"),
        [
            (datetime(2024, 1, 1), '"2024-01-01T00:00:00"'),
            ({"b", "a"}, '["a","b"]'),
            (b"abc\xff", '"YWJj/w=="'),
            ({True: 1, "at": {"on": b"abc"}}, '{"true":1,"at":{"on":"YWJj"}}'),
            (_Color.RED, '"red"'),
            (Decimal("1.5"), '"1.5"'),
            (UUID(int=1), '"00000000-0000-0000-0000-000000000001"'),
        ],
        ids=["date", "set", "bytes", "mapping", "enum", "decimal", "uuid"],
    )
    def test_is_json_in_its_place(self, value, text):
        written = minimal_yaml({"note": "a\nb", "items": [value, 1], "held": value})

        assert written == f"note: |-\n  a\n  b\nitems:\n- {text}\n- 1\nheld: {text}\n"

    def test_a_value_that_json_has_no_form_for_raises(self):
        with pytest.raises(TypeError):
            minimal_yaml({"held": object()})
