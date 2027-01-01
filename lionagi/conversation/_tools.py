"""The tools of a Branch. They are kept by name, and the Branch's actor runs each call of one, so its
arguments are validated and its result is on the run of the operation it was made in (ADR-0159 D4)."""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import partial
from typing import TYPE_CHECKING, Any, Self

from pydantic import (
    BaseModel,
    Field,
    PrivateAttr,
    ValidationError,
    field_serializer,
    field_validator,
    model_validator,
)

from lionagi.protocols.action.tool import ActionGovernanceDeniedError, Tool
from lionagi.protocols.generic.element import Element
from lionagi.protocols.generic.event import EventStatus, Execution
from lionagi.protocols.messages.action_request import ActionRequest

if TYPE_CHECKING:
    from lionagi.runtime import Result
    from lionagi.runtime.actor import Context, Run

    from .branch import Branch

__all__ = ("FunctionCalling", "Tools")

logger = logging.getLogger(__name__)

# Bundle changes without a settings revision are rechecked at most once per minute.
_PLUGIN_SHADOW_CACHE_SECONDS = 60.0
ARGUMENTS_TOO_DEEP = "<arguments too deeply nested>"
"""Recorded in place of call arguments that are too deeply nested to serialize."""


def _plugin_shadow_cache_now() -> float:
    return time.monotonic()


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


