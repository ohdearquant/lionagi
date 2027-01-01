# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import logging
import re
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator

from lionagi.ln import extract_json, to_dict, to_list
from lionagi.ln.types._sentinel import _says_nothing

logger = logging.getLogger(__name__)

# What each form a model fills in here takes: its own fields and no other.
_FORM = ConfigDict(
    populate_by_name=True,
    validate_assignment=True,
    extra="forbid",
    arbitrary_types_allowed=True,
    use_enum_values=True,
    validate_default=True,
)


class Instruct(BaseModel):
    """Model for defining instruction parameters and execution requirements."""

    model_config = _FORM

    instruction: str | None = Field(
        None,
        description=(
            "A clear, actionable task definition. Specify:\n"
            "1) The primary goal or objective\n"
            "2) Key success criteria or constraints\n"
            "\n"
            "Guidelines:\n"
            "- Start with a direct action verb (e.g., 'Analyze', 'Generate', 'Create')\n"
            "- Include scope, boundaries, or constraints\n"
            "- Provide success criteria if relevant\n"
            "- For complex tasks, break them into logical steps"
        ),
    )

    guidance: JsonValue | None = Field(
        None,
        description=(
            "Strategic direction and constraints for executing the task. "
            "Include:\n"
            "1) Preferred methods or frameworks\n"
            "2) Quality benchmarks (e.g., speed, clarity)\n"
            "3) Resource or environmental constraints\n"
            "4) Relevant compliance or standards\n"
            "Use None if no special guidance."
        ),
    )

    context: JsonValue | None = Field(
        None,
        description=(
            "Background information and current-state data needed for the task. "
            "Should be:\n"
            "1) Directly relevant\n"
            "2) Sufficient to perform the task\n"
            "3) Free of extraneous detail\n"
            "Include environment, prior outcomes, system states, or dependencies. "
            "Use None if no additional context is needed."
        ),
    )

    reason: bool | None = Field(
        None,
        description=(
            "Include a thoughtful explanation of decisions, trade-offs, "
            "and insights. Encourage deeper introspection on why certain "
            "choices were made, potential alternatives, and how confidence "
            "was shaped. If not needed, set to None."
        ),
    )
    actions: bool | None = Field(
        None,
        description=(
            "Controls execution mode. "
            "True: Execute specified actions. "
            "False: Analysis/recommendations only. "
            "None: Contextual execution."
        ),
    )

    action_strategy: Literal["sequential", "concurrent"] | None = Field(
        None,
        description="Action strategy to use for executing actions. Default "
        "is 'concurrent'. Only provide for if actions are enabled.",
    )

    @field_validator("instruction", "guidance", "context", mode="before")
    def _validate_instruction(cls, v):
        from lionagi.libs.validate.common_field_validators import (
            validate_nullable_jsonvalue_field,
        )

        return validate_nullable_jsonvalue_field(cls, v)

    @field_validator("reason", "actions", mode="before")
    def _validate_reason(cls, v):
        from lionagi.libs.validate.common_field_validators import validate_boolean_field

        return validate_boolean_field(cls, v)

    @field_validator("action_strategy", mode="before")
    def _validate_action_strategy(cls, v):
        if v not in ["batch", "sequential", "concurrent"]:
            return "concurrent"
        return v

    @classmethod
    def handle(
        cls,
        instruct: Instruct | dict | None = None,
        instruction: str | None = None,
        guidance: JsonValue | None = None,
        context: JsonValue | None = None,
        reason: bool | None = None,
    ):
        if isinstance(instruct, Instruct):
            instruct = instruct.model_dump()

        overrides = {
            "instruction": instruction,
            "guidance": guidance,
            "context": context,
            "reason": reason,
        }
        given = {k: v for k, v in overrides.items() if not _says_nothing(v, none=True, empty=True)}
        return cls.model_validate({**(instruct or {}), **given})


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

    @classmethod
    def create(cls, content: str):
        """Parse a string or JSON into ActionRequestModel instances; returns [] if nothing valid found."""

        def parse_action_request(content: str | dict) -> list[dict]:
            json_blocks = []

            if isinstance(content, BaseModel):
                json_blocks = [content.model_dump()]

            elif isinstance(content, str):
                json_blocks = extract_json(content, fuzzy_parse=True)
                if not json_blocks:
                    pattern2 = r"```python\s*(.*?)\s*```"
                    _d = re.findall(pattern2, content, re.DOTALL)
                    json_blocks = [extract_json(match, fuzzy_parse=True) for match in _d]
                    json_blocks = to_list(json_blocks, dropna=True)

                logger.debug("Parsed action request JSON blocks: %s", json_blocks)

            elif content and isinstance(content, dict):
                json_blocks = [content]

            if json_blocks and not isinstance(json_blocks, list):
                json_blocks = [json_blocks]

            out = []

            for i in json_blocks:
                j = {}
                if isinstance(i, dict):
                    if "function" in i and isinstance(i["function"], dict):
                        if "name" in i["function"]:
                            i["function"] = i["function"]["name"]
                    for k, v in i.items():
                        k = k.replace("action_", "").replace("recipient_", "").replace("s", "")
                        if k in ["name", "function", "recipient"]:
                            j["function"] = v
                        elif k in ["parameter", "argument", "arg", "param"]:
                            j["arguments"] = to_dict(
                                v,
                                str_type="json",
                                fuzzy_parse=True,
                                suppress=True,
                            )
                    if j and all(key in j for key in ["function", "arguments"]) and j["arguments"]:
                        out.append(j)

            return out

        try:
            ctx = parse_action_request(content)
            if ctx:
                return [cls.model_validate(i) for i in ctx]
            return []
        except Exception:
            return []


class ActionResponseModel(BaseModel):
    """A function's output after execution: function name, arguments, and result."""

    model_config = _FORM

    function: str = Field(default_factory=str, title="Function")
    arguments: dict[str, Any] = Field(default_factory=dict)
    output: Any = None


__all__ = (
    "ActionRequestModel",
    "ActionResponseModel",
    "Instruct",
    "Reason",
)
