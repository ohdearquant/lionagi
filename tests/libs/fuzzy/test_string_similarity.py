"""How alike two texts are, and which of several is most like one."""

import random

import pytest

from lionagi.ln import string_similarity
from lionagi.ln.fuzzy._string_similarity import (
    SIMILARITY_ALGO_MAP,
    jaro_distance,
    jaro_winkler_similarity,
    levenshtein_distance,
)

EVERY = pytest.mark.parametrize("name", SIMILARITY_ALGO_MAP)


@pytest.mark.parametrize(
    ("name", "one", "other", "expected"),
    [
        ("cosine", "", "a", 0),
        ("cosine", "a", "", 0),
        ("cosine", "abc", "def", 0),
        ("cosine", "python", "pytohn", 1),
        ("cosine", "ab", "abcdefgh", 0.5),
        ("hamming", "", "", 0),
        ("hamming", "hello", "help", 0),
        ("hamming", "hello", "hella", 0.8),
        ("levenshtein", "", "", 1),
        ("levenshtein", "", "abc", 0),
        ("levenshtein", "hello", "helo", 0.8),
        ("levenshtein", "sunday", "saturday", 0.625),
        ("sequence_matcher", "abcd", "bcde", 0.75),
        ("jaro_winkler", "", "", 1),
        ("jaro_winkler", "abc", "", 0),
        ("jaro_winkler", "", "abc", 0),
        ("jaro_winkler", "abc", "xyz", 0),
        ("jaro_winkler", "dwayne", "duane", 0.84),
        ("jaro_winkler", "martha", "marhta", 0.9611),
        ("jaro_winkler", "dixon", "dicksonx", 0.8133),
        ("jaro_winkler", "username", "username_id", 0.9455),
    ],
)
def test_known_values(name, one, other, expected):
    assert SIMILARITY_ALGO_MAP[name](one, other) == pytest.approx(expected, abs=1e-4)


@EVERY
def test_every_measure_lies_between_0_and_1_and_is_1_for_one_text(name):
    measure = SIMILARITY_ALGO_MAP[name]
    r = random.Random(0)
    for _ in range(500):
        one, other = ("".join(r.choices("ab中_", k=r.randint(1, 8))) for _ in range(2))
        assert 0 <= measure(one, other) <= 1
        assert measure(one, one) == pytest.approx(1)


@pytest.mark.parametrize(
    ("one", "other", "expected"),
    [
        ("jellyfish", "smellyfish", 0.8963),
        ("a", "a", 1),
        ("ab", "ba", 0),
        ("abcd", "badc", 5 / 6),
    ],
)
def test_jaro(one, other, expected):
    assert jaro_distance(one, other) == pytest.approx(expected, abs=1e-4)


def test_the_weight_of_a_common_beginning():
    assert jaro_winkler_similarity("dwayne", "duane", scaling=0.2) == pytest.approx(
        0.8578, abs=1e-4
    )
    assert jaro_winkler_similarity("dwayne", "duane", scaling=0) == jaro_distance("dwayne", "duane")
    with pytest.raises(ValueError, match="between 0 and 0.25"):
        jaro_winkler_similarity("a", "a", scaling=0.5)


@pytest.mark.parametrize(
    ("one", "other", "expected"),
    [
        ("", "", 0),
        ("abc", "", 3),
        ("", "xyz", 3),
        ("kitten", "sitting", 3),
        ("saturday", "sunday", 3),
        ("flaw", "lawn", 2),
        ("String", "string", 1),
    ],
)
def test_levenshtein(one, other, expected):
    assert levenshtein_distance(one, other) == levenshtein_distance(other, one) == expected


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({}, ["Hello", "hello", "help", "world"]),
        ({"threshold": 0.8}, ["Hello", "hello", "help"]),
        ({"threshold": 1}, ["Hello", "hello"]),
        ({"case_sensitive": True}, ["hello"]),
        ({"return_most_similar": True}, "Hello"),
        ({"return_most_similar": True, "case_sensitive": True}, "hello"),
        ({"algorithm": "hamming"}, ["Hello", "hello", "world"]),
        (
            {"algorithm": lambda one, other: float(other == "help")},
            ["help", "world", "Hello", "hello"],
        ),
    ],
)
def test_the_words_come_in_the_order_of_their_likeness(options, expected):
    assert string_similarity("hello", ["world", "Hello", "hello", "help"], **options) == expected


def test_no_word_is_alike_enough():
    assert string_similarity("hello", ["bye"], threshold=0.8) is None
    assert string_similarity("hello", ["bye"], threshold=0.8, return_most_similar=True) is None


def test_what_is_no_text_is_compared_as_one():
    assert string_similarity(123, [123, 456], threshold=0.9) == ["123"]


@pytest.mark.parametrize(
    ("words", "options", "message"),
    [
        ([], {}, "must not be empty"),
        (["a"], {"threshold": 2}, "threshold must be between"),
        (["a"], {"threshold": -0.1}, "threshold must be between"),
        (["a"], {"algorithm": "unknown"}, "algorithm must be"),
        (["a"], {"algorithm": 123}, "algorithm must be"),
    ],
)
def test_what_is_refused(words, options, message):
    with pytest.raises(ValueError, match=message):
        string_similarity("a", words, **options)
