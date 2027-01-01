# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Tests for LionAGI error classes."""

import ast
import importlib
from pathlib import Path

import pytest

from lionagi._errors import (
    ConfigurationError,
    EmptyOutgoingContentError,
    ExecutionError,
    InputTokenCapError,
    ItemNotFoundError,
    LionError,
    NotFoundError,
    OperationError,
)

_EXPECTED_ALL = (
    "LionError",
    "NotFoundError",
    "OperationError",
    "ExecutionError",
    "RequestRefusedError",
    "ConfigurationError",
    "EmptyOutgoingContentError",
    "InputTokenCapError",
    "ItemNotFoundError",
)


class TestLionError:
    def test_default_initialization(self):
        error = LionError()
        assert str(error) == "LionAGI error"
        assert error.message == "LionAGI error"
        assert error.details == {}
        assert error.status_code == 500

    def test_custom_message(self):
        error = LionError("Custom error message")
        assert str(error) == "Custom error message"
        assert error.message == "Custom error message"

    def test_with_details(self):
        details = {"key": "value", "count": 42}
        error = LionError("Error", details=details)
        assert error.details == details

    def test_with_status_code(self):
        error = LionError("Error", status_code=404)
        assert error.status_code == 404

    def test_with_cause(self):
        cause = ValueError("Original error")
        error = LionError("Wrapped error", cause=cause)
        assert error.get_cause() is cause
        assert error.__cause__ is cause

    def test_to_dict_basic(self):
        error = LionError("Test error", status_code=400)
        result = error.to_dict()
        assert result == {
            "error": "LionError",
            "message": "Test error",
            "status_code": 400,
        }

    def test_to_dict_with_details(self):
        error = LionError("Error", details={"field": "value"})
        result = error.to_dict()
        assert result["details"] == {"field": "value"}

    def test_to_dict_with_cause(self):
        cause = ValueError("Root cause")
        error = LionError("Error", cause=cause)
        result = error.to_dict(include_cause=True)
        assert "cause" in result
        assert "ValueError" in result["cause"]

    def test_to_dict_without_cause(self):
        cause = ValueError("Root cause")
        error = LionError("Error", cause=cause)
        result = error.to_dict(include_cause=False)
        assert "cause" not in result

    def test_get_cause_no_cause(self):
        error = LionError("Error")
        assert error.get_cause() is None


class TestNotFoundError:
    def test_default_message(self):
        error = NotFoundError()
        assert error.message == "Item not found"
        assert error.status_code == 404

    def test_with_details(self):
        error = NotFoundError("User not found", details={"user_id": "123"})
        assert error.details["user_id"] == "123"

    def test_inheritance(self):
        error = NotFoundError()
        assert isinstance(error, LionError)


class TestOperationError:
    def test_initialization(self):
        error = OperationError("Operation failed")
        assert error.message == "Operation failed"

    def test_default_message(self):
        error = OperationError()
        assert error.message == "LionAGI error"

    def test_inheritance(self):
        error = OperationError()
        assert isinstance(error, LionError)
        assert isinstance(error, ValueError)


class TestExecutionError:
    def test_initialization(self):
        error = ExecutionError("Execution failed")
        assert error.message == "Execution failed"

    def test_default_message(self):
        error = ExecutionError()
        assert error.message == "LionAGI error"

    def test_inheritance(self):
        error = ExecutionError()
        assert isinstance(error, LionError)
        assert isinstance(error, RuntimeError)


class TestConfigurationError:
    def test_default_message(self):
        error = ConfigurationError()
        assert error.message == "Invalid configuration"
        assert error.status_code == 500

    def test_inheritance(self):
        error = ConfigurationError("bad config")
        assert isinstance(error, LionError)
        assert isinstance(error, ValueError)


class TestPublicSurface:
    def test_all_matches_expected(self):
        mod = importlib.import_module("lionagi._errors")
        declared = set(mod.__all__)
        expected = set(_EXPECTED_ALL)
        missing = expected - declared
        extra = declared - expected
        assert not missing, f"Names missing from __all__: {sorted(missing)}"
        assert not extra, f"Undocumented names in __all__: {sorted(extra)}"

    def test_all_entries_importable(self):
        mod = importlib.import_module("lionagi._errors")
        for name in mod.__all__:
            assert hasattr(mod, name), f"{name!r} declared in __all__ but not defined"

    def test_each_error_is_raised_or_stood_on(self):
        """An error nothing raises is one a program catches in vain (ADR-0147 Amendment 3)."""
        mod = importlib.import_module("lionagi._errors")
        package = Path(mod.__file__).parent
        used = set()
        for path in package.rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_text())):
                if isinstance(node, ast.ClassDef):
                    used |= {base.id for base in node.bases if isinstance(base, ast.Name)}
                elif isinstance(node, ast.Raise):
                    used |= {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}
        classes = {getattr(mod, name) for name in used if hasattr(mod, name)}
        assert classes == {getattr(mod, name) for name in mod.__all__}

    def test_empty_outgoing_content_error_in_all(self):
        mod = importlib.import_module("lionagi._errors")
        assert "EmptyOutgoingContentError" in mod.__all__

    def test_empty_outgoing_content_error_inheritance(self):
        error = EmptyOutgoingContentError()
        assert isinstance(error, LionError)
        assert isinstance(error, ValueError)


class TestInputTokenCapError:
    def test_default_message(self):
        error = InputTokenCapError()
        assert error.message == "Request input exceeds max_input_tokens"
        assert error.status_code == 400

    def test_is_the_failure_of_a_call_and_not_a_value_error(self):
        """A ValueError raised inside a validator is wrapped by pydantic with the whole input."""
        assert issubclass(InputTokenCapError, ExecutionError)
        assert not issubclass(InputTokenCapError, ValueError)


class TestAliases:
    def test_item_not_found_alias(self):
        assert ItemNotFoundError is NotFoundError


class TestErrorChaining:
    def test_chain_multiple_errors(self):
        original = ValueError("Original")
        wrapped = ConfigurationError("Settings", cause=original)
        final = OperationError("Operation", cause=wrapped)

        assert final.get_cause() is wrapped
        assert wrapped.get_cause() is original

    def test_traceback_preservation(self):
        """Test that cause preserves traceback."""
        try:
            raise ValueError("Original error")
        except ValueError as e:
            error = LionError("Wrapped", cause=e)
            assert error.__cause__ is e


class TestErrorSlots:
    def test_lion_error_has_slots(self):
        assert hasattr(LionError, "__slots__")
        assert "message" in LionError.__slots__
        assert "details" in LionError.__slots__
        assert "status_code" in LionError.__slots__

    def test_subclass_slots(self):
        assert ConfigurationError.__slots__ == ()


@pytest.mark.parametrize(
    "error_class,expected_status",
    [
        (LionError, 500),
        (NotFoundError, 404),
        (OperationError, 500),
        (ExecutionError, 500),
    ],
)
def test_error_status_codes(error_class, expected_status):
    error = error_class()
    assert error.status_code == expected_status


@pytest.mark.parametrize(
    "error_class",
    [
        LionError,
        NotFoundError,
        OperationError,
        ExecutionError,
    ],
)
def test_all_errors_are_exceptions(error_class):
    error = error_class()
    assert isinstance(error, Exception)
    assert isinstance(error, LionError)
