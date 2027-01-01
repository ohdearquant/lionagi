# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""The record of one call of a tool, which `Tools.invoke` makes, runs and gives back."""

from collections.abc import Callable
from typing import Any, Self

from pydantic import (
    BaseModel,
    Field,
    PrivateAttr,
    field_serializer,
    field_validator,
    model_validator,
)

from lionagi.protocols.action.tool import ActionGovernanceDeniedError, Tool
from lionagi.protocols.generic.element import Element
from lionagi.protocols.generic.event import EventStatus, Execution

__all__ = ("FunctionCalling",)

ARGUMENTS_TOO_DEEP = "<arguments too deeply nested>"
"""Recorded in place of call arguments that are too deeply nested to serialize."""


class RevalidationDeniedError(ActionGovernanceDeniedError):
    """The arguments of a call did not validate against its tool's schema. A refusal, not an ordinary
    tool exception."""


class FunctionCalling(Element):
    """The record of one call of a tool: the tool, its arguments, and how the call went (`execution`).

    The arguments are checked against the tool when the record is made. `Tools.invoke` runs the call and
    fills in the execution; the record does not run itself.
    """

    # whether the actor has told of the call, which leaves nothing to tell of a refusal
    _told: bool = PrivateAttr(default=False)
    # gives or raises what the call came to, once the tool has ended
    _outcome: Callable[[], Any] | None = PrivateAttr(default=None)

    func_tool: Tool = Field(
        ...,
        description="Tool instance containing the function to be called",
        exclude=True,
    )

    arguments: dict[str, Any] | BaseModel = Field(
        ..., description="Dictionary of arguments to pass to the function"
    )

    execution: Execution = Field(default_factory=Execution)

    @field_validator("arguments", mode="before")
    def _validate_argument(cls, value):
        if isinstance(value, BaseModel):
            return value.model_dump(exclude_unset=True)
        return value

    @model_validator(mode="after")
    def _validate_strict_tool(self) -> Self:
        if self.func_tool.request_options:
            args: BaseModel = self.func_tool.request_options(**self.arguments)
            self.arguments = args.model_dump(exclude_unset=True)

        if self.func_tool.strict_func_call is True:
            parameters = self.func_tool.tool_schema["function"]["parameters"]
            self._match(self.func_tool.required_fields, set(parameters.get("properties", ())))

        else:
            self._match(self.func_tool.minimum_acceptable_fields)
        return self

    def _match(self, needed: set[str], known: set[str] | None = None) -> None:
        given = set(self.arguments)
        wrong = {"missing": needed - given, "unknown": () if known is None else given - known}
        said = [f"{how}: {', '.join(sorted(names))}" for how, names in wrong.items() if names]
        if said:
            raise ValueError(f"arguments must match the function schema; {'; '.join(said)}")

    @field_serializer("execution")
    def _serialize_execution(self, val: Execution) -> dict:
        return val.to_dict()

    @property
    def function(self) -> str:
        return self.func_tool.function

    @property
    def response(self) -> Any:
        return self.execution.response

    @property
    def status(self) -> EventStatus:
        return self.execution.status

    def to_dict(self, *args, **kw) -> dict[str, Any]:
        """Serialize to dict, adding function name and arguments.

        Arguments nested too deeply for the serializer (it refuses more
        than 254 levels, and a still deeper structure can exhaust the
        interpreter stack) are recorded as a value-free placeholder. If the
        serializer rejects a bytearray, record "<unserializable>" for the
        arguments. Other serialization errors propagate.
        """
        try:
            dict_ = super().to_dict(*args, **kw)
            arguments = self.arguments
        except (RecursionError, TypeError) as exc:
            if isinstance(exc, RecursionError) or (
                type(exc) is TypeError and exc.args == ("Recursion limit reached",)
            ):
                arguments = ARGUMENTS_TOO_DEEP
            elif type(exc) is TypeError and exc.args == (
                "Type is not JSON serializable: bytearray",
            ):
                arguments = "<unserializable>"
            else:
                raise
            # Errors outside the arguments still surface on this pass.
            without_arguments = self.model_copy(update={"arguments": {}})
            dict_ = super(FunctionCalling, without_arguments).to_dict(*args, **kw)
        dict_["function"] = self.function
        dict_["arguments"] = arguments
        return dict_
