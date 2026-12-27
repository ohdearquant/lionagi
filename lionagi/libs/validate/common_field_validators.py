# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from pydantic import BaseModel, JsonValue

from lionagi.ln import Undefined, is_pydantic_model_class

from .validate_boolean import validate_boolean


def validate_boolean_field(cls, value, default=None) -> bool | None:
    """Coerce value to bool via validate_boolean; return default on failure."""
    try:
        return validate_boolean(value)
    except Exception:
        return default


def validate_nullable_string_field(
    cls, value, field_name: str | None = None, strict=True
) -> str | None:
    """Return value if non-empty string; None on blank/None; raises ValueError if strict and not a string."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None

    if not isinstance(value, str):
        if strict:
            raise ValueError(f"{field_name or 'Field'} must be a string.")
        return None

    return value


def validate_nullable_jsonvalue_field(cls, value) -> JsonValue | None:
    """Return None on empty/None input; otherwise return value unchanged."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    return value


def validate_callable(cls, value, undefind_able: bool = True, check_name: bool = False) -> callable:
    """Return value if callable (or None/Undefined when undefind_able=True); raises ValueError otherwise."""
    if not callable(value):
        if undefind_able and value in [None, Undefined]:
            pass
        else:
            raise ValueError("Value must be a callable function")
    if check_name and not hasattr(value, "__name__"):
        raise ValueError("Function must have a name.")
    return value


def validate_model_to_type(cls, value):
    if value is None:
        return BaseModel
    if is_pydantic_model_class(value):
        return value
    if isinstance(value, BaseModel):
        return value.__class__
    raise ValueError("Base must be a BaseModel subclass or instance.")
