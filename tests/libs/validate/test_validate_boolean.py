"""A value read as true or false."""

import pytest

from lionagi.libs.validate.validate_boolean import FALSE_VALUES, TRUE_VALUES, validate_boolean


class Says:
    def __init__(self, text):
        self.text = text

    def __str__(self):
        if self.text is None:
            raise OSError("no text")
        return self.text


@pytest.mark.parametrize(("values", "read"), [(TRUE_VALUES, True), (FALSE_VALUES, False)])
def test_a_word_is_read_in_any_case_and_with_space_around_it(values, read):
    for word in values:
        for given in (word, word.upper(), f" {word} ", Says(word)):
            assert validate_boolean(given) is read, given


@pytest.mark.parametrize(
    "value", [True, False, 0, 0.0, 0j, 1, -1, 1.5, float("inf"), 1j, complex(1, 1)]
)
def test_a_number_is_true_when_it_is_not_zero(value):
    assert validate_boolean(value) is bool(value)


@pytest.mark.parametrize(
    ("text", "read"),
    [("1.0", True), ("-1", True), ("0.0", False), ("0j", False), ("1j", True), ("1+1j", True)],
)
def test_a_number_in_a_text_is_read_as_the_number(text, read):
    assert validate_boolean(text) is read


def test_what_is_neither_is_refused():
    with pytest.raises(TypeError, match="Cannot convert None to boolean"):
        validate_boolean(None)
    with pytest.raises(TypeError):
        validate_boolean(Says(None))
    for blank in ("", "   "):
        with pytest.raises(ValueError, match="Cannot convert empty string to boolean"):
            validate_boolean(blank)
    for given in ("invalid", "truthy", "falsey", object(), len, ..., range(5)):
        with pytest.raises((ValueError, TypeError)):
            validate_boolean(given)
