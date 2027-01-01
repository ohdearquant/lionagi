# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""The validators that several models share."""

import pytest
from pydantic import BaseModel

from lionagi.libs.validate.common_field_validators import (
    validate_callable,
    validate_model_to_type,
    validate_nullable_string_field,
)
from lionagi.ln.types import Undefined


class Choice(BaseModel):
    answer: int = 3


class Nameless:
    def __call__(self):
        return None


def test_a_blank_text_is_nothing_and_another_stays_as_it_is():
    for blank in (None, "", "   "):
        assert validate_nullable_string_field(None, blank) is None
    assert validate_nullable_string_field(None, "  hello  ") == "  hello  "


def test_what_is_no_text_is_refused_by_the_name_of_its_field():
    with pytest.raises(ValueError, match=r"^Field must be a string\."):
        validate_nullable_string_field(None, 123)
    with pytest.raises(ValueError, match=r"^username must be a string\."):
        validate_nullable_string_field(None, 123, field_name="username")
    assert validate_nullable_string_field(None, 123, strict=False) is None


def test_a_callable_may_be_left_out_unless_it_is_needed():
    for given in (len, Choice, Nameless(), None, Undefined):
        assert validate_callable(None, given) is given
    for given in (None, Undefined, "not callable"):
        with pytest.raises(ValueError, match="must be a callable"):
            validate_callable(None, given, undefind_able=False)
    with pytest.raises(ValueError, match="must be a callable"):
        validate_callable(None, "not callable")


def test_a_callable_may_need_a_name():
    assert validate_callable(None, len, check_name=True) is len
    with pytest.raises(ValueError, match="must have a name"):
        validate_callable(None, Nameless(), check_name=True)


def test_a_model_is_given_as_its_class():
    assert validate_model_to_type(None, None) is BaseModel
    assert validate_model_to_type(None, Choice) is Choice
    assert validate_model_to_type(None, Choice()) is Choice
    for wrong in (Nameless, "not a model", {"answer": 3}):
        with pytest.raises(ValueError, match="BaseModel subclass or instance"):
            validate_model_to_type(None, wrong)
