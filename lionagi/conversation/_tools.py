"""The tools of a Branch. 1.x's manager keeps them, and the Branch's actor runs each call of one, so its
arguments are validated and its result is on the run of the operation it was made in (ADR-0159 D4)."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import partial
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ValidationError

from lionagi.protocols.action.function_calling import FunctionCalling, RevalidationDeniedError
from lionagi.protocols.action.manager import ActionManager
from lionagi.protocols.action.tool import Tool
from lionagi.protocols.action.tool_hooks import ActionGovernanceDeniedError

if TYPE_CHECKING:
    from lionagi.runtime.actor import Context, Run
    from lionagi.runtime.record import Result

    from .branch import Branch

__all__ = ("Tools",)

# (the arguments, the request they were read from, the context) to the result
_Run = Callable[[dict[str, Any], BaseModel, "Context"], Any]


@dataclass(frozen=True, slots=True)
class _Command:
    """A tool as the actor runs it: what its arguments are validated against, how the function is given them,
    and the function."""

    tool: Tool
    spec: type[BaseModel]
    arguments: Callable[[BaseModel], dict[str, Any]]
    run: _Run
    requires: frozenset[str] = frozenset()
    effect: str = "write"  # what orders it among the calls of one turn (ADR-0152 C6)


class Tools(ActionManager):
    """The tools of one Branch."""

    def __init__(self, branch: Branch) -> None:
        super().__init__()
        self._branch = branch
        self._commands: dict[str, _Command] = {}

    def register_tool(self, tool: Any, update: bool = False) -> None:
        command = _command(tool)  # a tool that could not be called is refused here
        super().register_tool(command.tool, update=update)
        self._commands[command.tool.function] = command

    def _get_tool_schema(self, tool: Any, auto_register: bool = True, update: bool = False) -> Any:
        if _is_handler(tool):
            made = _command(tool)
            if made.tool.function not in self.registry and auto_register:
                self.register_tool(tool, update=update)
            tool = made.tool.function
        return super()._get_tool_schema(tool, auto_register=auto_register, update=update)

    def command(self, tool: Tool) -> _Command:
        command = self._commands.get(tool.function)
        if command is None or command.tool is not tool:  # a plugin's, made for this call
            command = _command(tool)
        return command

    def match_tool(self, action_request: Any) -> FunctionCalling:
        calling = super().match_tool(action_request)
        calling._runner = self._call
        return calling

    async def invoke(self, func_call: Any) -> FunctionCalling:
        """The actor tells of each call it is given. One that ends before that is told of here."""
        try:
            calling = self.match_tool(func_call)
        except Exception as e:
            read = func_call.get if isinstance(func_call, dict) else partial(getattr, func_call)
            reason = "invalid" if isinstance(e, ValidationError | TypeError) else "unknown"
            self.not_made(read("function", None), read("arguments", None), reason)
            raise
        error: Any = None
        try:
            await self._make(calling)
            error = calling.execution.error
        except BaseException as e:
            error = e
            raise
        finally:
            if error is not None and not calling._told:
                self.not_made(calling.function, calling.arguments, _why(error))
        return calling

    def not_made(self, name: Any, arguments: Any, reason: str) -> None:
        """Tells of a call that went to no tool, as the runtime tells of one it refuses. It has no run."""
        name = name if isinstance(name, str) else ""
        call = {"run": None, "alias": name.lstrip("_") or "call", "name": name}
        args = arguments if isinstance(arguments, dict) else {}
        bus = self._branch.actor.bus
        bus.emit("command.requested", **call, args=args)
        bus.emit("command.settled", **call, ok=False, reason=reason, execution="not executed")

    async def _call(self, calling: FunctionCalling) -> Any:
        """What the tool returned. What it raised, or why it was not run, is raised as 1.x raises it."""
        from ._operation import operation
        from ._turns import requested

        branch = self._branch
        return await operation(
            branch, "act", requested(calling), lambda: self._run(branch, calling)
        )

    async def _run(self, branch: Branch, calling: FunctionCalling) -> Any:
        from lionagi.runtime.actor import Handle, Handler

        from ._chat import actor_of, inside

        tool = calling.func_tool
        command = self.command(tool)
        returned: list[Any] = []
        raised: list[Exception] = []

        async def act(request: BaseModel, context: Context) -> Any:
            try:
                value = command.run(command.arguments(request), request, context)
                value = await value if inspect.isawaitable(value) else value
                # what a Handle stands for is the result, once it is there
                if not isinstance(value, Handle):
                    returned.append(value)
                return value
            except Exception as e:
                raised.append(e)
                raise

        actor = actor_of(branch)
        run = inside(branch).work
        calling._told = True
        result = await actor.call(
            run,
            tool.function,
            calling.arguments,
            alias=tool.function.lstrip("_") or "call",
            handler=Handler(command.spec, act, command.requires),
        )
        # a call that acted on the world is a row before anything else is done
        await actor.store.flush(run)
        if _untouched(run, result):  # the tool's own object or exception: the run holds a copy
            if raised:
                raise raised[0]
            if returned:
                return returned[0]
        if result.ok:
            return result.value
        if result.reason == "invalid":
            raise RevalidationDeniedError(result.error)
        if result.reason in ("refused", "privilege"):
            raise ActionGovernanceDeniedError(result.error)
        raise RuntimeError(result.error)


def _why(error: Any) -> str:
    if isinstance(error, ActionGovernanceDeniedError):
        return "refused"
    return "cancelled" if isinstance(error, asyncio.CancelledError) else "failed"


def _untouched(run: Run, result: Result) -> bool:
    """Whether no hook after the call put another result in the place of the tool's."""
    for entry in reversed(run.record.entries):
        if entry.content is result:
            first = entry.meta.get("returned", {})
            return all(first.get(k, first) is v for k, v in vars(result).items())
    return False


