# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import re
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from lionagi.ln import to_dict

# What each form a model fills in here takes: its own fields and no other.
_FORM = ConfigDict(
    populate_by_name=True,
    validate_assignment=True,
    extra="forbid",
    arbitrary_types_allowed=True,
    use_enum_values=True,
    validate_default=True,
)


# `0.8`, `80%` or `4/5`, and last what makes it a complex number; `inf` and `nan` are numbers too
_NUMBER = re.compile(
    r"(?P<number>[-+]?(?:\d*\.)?\d+(?:e[-+]?\d+)?|[-+]?\b(?:inf|infinity|nan)\b)"
    r"(?:(?P<percent>%)|/(?P<divisor>\d+))?(?P<complex>(?:[-+][-+.\de]+)?j\b)?",
    re.I,
)


def _first_number(text: str) -> float:
    found = _NUMBER.search(text)
    if found is None or found["complex"]:
        raise ValueError(f"no number, or a complex one, in {text!r}")
    return float(found["number"]) / (100 if found["percent"] else int(found["divisor"] or 1))


class Reason(BaseModel):
    model_config = _FORM

    title: str | None = None
    content: str | None = None
    confidence_score: float | None = Field(
        None,
        title="Confidence Score",
        description=(
            "Numeric confidence score (0.0 to 1.0, up to three decimals) indicating "
            "how well you've met user expectations. Use this guide:\n"
            "  • 1.0: Highly confident\n"
            "  • 0.8-1.0: Reasonably sure\n"
            "  • 0.5-0.8: Re-check, refine or backtrack\n"
            "  • 0.0-0.5: Off track, stop"
        ),
    )

    @field_validator("confidence_score", mode="before")
    def _validate_confidence(cls, v):
        if v is None:
            return None
        try:
            if isinstance(v, int | float | Decimal | list | tuple):
                score = float(v)  # which refuses a list
            else:
                score = _first_number(str(v))
        except (TypeError, ValueError, ArithmeticError):
            return -1
        return round(score, 3) if 0 <= score <= 1 else -1  # NaN is not between them


class ActionRequestModel(BaseModel):
    """A single action request: function name and arguments to execute."""

    model_config = _FORM

    function: str | None = Field(
        None,
        title="Function",
        description=(
            "Name of the function to call from the provided `tool_schemas`. "
            "If no `tool_schemas` exist, set to None or leave blank. "
            "Never invent new function names outside what's given."
        ),
        examples=["multiply", "create_user"],
    )
    arguments: dict[str, Any] | None = Field(
        None,
        title="Arguments",
        description=(
            "Dictionary of arguments for the chosen function. "
            "Use only argument names/types defined in `tool_schemas`. "
            "Never introduce extra argument names."
        ),
    )

    @field_validator("arguments", mode="before")
    def validate_arguments(cls, value: Any) -> dict[str, Any]:
        """Coerce arguments to dict recursively; raises ValueError if impossible."""
        return to_dict(
            value,
            fuzzy_parse=True,
            recursive=True,
            recursive_python_only=False,
        )

    @field_validator("function", mode="before")
    def validate_function(cls, value: str) -> str:
        """Ensure function name is a valid non-empty string if provided."""
        from lionagi.libs.validate.common_field_validators import (
            validate_nullable_string_field,
        )

        return validate_nullable_string_field(cls, value, "function", False)


class ActionResponseModel(BaseModel):
    """A function's output after execution: function name, arguments, and result."""

    model_config = _FORM

    function: str = Field(default_factory=str, title="Function")
    arguments: dict[str, Any] = Field(default_factory=dict)
    output: Any = None


__all__ = (
    "ActionRequestModel",
    "ActionResponseModel",
    "Reason",
)
