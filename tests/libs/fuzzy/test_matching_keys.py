"""The keys of a mapping under the names they are like."""

import inspect
from types import SimpleNamespace

import pytest
from pydantic import BaseModel

from lionagi.ln import fuzzy_match_keys, fuzzy_validate_mapping
from lionagi.ln.fuzzy import FuzzyMatchKeysParams

GIVEN = {"user_name": "Ada", "extra": 1, "age": 36}
KEYS = ["username", "age", "email"]


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({}, {"username": "Ada", "extra": 1, "age": 36}),
        ({"handle_unmatched": "remove"}, {"username": "Ada", "age": 36}),
        (
            {"handle_unmatched": "fill"},
            {"username": "Ada", "age": 36, "email": None, "extra": 1},
        ),
        (
            {"handle_unmatched": "force", "fill_value": "?"},
            {"username": "Ada", "age": 36, "email": "?"},
        ),
        (
            {"handle_unmatched": "force", "fill_mapping": {"email": "@", "age": 0}},
            {"username": "Ada", "age": 36, "email": "@"},
        ),
        (
            {"handle_unmatched": "force", "fill_value": 0, "fill_mapping": {"age": 1}},
            {"username": "Ada", "age": 36, "email": 0},
        ),
        ({"fuzzy_match": False}, GIVEN),
        ({"fuzzy_match": False, "handle_unmatched": "remove"}, {"age": 36}),
        ({"similarity_threshold": 1, "handle_unmatched": "remove"}, {"age": 36}),
        (
            {"similarity_algo": "levenshtein", "similarity_threshold": 0.8},
            {"username": "Ada", "extra": 1, "age": 36},
        ),
        (
            {"similarity_algo": lambda one, other: float(one == "extra" and other == "email")},
            {"user_name": "Ada", "email": 1, "age": 36},
        ),
    ],
)
def test_what_becomes_of_each_key(options, expected):
    given = dict(GIVEN)
    assert fuzzy_match_keys(given, KEYS, **options) == expected
    assert fuzzy_validate_mapping(given, KEYS, **options) == expected
    assert FuzzyMatchKeysParams(**options)(given, KEYS) == expected
    assert given == GIVEN


def test_a_key_or_a_field_left_over_can_be_refused():
    with pytest.raises(ValueError, match=r"Unmatched keys found: \['extra'\]"):
        fuzzy_match_keys(GIVEN, KEYS, handle_unmatched="raise")
    with pytest.raises(ValueError, match=r"Missing required keys: \['email'\]"):
        fuzzy_match_keys(GIVEN, KEYS, strict=True)
    with pytest.raises(ValueError, match=r"Missing required keys: \['email'\]"):
        fuzzy_validate_mapping(GIVEN, KEYS, strict=True)
    whole = {"username": 1, "age": 2, "email": 3}
    assert fuzzy_match_keys(whole, KEYS, handle_unmatched="raise", strict=True) == whole


@pytest.mark.parametrize(
    "keys",
    [("name", "age"), {"name": str, "age": int}, {"name", "age"}, frozenset({"name", "age"})],
)
def test_the_names_come_in_any_collection(keys):
    found = fuzzy_match_keys({"nam": 1, "age": 2, "other": 3}, keys, handle_unmatched="remove")
    assert found == {"name": 1, "age": 2}


def test_without_names_the_mapping_is_copied():
    found = fuzzy_match_keys(GIVEN, ())
    assert found == GIVEN
    assert found is not GIVEN


@pytest.mark.parametrize(
    ("given", "keys", "options", "error", "message"),
    [
        (None, ["a"], {}, TypeError, "must be a dictionary"),
        ({}, None, {}, TypeError, "cannot be None"),
        ({}, "name", {}, TypeError, "bare str"),
        ({}, ["a"], {"similarity_threshold": 1.5}, ValueError, "between 0.0 and 1.0"),
        ({}, ["a"], {"similarity_threshold": -1}, ValueError, "between 0.0 and 1.0"),
        ({}, ["a"], {"similarity_algo": "unknown"}, ValueError, "Unknown similarity"),
    ],
)
def test_what_is_refused(given, keys, options, error, message):
    with pytest.raises(error, match=message):
        fuzzy_match_keys(given, keys, **options)


class Person(BaseModel):
    name: str
    age: int


