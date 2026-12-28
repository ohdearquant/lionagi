# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0


import inspect
from collections.abc import Callable
from typing import Any, Literal, TypeAlias

from pydantic import Field, model_validator
from typing_extensions import Self

from lionagi.protocols.generic.element import Element

__all__ = (
    "ActionGovernanceDeniedError",
    "Tool",
    "FuncTool",
    "FuncToolRef",
    "ToolRef",
)


_REMOVED = {
    "mcp_config": "load_mcp_tools returns the tools of a server",
    "mcp_capability": "load_mcp_tools returns the tools of a server",
    **dict.fromkeys(
        ("preprocessor", "preprocessor_kwargs", "postprocessor", "postprocessor_kwargs"),
        "put what it does in the function",
    ),
}


class ActionGovernanceDeniedError(PermissionError):
    """A tool call that was refused before the tool ran: by `before` of a Session or a Branch, for a
    privilege the Branch lacks, or because its arguments did not validate. A `PermissionError` that a
    tool's own body raises is not one."""


class Tool(Element):
    """Wraps a callable; auto-generates tool_schema from the function signature."""

    func_callable: Callable[..., Any] = Field(
        ...,
        description="The callable function to be wrapped by the tool",
        exclude=True,
    )

    tool_schema: dict[str, Any] | None = Field(
        default=None,
        description="Schema describing the function's parameters and structure",
    )

    request_options: type | None = Field(
        default=None,
        description="Optional Pydantic model for validating the function's input",
    )

    strict_func_call: bool = Field(
        default=False,
        description="Whether to enforce strict validation of function parameters",
    )

    @model_validator(mode="before")
    def _validate_callable_config(cls, data):
        for name in _REMOVED:
            if data.get(name):
                raise TypeError(f"Tool() no longer accepts {name!r}: {_REMOVED[name]}")
        from lionagi.libs.validate.common_field_validators import validate_callable

        validate_callable(cls, data.get("func_callable"), undefind_able=False, check_name=True)
        return data

    @model_validator(mode="after")
    def _validate_tool_schema(self) -> Self:
        if self.tool_schema is None:
            from lionagi.libs.schema.function_to_schema import function_to_schema

            self.tool_schema = function_to_schema(
                self.func_callable, request_options=self.request_options
            )

        return self

    @property
    def function(self) -> str:
        """Return the function name from the auto-generated schema."""
        return self.tool_schema["function"]["name"]

    @property
    def required_fields(self) -> set[str]:
        """Return the set of required parameter names from the schema."""
        return set(self.tool_schema["function"]["parameters"]["required"])

    @property
    def minimum_acceptable_fields(self) -> set[str]:
        """Return parameters with no defaults, excluding *args/**kwargs."""
        try:
            a = {
                k
                for k, v in inspect.signature(self.func_callable).parameters.items()
                if v.default == inspect.Parameter.empty
                and v.kind not in (v.VAR_POSITIONAL, v.VAR_KEYWORD)
            }
            for i in ("kw", "kwargs", "args"):
                if i in a:
                    a.remove(i)
            return a
        except Exception:
            return set()

    @classmethod
    def from_dict(cls, data: dict[str, Any]):
        """This is not implemented, as Tools are not typically created from arbitrary dicts."""
        raise NotImplementedError("`Tool.from_dict` is not supported.")

    def to_dict(self, mode: Literal["python", "json", "db"] = "python", **kw) -> dict[str, Any]:
        """Serialize to dict including the function name; callables are excluded."""
        dict_ = super().to_dict(mode=mode, **kw)
        dict_["function"] = self.function
        return dict_


FuncTool: TypeAlias = Tool | Callable[..., Any]
"""Tool instance or raw callable."""

FuncToolRef: TypeAlias = FuncTool | str
"""FuncTool or function name string."""

ToolRef: TypeAlias = FuncToolRef | list[FuncToolRef] | bool
"""One or more tool references, or a bool (True=all, False=none)."""
