"""`fuzzy_json`: which faults it repairs, that it changes no text on the way, and what it refuses."""

import time

import pytest

from lionagi.ln import fuzzy_json
from lionagi.ln.fuzzy import MAX_JSON_INPUT_SIZE


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ('{"a": [1, -2.5, true, null]}', {"a": [1, -2.5, True, None]}),
        ("[]", []),
        ("{'a': 'b'}", {"a": "b"}),
        ("{a: 1, b-c: 2, d.e: 3, $f: 4, 5: 6}", {"a": 1, "b-c": 2, "d.e": 3, "$f": 4, "5": 6}),
        ("{true: 1, None: 2}", {"true": 1, "None": 2}),
        ('{"a": 1,}', {"a": 1}),
        ('["a", [1, 2 , ] ,\n]', ["a", [1, 2]]),
        ('{"a": [1, {"b": 2', {"a": [1, {"b": 2}]}),
        ('{"a": [1, {"b": 2},', {"a": [1, {"b": 2}]}),
        ("{'a': True, 'b': [False, None]}", {"a": True, "b": [False, None]}),
        (" {outer: {'in': \"x\",}, k: ['y', -2", {"outer": {"in": "x"}, "k": ["y", -2]}),
    ],
)
def test_what_a_model_often_gets_wrong_is_repaired(text, value):
    assert fuzzy_json(text) == value


@pytest.mark.parametrize(
    ("written", "read"),
    [
        ("def f():\n    return 1\n", "def f():\n    return 1\n"),
        ("a\tb\r\n  c\x01", "a\tb\r\n  c\x01"),
        ("two  spaces, a: b, {c: 1,} [2,] True", "two  spaces, a: b, {c: 1,} [2,] True"),
        (r"\d+\.\w \u12 C:\Users", r"\d+\.\w \u12 C:\Users"),
        (r"\\ \/ \n \u00e9 \ud83d\ude00", "\\ / \n \u00e9 \U0001f600"),
        ("a\\\nb", "a\\\nb"),
    ],
)
@pytest.mark.parametrize("quote", ['"', "'"])
def test_a_text_is_kept_as_written_while_the_rest_is_repaired(written, read, quote):
    assert fuzzy_json(f"{{key: {quote}{written}{quote},}}") == {"key": read}


def test_a_quote_inside_a_text_is_kept():
    assert fuzzy_json(r"""{'a': 'say "hi"', 'b': "it's", 'c': 'it\'s', "d": "\"e\""}""") == {
        "a": 'say "hi"',
        "b": "it's",
        "c": "it's",
        "d": '"e"',
    }


@pytest.mark.parametrize(
    "text",
    [
        "{completely broken",
        "{a}",
        '{"a": }',
        '{"a": 1}}',
        '{"a": 1]',
        '{"a": "cut off',
        "{'a': 'it's'}",
        "[1 2]",
        "[1,, 2]",
        "{,}",
        "[1, {,",
        "['a', [,]]",
        "[a: 1]",
        '{"a": word}',
        '{"a": 1} and more',
        "]",
        ",",
    ],
)
def test_what_has_no_one_reading_is_refused(text):
    with pytest.raises(ValueError, match="^Invalid JSON string$"):
        fuzzy_json(text)


@pytest.mark.parametrize("text", ['"text"', "'text'", "42", "null", "True"])
def test_json_that_is_no_object_and_no_array_is_refused(text):
    with pytest.raises(TypeError, match="dict or list, got primitive type"):
        fuzzy_json(text)


def test_what_is_no_text_an_empty_text_and_a_long_text_are_refused():
    with pytest.raises(TypeError, match="must be a string"):
        fuzzy_json(b"{}")
    for empty in ("", " \n"):
        with pytest.raises(ValueError, match="is empty"):
            fuzzy_json(empty)
    assert fuzzy_json("[1]", max_size=3) == [1]
    with pytest.raises(ValueError, match=r"4 characters\) exceeds maximum \(3 characters\)"):
        fuzzy_json("[12]", max_size=3)
    with pytest.raises(ValueError, match="exceeds maximum"):
        fuzzy_json(" " * MAX_JSON_INPUT_SIZE + "1")


@pytest.mark.parametrize("part", ["\\'", '\\"', "'", '"', "\\", "{", "a ", ",", "[',"])
def test_a_long_broken_text_is_refused_in_time_that_grows_with_its_length(part):
    started = time.perf_counter()
    with pytest.raises(ValueError, match="Invalid JSON string"):
        fuzzy_json("{'a': " + part * 100_000 + " x")
    assert time.perf_counter() - started < 5
