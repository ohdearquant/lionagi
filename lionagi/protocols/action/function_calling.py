# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from collections.abc import Awaitable, Callable
from typing import Any

from pydantic import (
    AliasChoices,
    AliasPath,
    BaseModel,
    Field,
    PrivateAttr,
    field_validator,
    model_validator,
)
from typing_extensions import Self

from lionagi.ln.concurrency import is_coro_func

from ..generic.event import Event
from .tool import Tool
from .tool_hooks import ActionGovernanceDeniedError

ARGUMENTS_TOO_DEEP = "<arguments too deeply nested>"
"""Recorded in place of call arguments that are too deeply nested to serialize."""


_FinalCheck = Callable[[Callable, dict], Awaitable[dict | None]]


class _SessionGateDeniedError(ActionGovernanceDeniedError):
    """The Session refused the final bound tool call."""


class RevalidationDeniedError(ActionGovernanceDeniedError):
    """Raised when rewritten tool arguments fail schema revalidation after a
    hook or preprocessor rewrite. A governance denial, not an ordinary tool
    exception -- distinct from a tool body raising ``PermissionError`` for
    its own business reasons.
    """


def _add_alias_keys(alias: Any, keys: set[str]) -> None:
    """Add the input key(s) an alias makes reachable to `keys`.

    Handles a plain string alias, an `AliasPath` (whose reachable input
    key is its top-level root -- `AliasPath("payload", "value")` accepts
    input under the top-level key "payload"), and an `AliasChoices`
    whose `.choices` may themselves contain any mix of strings and
    nested `AliasPath` entries.
    """
    if isinstance(alias, str):
        keys.add(alias)
    elif isinstance(alias, AliasPath):
        if alias.path and isinstance(alias.path[0], str):
            keys.add(alias.path[0])
    elif isinstance(alias, AliasChoices):
        for choice in alias.choices:
            _add_alias_keys(choice, keys)


class FunctionCalling(Event):
    """Executes a Tool's callable asynchronously with optional pre/postprocessing."""

    _final_check: _FinalCheck | None = PrivateAttr(default=None)
    # what runs the call in place of this class, where the tool's manager has its own way to
    _runner: Callable[[Any], Awaitable[Any]] | None = PrivateAttr(default=None)

    func_tool: Tool = Field(
        ...,
        description="Tool instance containing the function to be called",
        exclude=True,
    )

    arguments: dict[str, Any] | BaseModel = Field(
        ..., description="Dictionary of arguments to pass to the function"
    )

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
            if not set(self.arguments.keys()) == self.func_tool.required_fields:
                raise ValueError("arguments must match the function schema")

        else:
            if not self.func_tool.minimum_acceptable_fields.issubset(set(self.arguments.keys())):
                raise ValueError("arguments must match the function schema")
        return self

    @property
    def function(self):
        return self.func_tool.function

    async def _invoke(self) -> Any:
        """Execute the tool callable with pre/postprocessors; called by Event.invoke()."""
        if self._runner is not None:
            return await self._runner(self)

        if self.func_tool.preprocessor:
            if is_coro_func(self.func_tool.preprocessor):
                self.arguments = await self.func_tool.preprocessor(
                    self.arguments, **self.func_tool.preprocessor_kwargs
                )
            else:
                self.arguments = self.func_tool.preprocessor(
                    self.arguments, **self.func_tool.preprocessor_kwargs
                )

        # Re-validate after any pre-stage rewrite so it can never bypass the
        # declared schema; keys outside the schema are carried through
        # untouched rather than silently dropped. See
        # docs/internals/core.md#functioncalling-schema-revalidation for why
        # "outside the schema" is judged against declared input names, not
        # the serialized dump.
        if self.func_tool.request_options:
            try:
                validated = self.func_tool.request_options(**self.arguments)
            except Exception as e:
                raise RevalidationDeniedError(
                    f"rewritten arguments failed validation for {self.func_tool.function!r}: {e}"
                ) from e
            validated_args = validated.model_dump(exclude_unset=True)
            declared_keys: set[str] = set()
            for field_name, field_info in self.func_tool.request_options.model_fields.items():
                declared_keys.add(field_name)
                if isinstance(field_info.alias, str):
                    declared_keys.add(field_info.alias)
                # AliasPath (direct or nested inside AliasChoices) still
                # makes its top-level root key a declared input -- e.g.
                # `AliasPath("payload", "value")` accepts input under
                # "payload", not just via its own `.choices` string
                # members.
                _add_alias_keys(field_info.validation_alias, declared_keys)
            extra_args = {k: v for k, v in self.arguments.items() if k not in declared_keys}
            self.arguments = {**validated_args, **extra_args}

        target = self.func_tool.func_callable
        if self._final_check is not None:
            approved = await self._final_check(target, self.arguments)
            if approved is None:
                raise _SessionGateDeniedError("denied by governance gate")
            self.arguments = approved

        if is_coro_func(target):
            response = await target(**self.arguments)
        else:
            response = target(**self.arguments)

        if self.func_tool.postprocessor:
            if is_coro_func(self.func_tool.postprocessor):
                response = await self.func_tool.postprocessor(
                    response, **self.func_tool.postprocessor_kwargs
                )
            else:
                response = self.func_tool.postprocessor(
                    response, **self.func_tool.postprocessor_kwargs
                )
        return response

    def to_dict(self, *args, **kw) -> dict[str, Any]:
        """Serialize to dict, adding function name and arguments.

        Arguments nested too deeply for the serializer (orjson refuses more
        than 255 levels, and a still deeper structure can exhaust the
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
