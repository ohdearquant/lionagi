# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""A function as a tool of a Branch, and an object that gives one."""

from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING, Any, Literal, Self, TypeAlias

from pydantic import BaseModel, Field, PrivateAttr, model_validator

from .element import Element

if TYPE_CHECKING:
    from lionagi.runtime.actor import Handler

__all__ = (
    "ActionGovernanceDeniedError",
    "FuncTool",
    "FuncToolRef",
    "LionTool",
    "Tool",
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
        exclude=True,
    )

    _spec: type[BaseModel] | None = PrivateAttr(default=None)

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
                self.func_callable, request_options=self.request_options, _spec=self.spec
            )
        function = self.tool_schema.get("function")
        name = function.get("name") if isinstance(function, dict) else None
        if not (isinstance(name, str) and name):
            raise ValueError(
                'tool_schema names its function: {"function": {"name": ..., "parameters": ...}}'
            )
        return self

    @property
    def spec(self) -> type[BaseModel]:
        """The pydantic model a call's arguments are checked against, made once: `request_options`, the function
        when it is a pydantic class, or a model of its signature."""
        if self._spec is None:
            function = self.func_callable
            if self.request_options is not None:
                self._spec = self.request_options
            elif isinstance(function, type) and issubclass(function, BaseModel):
                self._spec = function
            else:
                from lionagi.handlers import function_handler

                # the name is said to nobody: a call names the tool
                self._spec = function_handler(function, name="arguments").spec
        return self._spec

    @property
    def function(self) -> str:
        """Return the function name from the auto-generated schema."""
        return self.tool_schema["function"]["name"]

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

ToolRef: TypeAlias = (
    "FuncToolRef | LionTool | Handler | Iterable[FuncToolRef | LionTool | Handler] | bool"
)
"""One or more tool references, or a bool (True=all, False=none)."""


class LionTool(ABC):
    """An object that gives a tool. A Branch takes it, or its class, where it takes a tool."""

    @abstractmethod
    def to_tool(self) -> Tool:
        pass