@pytest.mark.parametrize(
    "given",
    [
        Person(name="Ada", age=36),
        SimpleNamespace(name="Ada", age=36),
        SimpleNamespace(to_dict=lambda **_: {"name": "Ada", "age": 36}),
        '{"name": "Ada", "age": 36}',
        "{'name': 'Ada', 'age': 36}",
        "{name: 'Ada', age: 36}",
        'Here:\n```json\n{"name": "Ada", "age": 36}\n```',
        'Here:\n```json\n{"name": "Ada", "age": 36}\n```\nand\n```json\n{"name": "B"}\n```',
    ],
    ids=[
        "model",
        "object",
        "to_dict",
        "json",
        "single-quotes",
        "bare-keys",
        "block",
        "first-block",
    ],
)
def test_a_value_is_read_as_a_mapping_first(given):
    assert fuzzy_validate_mapping(given, ["name", "age"]) == {"name": "Ada", "age": 36}


def _fails(**_):
    raise OSError


@pytest.mark.parametrize(
    "given",
    [
        42,
        "no JSON in here",
        '{"a": 1} {"a": 2}',
        object(),
        SimpleNamespace(to_dict=_fails),
        "[1, 2]",
    ],
    ids=["number", "text", "two-objects", "object", "failing-method", "list"],
)
def test_a_value_that_is_no_mapping_is_refused_or_has_no_keys(given):
    with pytest.raises(ValueError, match="Failed to convert input to dictionary"):
        fuzzy_validate_mapping(given, ["a"])
    found = fuzzy_validate_mapping(
        given, ["a"], suppress_conversion_errors=True, handle_unmatched="fill"
    )
    assert found == {"a": None}


def test_an_empty_text_has_no_keys():
    assert fuzzy_validate_mapping("", ["a"]) == {}


def test_none_is_refused_whatever_is_suppressed():
    with pytest.raises(TypeError, match="cannot be None"):
        fuzzy_validate_mapping(None, ["a"], suppress_conversion_errors=True)


def test_params_have_the_defaults_of_the_function():
    signature = inspect.signature(fuzzy_match_keys).parameters
    defaults = {name: parameter.default for name, parameter in signature.items()}
    forwarded = FuzzyMatchKeysParams().default_kw()
    assert forwarded == {name: defaults[name] for name in forwarded}
    # The values to fill with are left to the function until they are named
    assert defaults.keys() - forwarded.keys() == {"d_", "keys", "fill_value", "fill_mapping"}


class TestOrder:
    """What a mapping becomes does not hang on the hash seed. Each test has so many keys that a set would fail it."""

    def test_the_first_of_two_close_keys_takes_the_field(self):
        for n in range(24):
            found = fuzzy_validate_mapping(
                {f"username_{n}x": "first", f"username_{n}y": "second"},
                [f"username_{n}"],
                handle_unmatched="force",
            )
            assert found == {f"username_{n}": "first"}

    @pytest.mark.parametrize("handle_unmatched", ["fill", "force"])
    def test_the_fields_left_out_keep_the_order_of_the_keys(self, handle_unmatched):
        keys = [f"{n * 7919 % 1000:03d}" for n in range(24)]
        found = fuzzy_validate_mapping({}, dict.fromkeys(keys), handle_unmatched=handle_unmatched)
        assert list(found) == keys

    @pytest.mark.parametrize("made", [set, frozenset])
    def test_keys_given_as_a_set_are_read_in_sorted_order(self, made):
        for n in range(24):
            close = [f"username_{n}y", f"username_{n}x"]
            found = fuzzy_validate_mapping({f"username_{n}": 1}, made(close))
            assert found == {f"username_{n}x": 1}
        keys = [f"{n * 7919 % 1000:03d}" for n in range(24)]
        assert list(fuzzy_validate_mapping({}, made(keys), handle_unmatched="fill")) == sorted(keys)

    def test_the_order_of_a_set_does_not_need_keys_that_print_differently(self):
        class Alike(str):
            def __str__(self):
                return "the same"

            __repr__ = __str__

        keys = [f"{n * 7919 % 1000:03d}" for n in range(24)]
        found = fuzzy_validate_mapping({}, set(map(Alike, keys)), handle_unmatched="fill")
        assert list(found) == sorted(keys)

    @pytest.mark.parametrize("handle_unmatched", ["ignore", "fill"])
    def test_the_keys_nothing_matches_keep_their_order(self, handle_unmatched):
        given = {f"{n * 7919 % 1000:03d}": n for n in range(24)}
        found = fuzzy_validate_mapping(given, ["zzz"], handle_unmatched=handle_unmatched)
        assert [key for key in found if key != "zzz"] == list(given)