def _is_handler(tool: Any) -> bool:
    """A `Handler` of the runtime, or an object an actor would register as one."""
    spec = getattr(tool, "spec", None)
    return not isinstance(tool, Tool) and isinstance(spec, type) and issubclass(spec, BaseModel)


def _command(given: Any) -> _Command:
    if _is_handler(given):
        return _of_handler(given)
    if isinstance(given, dict):
        raise TypeError(
            "a tool of an MCP server is registered as load_mcp_tools returns it, not as a configuration"
        )
    if isinstance(given, Tool) and (made := getattr(given.func_callable, "_command", None)):
        return replace(made, tool=given)  # a handler's, taken from another Branch
    if not isinstance(given, Tool) and not callable(given):
        raise TypeError(
            f"a tool is a function, a pydantic model, a Tool or a Handler, not {given!r}"
        )
    tool = given if isinstance(given, Tool) else Tool(func_callable=given)
    function: Any = tool.func_callable
    if tool.request_options is not None:
        # given what 1.x gives it: the fields that were set, dumped
        return _Command(tool, tool.request_options, _dumped, lambda given, *_: function(**given))
    if isinstance(function, type) and issubclass(function, BaseModel):
        return _Command(tool, function, _set, lambda _, request, __: request)
    from lionagi.handlers import function_handler

    # the name is said to nobody: a call names the tool
    spec = function_handler(function, name="arguments").spec
    return _Command(tool, spec, _set, lambda given, *_: function(**given))


def _of_handler(handler: Any) -> _Command:
    from lionagi.runtime.spec import spec_name

    spec, run = handler.spec, getattr(handler, "fn", handler)

    def shown(**kwargs: Any) -> None:
        """Its name, description and parameters are what a model is told; `run` is what runs."""

    shown.__name__, shown.__doc__ = spec_name(spec), spec.__doc__
    command = _Command(
        Tool(func_callable=shown, request_options=spec),
        spec,
        _set,
        lambda _, request, context: run(request, context),
        frozenset(getattr(handler, "requires", ())),
        getattr(handler, "effect", "write"),
    )
    shown._command = command  # type: ignore[attr-defined]
    return command


def _set(request: BaseModel) -> dict[str, Any]:
    """The validated arguments that were given. One left out is the function's own default."""
    given = request.model_fields_set
    return {name: getattr(request, name) for name in type(request).model_fields if name in given}


def _dumped(request: BaseModel) -> dict[str, Any]:
    return request.model_dump(exclude_unset=True)
