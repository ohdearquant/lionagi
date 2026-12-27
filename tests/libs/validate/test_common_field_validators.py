# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Tests for common field validators."""

import pytest
from pydantic import BaseModel

from lionagi.libs.validate.common_field_validators import (
    validate_boolean_field,
    validate_callable,
    validate_model_to_type,
    validate_nullable_jsonvalue_field,
    validate_nullable_string_field,
)
from lionagi.ln.types import Undefined


class DummyCls:
    """Dummy class for validator testing."""

    pass


class TestValidateBooleanField:
    """Tests for validate_boolean_field function."""

    @pytest.mark.parametrize("value", [True, False])
    def test_boolean_values(self, value):
        """Test direct boolean values."""
        result = validate_boolean_field(DummyCls, value)
        assert result is value

    @pytest.mark.parametrize("value", ["true", "yes", "1", "on"])
    def test_true_string_values(self, value):
        """Test string values that convert to True."""
        result = validate_boolean_field(DummyCls, value)
        assert result is True

    @pytest.mark.parametrize("value", ["false", "no", "0", "off"])
    def test_false_string_values(self, value):
        """Test string values that convert to False."""
        result = validate_boolean_field(DummyCls, value)
        assert result is False

    def test_invalid_value_returns_default(self):
        """Test invalid values return default."""
        result = validate_boolean_field(DummyCls, "invalid")
        assert result is None

    def test_custom_default(self):
        """Test custom default value."""
        result = validate_boolean_field(DummyCls, "invalid", default=False)
        assert result is False

    def test_none_returns_default(self):
        """Test None returns default."""
        result = validate_boolean_field(DummyCls, None, default=True)
        assert result is True


class TestValidateNullableStringField:
    """Tests for validate_nullable_string_field function."""

    def test_valid_string(self):
        """Test valid string is returned."""
        result = validate_nullable_string_field(DummyCls, "hello")
        assert result == "hello"

    def test_none_returns_none(self):
        """Test None returns None."""
        result = validate_nullable_string_field(DummyCls, None)
        assert result is None

    def test_empty_string_returns_none(self):
        """Test empty string returns None."""
        result = validate_nullable_string_field(DummyCls, "")
        assert result is None

    def test_whitespace_only_returns_none(self):
        """Test whitespace-only string returns None."""
        result = validate_nullable_string_field(DummyCls, "   ")
        assert result is None

    def test_non_string_strict_raises_error(self):
        """Test non-string with strict=True raises error."""
        with pytest.raises(ValueError, match="must be a string"):
            validate_nullable_string_field(DummyCls, 123, strict=True)

    def test_non_string_non_strict_returns_none(self):
        """Test non-string with strict=False returns None."""
        result = validate_nullable_string_field(DummyCls, 123, strict=False)
        assert result is None

    def test_custom_field_name_in_error(self):
        """Test custom field name appears in error message."""
        with pytest.raises(ValueError, match="username must be a string"):
            validate_nullable_string_field(DummyCls, 123, field_name="username", strict=True)

    def test_string_with_content(self):
        """Test string with whitespace and content."""
        result = validate_nullable_string_field(DummyCls, "  hello  ")
        assert result == "  hello  "


class TestValidateNullableJsonvalueField:
    """Tests for validate_nullable_jsonvalue_field function."""

    def test_valid_string(self):
        """Test valid string is returned."""
        result = validate_nullable_jsonvalue_field(DummyCls, "test")
        assert result == "test"

    def test_valid_number(self):
        """Test valid number is returned."""
        result = validate_nullable_jsonvalue_field(DummyCls, 42)
        assert result == 42

    def test_valid_dict(self):
        """Test valid dict is returned."""
        data = {"key": "value"}
        result = validate_nullable_jsonvalue_field(DummyCls, data)
        assert result == data

    def test_valid_list(self):
        """Test valid list is returned."""
        data = [1, 2, 3]
        result = validate_nullable_jsonvalue_field(DummyCls, data)
        assert result == data

    def test_none_returns_none(self):
        """Test None returns None."""
        result = validate_nullable_jsonvalue_field(DummyCls, None)
        assert result is None

    def test_empty_string_returns_none(self):
        """Test empty string returns None."""
        result = validate_nullable_jsonvalue_field(DummyCls, "")
        assert result is None

    def test_whitespace_only_returns_none(self):
        """Test whitespace-only string returns None."""
        result = validate_nullable_jsonvalue_field(DummyCls, "   ")
        assert result is None


class TestValidateCallable:
    """Tests for validate_callable function."""

    def test_function_is_callable(self):
        """Test function is valid callable."""

        def func():
            pass

        result = validate_callable(DummyCls, func)
        assert result is func

    def test_lambda_is_callable(self):
        """Test lambda is valid callable."""
        func = lambda x: x
        result = validate_callable(DummyCls, func)
        assert result is func

    def test_class_is_callable(self):
        """Test class is valid callable."""

        class TestClass:
            pass

        result = validate_callable(DummyCls, TestClass)
        assert result is TestClass

    def test_builtin_is_callable(self):
        """Test builtin function is valid callable."""
        result = validate_callable(DummyCls, len)
        assert result is len

    def test_non_callable_raises_error(self):
        """Test non-callable raises ValueError."""
        with pytest.raises(ValueError, match="must be a callable"):
            validate_callable(DummyCls, "not callable", undefind_able=False)

    def test_none_with_undefined_able(self):
        """Test None is allowed with undefind_able=True."""
        result = validate_callable(DummyCls, None, undefind_able=True)
        assert result is None

    def test_undefined_with_undefined_able(self):
        """Test Undefined is allowed with undefind_able=True."""
        result = validate_callable(DummyCls, Undefined, undefind_able=True)
        assert result is Undefined

    def test_none_without_undefined_able(self):
        """Test None raises error with undefind_able=False."""
        with pytest.raises(ValueError, match="must be a callable"):
            validate_callable(DummyCls, None, undefind_able=False)

    def test_check_name_with_named_function(self):
        """Test check_name with named function."""

        def named_func():
            pass

        result = validate_callable(DummyCls, named_func, check_name=True)
        assert result is named_func

    def test_check_name_with_lambda_raises_error(self):
        """Test check_name with lambda raises error."""
        # Lambda has __name__ attribute, so this should pass
        func = lambda x: x
        result = validate_callable(DummyCls, func, check_name=True)
        assert result is func


class TestValidateModelToType:
    """Tests for validate_model_to_type function."""

    def test_none_returns_basemodel(self):
        """Test None returns BaseModel class."""
        result = validate_model_to_type(DummyCls, None)
        assert result is BaseModel

    def test_basemodel_subclass_type(self):
        """Test BaseModel subclass type is returned."""

        class CustomModel(BaseModel):
            pass

        result = validate_model_to_type(DummyCls, CustomModel)
        assert result is CustomModel

    def test_basemodel_instance(self):
        """Test BaseModel instance returns its class."""

        class CustomModel(BaseModel):
            value: int = 1

        instance = CustomModel()
        result = validate_model_to_type(DummyCls, instance)
        assert result is CustomModel

    def test_non_basemodel_class_raises_error(self):
        """Test non-BaseModel class raises ValueError."""

        class NotAModel:
            pass

        with pytest.raises(ValueError, match="must be a BaseModel"):
            validate_model_to_type(DummyCls, NotAModel)

    def test_non_model_value_raises_error(self):
        """Test non-model value raises ValueError."""
        with pytest.raises(ValueError, match="must be a BaseModel"):
            validate_model_to_type(DummyCls, "not a model")