class Tools:
    """The tools of one Branch, by name. A name it does not have is looked for among the tools of the
    plugins that are on (ADR-0088 D3)."""

    def __init__(self, branch: Branch) -> None:
        self._branch = branch
        self.registry: dict[str, Tool] = {}
        self._commands: dict[str, _Command] = {}
        self._plugin_shadow_warned: set[tuple[str, str]] = set()
        # Keyed by (PluginRegistry.snapshot_generation(), tool name). Each value also carries the user-settings
        # revision and a short deadline: enable and trust writes invalidate it at once, bundle edits within a minute.
        # The tool registered here is the one that runs throughout.
        self._plugin_shadow_resolution_cache: dict[
            tuple[int, str], tuple[tuple[Any, ...] | None, float, Any]
        ] = {}

    def __contains__(self, tool: Any) -> bool:
        if isinstance(tool, Tool):
            return tool.function in self.registry
        if isinstance(tool, str):
            return tool in self.registry
        if callable(tool):
            return tool.__name__ in self.registry
        return False

    def register_tool(self, tool: Any, update: bool = False) -> None:
        """Adds a tool. A name that is taken is refused unless `update` is true."""
        command = _command(tool)  # a tool that could not be called is refused here
        name = command.tool.function
        if not update and name in self.registry:
            raise ValueError(f"Tool {name} is already registered.")
        self.registry[name] = command.tool
        self._commands[name] = command

    def command(self, tool: Tool) -> _Command:
        command = self._commands.get(tool.function)
        if command is None or command.tool is not tool:  # a plugin's, made for this call
            command = _command(tool)
        return command

    def match_tool(self, action_request: Any) -> FunctionCalling:
        """The call of the tool the request names, with its arguments, not yet run."""
        if not isinstance(action_request, ActionRequest | BaseModel | dict):
            raise TypeError(f"Unsupported type {type(action_request)}")
        if isinstance(action_request, dict):
            func, args = action_request["function"], action_request["arguments"]
        else:
            func, args = action_request.function, action_request.arguments
        tool = self.registry.get(func, None)
        if isinstance(tool, Tool):
            self._warn_if_plugin_tool_shadowed(func)
        else:
            tool = self._resolve_plugin_tool(func)
        if not isinstance(tool, Tool):
            raise ValueError(f"Function {func} is not registered.")
        return FunctionCalling(func_tool=tool, arguments=args)

    def _warn_if_plugin_tool_shadowed(self, name: str) -> None:
        """Log a named diagnostic (once per plugin+tool identity) when an active
        plugin also declares *name* already in this registry. A collision is only
        logged; the ``SettingsError`` of the settings file it reads is raised, so the tool call that
        asked ends with it. See docs/internals/core.md for the resolution
        caching and generation-invalidation contract."""
        from lionagi.plugins._user_settings import user_settings_revision
        from lionagi.plugins.registry import PluginRegistry, PluginToolCollisionError

        if all(record.manifest is None for record in PluginRegistry.list_plugins()):
            return  # nothing declares a tool, so the settings are not asked
        cache_key = (PluginRegistry.snapshot_generation(), name)
        settings_revision = user_settings_revision()
        now = _plugin_shadow_cache_now()
        cached = self._plugin_shadow_resolution_cache.get(cache_key)
        if cached is not None and cached[0] == settings_revision and now < cached[1]:
            resolved = cached[2]
        else:
            try:
                resolved = PluginRegistry.resolve_tool_target(name)
            except PluginToolCollisionError:
                resolved = None
            self._plugin_shadow_resolution_cache[cache_key] = (
                settings_revision,
                now + _PLUGIN_SHADOW_CACHE_SECONDS,
                resolved,
            )
        if resolved is None:
            return
        warn_key = (resolved.plugin_name, name)
        if warn_key in self._plugin_shadow_warned:
            return
        self._plugin_shadow_warned.add(warn_key)
        logger.warning(
            "plugin %r declares tool %r, which is already registered; "
            "the registered tool wins and this plugin declaration is "
            "rejected (ADR-0088 D6)",
            resolved.plugin_name,
            name,
        )

    def _resolve_plugin_tool(self, name: str) -> Tool | None:
        """ADR-0088 D3: on a registry miss, resolve *name* against the plugin
        registry (fresh trust check each call). See docs/internals/core.md."""
        from lionagi.libs.schema.function_to_schema import function_to_schema
        from lionagi.plugins.registry import PluginRegistry

        resolved = PluginRegistry.resolve_tool_target(name)
        if resolved is None:
            return None

        callable_ = PluginRegistry.activate_target(resolved.plugin_name, resolved.target)
        # The manifest's declared tool `name` (what the caller/model asked
        # for) is independent of the underlying callable's own `__name__` —
        # the schema advertised for this Tool must reflect the requested
        # name, not whatever the plugin author called the Python function.
        schema = function_to_schema(callable_)
        schema["function"]["name"] = name
        return Tool(func_callable=callable_, tool_schema=schema)

    async def invoke(self, func_call: Any) -> FunctionCalling:
        """Runs the call the request names and gives back its record. Whatever the tool does, the record
        ends: a failure is its error, with the status FAILED, and only a cancellation is raised. The actor
        tells of each call it is given; one that ends before that is told of here.

        A record `match_tool` made earlier runs with the tool it was matched to, whatever the registry
        holds by then, and runs once: a record that has run is given back as it is."""
        if isinstance(func_call, FunctionCalling):
            if func_call.status != EventStatus.PENDING:
                return func_call
            calling = func_call
        else:
            try:
                calling = self.match_tool(func_call)
            except Exception as e:
                read = func_call.get if isinstance(func_call, dict) else partial(getattr, func_call)
                reason = "invalid" if isinstance(e, ValidationError | TypeError) else "unknown"
                self.not_made(read("function", None), read("arguments", None), reason)
                raise
        execution = calling.execution
        execution.status = EventStatus.PROCESSING
        start = time.monotonic()
        error: Any = None
        try:
            execution.response = await self._ended(calling)
            execution.status = EventStatus.COMPLETED
        except Exception as e:
            execution.status = EventStatus.FAILED
            execution.add_error(e)
            error = execution.error
        except BaseException as e:
            execution.add_error(e)
            execution.status = EventStatus.CANCELLED
            error = e
            raise
        finally:
            execution.duration = time.monotonic() - start
            if error is not None and not calling._told:
                self.not_made(calling.function, calling.arguments, _why(error))
        return calling

    @property
    def schema_list(self) -> list[dict[str, Any]]:
        return [tool.tool_schema for tool in self.registry.values()]

    def get_tool_schema(
        self,
        tools: Any = False,
        auto_register: bool = True,
        update: bool = False,
    ) -> dict:
        if isinstance(tools, list | tuple) and len(tools) == 1:
            tools = tools[0]
        if isinstance(tools, bool):
            if tools is True:
                return {"tools": self.schema_list}
            return []
        else:
            schemas = self._get_tool_schema(tools, auto_register=auto_register, update=update)
            return {"tools": schemas}

    def _get_tool_schema(self, tool: Any, auto_register: bool = True, update: bool = False) -> Any:
        if _is_handler(tool):
            made = _command(tool)
            if made.tool.function not in self.registry and auto_register:
                self.register_tool(tool, update=update)
            tool = made.tool.function
        if isinstance(tool, dict):
            return tool
        if isinstance(tool, Tool | str):
            name = tool.function if isinstance(tool, Tool) else tool
            if name in self.registry:
                return self.registry[name].tool_schema
            raise ValueError(f"Tool {name} is not registered.")
        if isinstance(tool, list):
            return [self._get_tool_schema(t, auto_register=auto_register) for t in tool]
        if callable(tool):
            name = tool.__name__
            if name not in self.registry:
                if not auto_register:
                    raise ValueError(f"Tool {name} is not registered.")
                self.register_tool(tool, update=update)
            return self.registry[name].tool_schema
        raise TypeError(f"Unsupported type {type(tool)}")

    def not_made(self, name: Any, arguments: Any, reason: str) -> None:
        """Tells of a call that went to no tool, as the runtime tells of one it refuses. It has no run."""
        name = name if isinstance(name, str) else ""
        call = {"run": None, "alias": name.lstrip("_") or "call", "name": name}
        args = arguments if isinstance(arguments, dict) else {}
        bus = self._branch.actor.bus
        bus.emit("command.requested", **call, args=args)
        bus.emit("command.settled", **call, ok=False, reason=reason, execution="not executed")

    async def _ended(self, calling: FunctionCalling) -> Any:
        """As `_call`, also when it is cancelled once the tool has ended: what the tool came to is not lost, and the
        cancel is raised at the next wait."""
        try:
            return await self._call(calling)
        except asyncio.CancelledError as e:
            if calling._outcome is None or (task := asyncio.current_task()) is None:
                raise
            task.uncancel()  # the one that came, and no second
            task.cancel(*e.args)
            return calling._outcome()

    async def _call(self, calling: FunctionCalling) -> Any:
        """What the tool returned. What it raised, or why it was not run, is raised as 1.x raises it."""
        from ._operation import operation
        from ._turns import requested

        branch = self._branch
        return await operation(
            branch, "act", requested(calling), lambda: self._run(branch, calling)
        )

    async def _run(self, branch: Branch, calling: FunctionCalling) -> Any:
        from lionagi.runtime.actor import Handle, Handler, captured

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

        def outcome() -> Any:
            if _untouched(run, result):  # the tool's own object or exception: the run holds a copy
                if raised:
                    raise raised[0]
                if returned:
                    return returned[0]
            if result.ok:
                return captured(result.value)
            if result.reason == "invalid":
                raise RevalidationDeniedError(result.error)
            if result.reason in ("refused", "privilege"):
                raise ActionGovernanceDeniedError(result.error)
            raise RuntimeError(result.error)

        calling._outcome = outcome
        # a call that acted on the world is a row before anything else is done
        await actor.store.flush(run)
        return outcome()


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
