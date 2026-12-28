"""Tests for lionagi/ln/_json_dump.py JSON serialization utilities."""

from __future__ import annotations

import datetime as dt
import json
from enum import Enum
from pathlib import Path

from lionagi.ln._json_dump import get_json_default, json_dumps


# Test fixtures and helpers
class Color(Enum):
    RED = 1
    GREEN = 2
    BLUE = 3


class DummyModel:
    """Test model with model_dump method."""

    def model_dump(self):
        return {"field": "value"}


class DummyDict:
    """Test model with dict method."""

    def dict(self):
        return {"data": "test"}


class FailingModel:
    """Model that raises exception on model_dump."""

    def model_dump(self):
        raise ValueError("Intentional failure")


class ComplexObject:
    """Non-serializable object for testing safe fallback."""

    def __init__(self, value):
        self.value = value

    def __repr__(self):
        return f"ComplexObject(value={self.value})"


def test_custom_default_function():
    """Test providing custom default function."""

    def custom_default(obj):
        if isinstance(obj, ComplexObject):
            return {"custom": obj.value}
        raise TypeError("Not serializable")

    obj = ComplexObject("test")
    result = json_dumps(obj, default=custom_default)
    data = json.loads(result)
    assert data == {"custom": "test"}


def test_get_json_default_with_order():
    """Test get_json_default with custom type order."""

    class CustomType:
        pass

    default = get_json_default(
        order=[CustomType],
        additional={CustomType: lambda x: "custom"},
    )

    obj = CustomType()
    result = default(obj)
    assert result == "custom"


def test_get_json_default_extend_default():
    """Test get_json_default with extend_default."""

    class CustomType:
        pass

    default = get_json_default(
        order=[CustomType],
        additional={CustomType: lambda x: "custom"},
        extend_default=True,
    )

    path = Path("/tmp/test")
    result = default(path)
    assert result == "/tmp/test"


def test_get_json_default_no_extend():
    """Test get_json_default without extend_default."""

    class CustomType:
        pass

    default = get_json_default(
        order=[CustomType],
        additional={CustomType: lambda x: "custom"},
        extend_default=False,
    )

    obj = CustomType()
    result = default(obj)
    assert result == "custom"


def test_passthrough_datetime_option():
    """Test passthrough_datetime option."""
    dt_val = dt.datetime(2024, 1, 1, 12, 0, 0)

    result = json_dumps(dt_val, passthrough_datetime=True)
    data = json.loads(result)
    assert isinstance(data, str)
    assert "2024-01-01" in data
