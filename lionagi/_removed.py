# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""What lionagi 2.0.0 takes away, and the warning each use of it gets in 1.x (ADR-0158 D9, ADR-0159 D8).

`REMOVED` is the whole list: a key, what goes, and what to use instead. `warn_removed` says one of them at the
line of the program that uses it. A use by lionagi itself or by lionhub, which ships with 1.x, is not said: it is
not the program's to change. The checks below find the uses that take more than one line to find. They run only
when a program made the call. This module goes with the 1.x implementation.
"""

from __future__ import annotations

import functools
import inspect
import sys
import typing
import warnings
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from types import FrameType, ModuleType, SimpleNamespace
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID
from weakref import WeakKeyDictionary

from ._deprecation import REMOVAL_RELEASE
from ._moved import MOVED

__all__ = (
    "LEFT",
    "MANAGER_METHODS",
    "REMOVED",
    "OldAttribute",
    "check_call",
    "check_in",
    "check_loop",
    "check_logs",
    "check_model",
    "check_observed",
    "check_saved_model",
    "check_tool",
    "check_tool_call",
    "listening",
    "module_leaves",
    "unwarned",
    "warn_removed",
    "warn_removed_name",
)

_FUNCTION = "in 2.0.0 a chat_model may be a function from messages to a reply"
_STAYS = "lionagi 1.x keeps it"
_BUS = "attach a HookBus to the Branch with attach_hook_bus"
_COLLECTION = "keep the items in a dict by id, or in a list or a tuple"
_IDS = "keep the ids in a list"
_EXCHANGE = (
    "give one Branch's answer to another as the context of its next call, or as an edge of a flow"
)

REMOVED: dict[str, tuple[str, str]] = {
    # ADR-0158 D9
    "imodel-call": ("iModel.{name}", "ask the model through a Branch, as Branch.chat does"),
    "imodel-limits": (
        "{names} of iModel",
        "bound the calls with concurrency_limit; 2.0.0 also waits as a provider's limits ask",
    ),
    "imodel-hooks": ("{names} of iModel", _BUS),
    "imodel-chunks": ("{names} of iModel", "read the messages Branch.run yields"),
    "imodel-endpoint": (
        "{name}",
        f"name the provider and the model; for a provider lionagi does not know, {_FUNCTION}",
    ),
    "imodel-catalog": (
        "provider_catalog=",
        f"leave it out for a provider lionagi knows; for any other, {_FUNCTION}",
    ),
    "imodel-web": (
        "{provider} as an iModel",
        f"2.0.0 searches and reads pages with the tools of lionagi.handlers; {_STAYS}",
    ),
    "imodel-media": ("the {endpoint} endpoint of {provider}", f"2.0.0 only chats; {_STAYS}"),
    "imodel-agents": ("{provider} as an iModel", f"use claude_code or codex; {_STAYS}"),
    "branch-acts": ("Branch.acts", "use Branch.tools and Branch.register_tools"),
    "action-manager": ("ActionManager", "register tools on a Branch with register_tools"),
    "branch-connect": (
        "Branch.connect",
        "register a function that makes the request with Branch.register_tools",
    ),
    "imodel-base-url": (
        "base_url= of {provider} at another server",
        "for a gateway that speaks the OpenAI chat protocol, name another provider and pass "
        f"openai_compatible=True; for any other server, {_STAYS}",
    ),
    "imodel-connection": (
        "{names} of iModel",
        f"2.0.0 makes the connection itself; {_FUNCTION}, which makes its own requests",
    ),
    "cache-control": (
        "cache_control=True, which keeps a reply and gives it again",
        "keep replies in the program; a provider's own prompt cache is used as before",
    ),
    "share-session": (
        "iModel.copy(share_session=True)",
        "leave it out; 2.0.0 gives an agent the whole conversation at each call",
    ),
    "token-usage": (
        "include_token_usage_to_model=True",
        "leave it out; it changes the request at every call, so a provider's prompt cache never applies",
    ),
    "api-log": (
        "the request a Log of a model call holds",
        "read what was asked and answered from Branch.messages",
    ),
    # ADR-0158 Amendment 1
    "imodel-provider": (
        "{provider} as a provider of iModel",
        f"{_FUNCTION}, and base_url= with openai_compatible=True names a server that speaks the OpenAI "
        "chat protocol",
    ),
    "imodel-attribute": (
        "iModel.{name} as 1.x has it",
        "iModel.model_name, is_cli and provider_metadata stay",
    ),
    "imodel-to-dict": ("{names} of iModel.to_dict", "call it without arguments"),
    "imodel-retries": (
        "{names} of iModel",
        "say how often a call is tried again with max_retries=",
    ),
    "imodel-path": (
        "a path other than chat at a server given by base_url=",
        f"2.0.0 asks such a server at its chat/completions; for another path, {_FUNCTION}",
    ),
    "imodel-address": (
        "a base_url= with a query, a fragment or a user, or of another machine over plain http",
        "give an https address, or forward a port of this machine to that one",
    ),
    "imodel-fallback": (
        "reaching {provider}, a provider it does not know, by base_url= alone",
        "pass openai_compatible=True as well",
    ),
    "imodel-unnamed": (
        "an iModel of {provider} that names no model",
        "pass model= when it is made",
    ),
    "account-routing": (
        "ANTHROPIC_ACCOUNTS, which spreads calls over accounts with monthly budgets",
        "unset it and give the model one account's key as api_key=; lionagi 1.x keeps it",
    ),
    "agent-option": (
        "{names} of {provider}",
        "2.0.0 gives the agent the tools of the Branch and takes model, effort, timeout and env; "
        "lionagi 1.x keeps the rest",
    ),
    "agent-setting": (
        "{names} of {provider}",
        "the agent signs in and finds its server by itself; give it a key or an address in env=",
    ),
    "context-window": ("{names}", "give the model max_input_tokens= and read Branch.token_budget"),
    # ADR-0159 D8
    "run-own-tools": (
        "messages for the tools a command-line agent has of its own",
        "register the tools on the Branch, which 2.0.0 offers to the agent",
    ),
    "run-files": (
        "{names} of Branch.{operation}",
        "2.0.0 keeps every run in the Branch's store, which Branch(store=...) puts on disk",
    ),
    "run-timeouts": ("{names}", "bound a call with the model's timeout="),
    "hook-chunk": ("HookPoint.API_STREAM_CHUNK", "read the messages Branch.run yields"),
    "tool-signature": (
        "tools such as {function}, which {why}",
        "name each parameter, or use Tool(request_options=...) with a pydantic model",
    ),
    "tool-arguments": (
        "calls such as this one of {function}, whose annotations refuse the {names} it was given",
        "annotate the parameter with what it takes, or with Any",
    ),
    "tool-not-offered": (
        "calls of a tool the model was not offered, here {function}",
        "name it in tools=, or leave tools= out to offer all the Branch has",
    ),
    "tool-processors": ("{names} of Tool", "do it in the function"),
    "root-name": ("lionagi.{name}", f"{_BUS}, and hear a Session's events with Session.observe"),
    "testing-name": ("lionagi.testing.{name}", "use TestBranch, ScriptModel or scripted_env"),
    "operation-module": ("{name} of lionagi.operations", "call Branch.{method}"),
    # ADR-0159 Amendment 1
    "observe-call": (
        "observing APICalling",
        "give Session.hooks a handler for HookPoint.API_POST_CALL, or read Branch.logs",
    ),
    "operate-operative": (
        "{names} of Branch.{operation}",
        "it has no effect; name the form of the answer with response_format=",
    ),
    "react-verbose": ("{names} of Branch.{operation}", "pass verbose="),
    "tool-annotations": (
        "tools such as {function}, whose {why}",
        "annotate with types that resolve and have a JSON schema, or use Tool(request_options=...) with "
        "a pydantic model",
    ),
    # ADR-0159 Amendment 4
    "mcp-descriptor": (
        "the configuration of an MCP server given as a tool",
        "register what lionagi.load_mcp_tools returns",
    ),
    "mcp-pool": (
        "{name}",
        "say what is allowed in lionagi.load_mcp_tools(mcp_security=...), and close what it returns",
    ),
    "mcp-policy": ("MCPSecurityConfig from {module}", "import it from lionagi"),
    "mcp-sse": (
        "MCP servers that speak HTTP with server-sent events",
        "give the server's address for streamable HTTP, or its command",
    ),
    "flow-loop": ("a flow under {library}", "run it under asyncio, which runs all of 2.0.0"),
    # ADR-0159 Amendment 5
    "service-name": ("lionagi.{name}", f"lionagi.iModel stays; {_FUNCTION}"),
    "persist-refusal": (
        "SessionObserver.persist_refusal",
        "read persist_dropped, which counts the signals that were not written",
    ),
    # ADR-0159 Amendment 8
    "process-group": (
        "lionagi.ln.{name}",
        "start the command with start_new_session=True and end its group with os.killpg",
    ),
    "operation-manager": (
        "OperationManager of lionagi.operations.manager",
        "register an operation on a Session with register_operation",
    ),
    # ADR-0159 Amendments 10 to 12, with `instead` from `LEFT`
    "name": ("{name} from {module}", "{instead}"),
    "adapt": (
        "{name}, with every adapter",
        "write each item with to_dict and read it back with from_dict, and keep a collection as a list of those dicts",
    ),
    "spec-adapter": ("adapter= of {name}", "leave it out; the model is a pydantic model"),
    "capabilities": ("Branch.{name}", "give the Branch a tool that takes the same fields"),
    # ADR-0162 D8
    "pile": ("Pile", _COLLECTION),
    "progression": ("{name}", _IDS),
    "message-manager": ("MessageManager.{name}", "{instead}"),
    "exchange": ("{name}", _EXCHANGE),
    "asked-in": (
        "asking `in` of {name} with {what}",
        "in 2.0.0 the answer is False, with no error, because {name} is {kind}; {instead}",
    ),
    "graph-loop": (
        "looping over Graph.{name}",
        "loop over Graph.{name}.values(), since in 2.0.0 it is a dict by id and looping over it gives the ids",
    ),
}

_MAKE = "make the message from its class, as Instruction(content={'instruction': ...})"
# What to use instead of each method of MessageManager that the messages of a Branch do not have in 2.0.0.
MANAGER_METHODS: dict[str, str] = {
    **dict.fromkeys(
        (
            "create_action_request",
            "create_action_response",
            "create_assistant_response",
            "create_instruction",
            "create_message",
            "create_system",
        ),
        _MAKE,
    ),
    **dict.fromkeys(
        ("a_add_message", "add_message"),
        "add the message with branch.msgs.add, which 2.0.0 has in its place",
    ),
    **dict.fromkeys(
        ("aclear_messages", "clear_messages"),
        "empty them with branch.msgs.clear, which 2.0.0 has in its place",
    ),
    "remove_messages": "remove each one with branch.msgs.remove, which 2.0.0 has in its place",
    "actions": "read action_requests and action_responses",
    **dict.fromkeys(
        (
            "concat_recent_action_responses_to_instruction",
            "remove_last_instruction_tool_schemas",
            "to_chat_msgs",
        ),
        "leave it out: a Branch does it itself",
    ),
}


def _from(module: str, *names: str) -> dict[str, str]:
    return dict.fromkeys(names, f"import it from {module}")


_FIELD = "declare a field with Spec of lionagi.ln.types"
_FORM = "use pydantic.create_model, or Operable of lionagi.ln.types over some Specs"
_ADAPTER = REMOVED["adapt"][1]
_GRANT = REMOVED["capabilities"][1]
_EVENT = "an operation of a flow is an Operation, with the same execution, status and invoke"
_EXECUTOR = "use asyncio.TaskGroup with an asyncio.Semaphore"
_QUEUE = "pass the items between two tasks with an asyncio.Queue, or give one Branch's answer to the next as the context of its call"
_MESSAGES = (
    "read and change the messages of a Branch through branch.msgs, which has get, add, remove, set_system and "
    "clear in 2.0.0"
)
# By the module a program takes it from, or a package that module is in, what to use instead of a name. `*` is any
# other name there.
LEFT: dict[str, dict[str, str]] = {
    "lionagi": {
        "Event": _EVENT,
        "FieldModel": _FIELD,
        "Pile": _COLLECTION,
        "Progression": _IDS,
        "OperableModel": _FORM,
        **dict.fromkeys(
            (
                "Adaptable",
                "AdapterError",
                "AdapterRegistry",
                "AsyncAdaptable",
                "AsyncAdapterRegistry",
                "CsvAdapter",
                "JsonAdapter",
                "TomlAdapter",
            ),
            _ADAPTER,
        ),
    },
    "lionagi.adapters": {
        "PydanticSpecAdapter": "call create_model of the Operable",
        "*": _ADAPTER,
    },
    "lionagi.config": {
        **dict.fromkeys(
            ("AccountConfigError", "ProviderAccount"),
            "make an iModel for each account; 2.0.0 does not spread calls over them",
        ),
        "CacheConfig": "keep the replies in the program; 2.0.0 asks the model each time",
    },
    "lionagi.ln": {"hash_dict": "use hash_obj of lionagi.ln"},
    "lionagi.protocols.action": {
        "FunctionCalling": "call a tool with await branch.act(request), which gives back its response",
        "RevalidationDeniedError": "catch ActionGovernanceDeniedError, which it was a kind of",
    },
    "lionagi.protocols.generic": {
        "Event": _EVENT,
        "Executor": _EXECUTOR,
        "Flow": _QUEUE,
        "Pile": _COLLECTION,
        "Processor": _EXECUTOR,
        "Progression": _IDS,
        "prog": _IDS,
        "to_list_type": "make the list of the items yourself",
    },
    "lionagi.protocols.messages": {"MessageManager": _MESSAGES},
    "lionagi.models": {
        "FieldModel": _FIELD,
        "HashableModel": "use pydantic.BaseModel",
        "Note": "use a dict, with nget, nset and npop of lionagi.libs.nested for a nested path",
        "OperableModel": _FORM,
        "SchemaModel": "use pydantic.BaseModel",
        "*": f"{_FIELD} and a form with pydantic.BaseModel",
    },
    "lionagi.protocols.types": {
        **_from("lionagi.protocols.generic.element", "Element", "ID", "validate_order"),
        "Event": _EVENT,
        **_from("lionagi.protocols.generic.event", "EventStatus", "Execution"),
        **_from("lionagi.protocols.generic.log", "DataLogger", "DataLoggerConfig", "Log"),
        "Pile": _COLLECTION,
        **dict.fromkeys(("Executor", "Processor"), _EXECUTOR),
        **dict.fromkeys(("Progression", "prog"), _IDS),
        **_from("lionagi.protocols.graph.edge", "Edge", "EdgeCondition"),
        **_from("lionagi.protocols.graph.graph", "Graph"),
        **_from("lionagi.protocols.graph.node", "Node"),
        **_from("lionagi.protocols.ids", "canonical_id", "to_uuid"),
        **_from(
            "lionagi.protocols.memory", "InMemoryStore", "MemoryItem", "MemoryQuery", "MemoryStore"
        ),
        **_from(
            "lionagi.protocols.messages",
            "ActionRequest",
            "ActionResponse",
            "AssistantResponse",
            "Instruction",
            "Message",
            "RoledMessage",
            "SenderRecipient",
            "System",
        ),
        "MessageManager": _MESSAGES,
        **_from(
            "lionagi.protocols.messages.base",
            "MESSAGE_FIELDS",
            "MessageField",
            "MessageRole",
            "validate_sender_recipient",
        ),
        **dict.fromkeys(
            (
                "Collective",
                "Communicatable",
                "Condition",
                "Manager",
                "Observable",
                "Observer",
                "Ordering",
                "Relational",
                "Sendable",
            ),
            "write an abc.ABC or a typing.Protocol of your own",
        ),
    },
    "lionagi.service": _from("lionagi", "iModel"),
    "lionagi.session": {
        **_from("lionagi", "Branch", "Session"),
        **_from("lionagi.protocols.messages", "Message"),
        "Exchange": _EXCHANGE,
        **dict.fromkeys(
            (
                "CAP_BEGIN",
                "CAP_END",
                "CapabilityViolation",
                "EmissionRejected",
                "render_capabilities_prompt",
            ),
            _GRANT,
        ),
    },
    "lionagi.utils": {
        **_from(
            "lionagi.ln",
            "copy",
            "create_path",
            "get_bins",
            "import_module",
            "is_coro_func",
            "is_import_installed",
            "is_same_dtype",
            "is_union_type",
            "to_dict",
            "to_list",
            "union_members",
        ),
        **_from(
            "lionagi.ln.types",
            "DataClass",
            "Enum",
            "KeysDict",
            "MaybeSentinel",
            "MaybeUndefined",
            "MaybeUnset",
            "Params",
            "Undefined",
            "UndefinedType",
            "Unset",
            "UnsetType",
        ),
        "LIONAGI_HOME": "read the environment variable LIONAGI_HOME, or take ~/.lionagi when it is not set",
        "UNDEFINED": "use Undefined of lionagi.ln.types",
        "hash_dict": "use hash_obj of lionagi.ln",
        "logger": "use logging.getLogger with a name of your own",
    },
}

# ------ whose line it is

# what carries a call on between two frames and is nobody's use: the event loop, a context manager, an import,
# the constructor of a pydantic model
_CARRIERS = (
    "_frozen_importlib",
    "anyio",
    "asyncio",
    "concurrent",
    "contextlib",
    "functools",
    "importlib",
    "pydantic",
    "pydantic_core",
    "threading",
    "trio",
)
# The packages that ship with 1.x beside this one, which are those the old names lead to.
_HUB = frozenset(row.new.partition(".")[0] for row in MOVED) - {"lionagi"}
_quiet: ContextVar[bool] = ContextVar("lionagi_removed_quiet", default=False)


def _package(frame: FrameType) -> str:
    return str(frame.f_globals.get("__name__")).partition(".")[0]


def _program(skip: int, passed_on: bool) -> FrameType | None:
    """The frame a use is said at, from `skip` frames above this one, or None for a use that is not said.

    The frame may be the program's own or, with `passed_on`, one that called into lionagi with what lionagi
    now uses. Beyond an event loop the frames are those that started it, so a loop the hub runs is the hub's.
    """
    last = frame = sys._getframe(skip)
    looped = False
    while frame is not None:
        package = _package(frame)
        if package in _HUB or (package == "lionagi" and not passed_on):
            return None
        if package != "lionagi" and package not in _CARRIERS:
            break
        looped = looped or package == "asyncio"
        last, frame = frame, frame.f_back
    found = frame or last
    while looped and frame is not None:
        if _package(frame) in _HUB:
            return None
        frame = frame.f_back
    return found


def listening(*, passed_on: bool = False, skip: int = 1) -> bool:
    """Whether a use found now would be said, for a check that costs something."""
    return not _quiet.get() and _program(skip + 2, passed_on) is not None


def warn_removed(key: str, /, *, passed_on: bool = False, skip: int = 1, **names: Any) -> None:
    """Say `REMOVED[key]` at the program's line.

    `skip` counts the frames of lionagi from the caller of this function to the program: 1 when the program
    calls the function that warns. A use reached another way is lionagi's own. With `passed_on` the program may
    be any number of lionagi's frames away.
    """
    if _quiet.get():
        return
    frame = _program(skip + 2, passed_on)
    if frame is None:
        return
    what, instead = (text.format(**names) for text in REMOVED[key])
    warnings.warn_explicit(
        f"lionagi {REMOVAL_RELEASE} removes {what}: {instead}.",
        DeprecationWarning,
        frame.f_code.co_filename,
        frame.f_lineno,
        module=str(frame.f_globals.get("__name__")),
        registry=frame.f_globals.setdefault("__warningregistry__", {}),
    )


def warn_removed_name(key: str, /, **names: Any) -> None:
    """`warn_removed` for a module's `__getattr__`. `from package import name` asks for the name twice, and the
    first time it is the import system that asks whether there is one. `inspect` reads a class by the path of its
    module when it is asked about a method, which is no use of the path."""
    if _package(sys._getframe(2)) not in ("_frozen_importlib", "importlib", "inspect"):
        warn_removed(key, skip=2, **names)


@contextmanager
def unwarned() -> Iterator[None]:
    """For what lionagi makes again from something a program was already told about."""
    token = _quiet.set(True)
    try:
        yield
    finally:
        _quiet.reset(token)


class OldAttribute:
    """An attribute 2.0.0 does not have, or has as something else. lionagi reads and sets it as before."""

    def __set_name__(self, owner: type, name: str) -> None:
        self.name = name

    def __get__(self, instance: Any, owner: type | None = None) -> Any:
        if instance is None:
            return self
        self._held(instance)
        warn_removed("imodel-attribute", name=self.name)
        return instance.__dict__[self.name]

    def __set__(self, instance: Any, value: Any) -> None:
        warn_removed("imodel-attribute", name=self.name)
        instance.__dict__[self.name] = value

    def __delete__(self, instance: Any) -> None:
        self._held(instance)
        warn_removed("imodel-attribute", name=self.name)
        del instance.__dict__[self.name]

    def _held(self, instance: Any) -> None:
        if self.name not in instance.__dict__:
            raise AttributeError(
                f"{type(instance).__name__!r} object has no attribute {self.name!r}"
            )


# What a name of `lionagi.service` is said with, where the name says more than `service-name` does.
_NAMES = {
    "MCPSecurityConfig": "mcp-policy",
    **dict.fromkeys(
        (
            "AssociatedEventInfo",
            "Broadcaster",
            "HookDict",
            "HookEvent",
            "HookEventTypes",
            "HookRegistry",
            "HookedEvent",
            "StreamTerminalState",
            "global_hook_logger",
        ),
        "root-name",
    ),
}
# These are said with better words when they are called.
_UNSAID = frozenset(
    {
        "MCPConnectionPool",
        "create_mcp_tool",
        "get_context_window",
        "get_token_budget",
        "lookup_context_window",
        "match_endpoint",
    }
)


def _instead(module: str, name: str) -> str | None:
    while "." in module:
        if (names := LEFT.get(module)) is not None:
            return names.get(name) or names.get("*")
        module = module.rpartition(".")[0]
    return None


class _Leaving(ModuleType):
    """A module some or all names of which 2.0.0 does not have there. Such a name is said at the line of the program
    that takes it. lionagi's own functions read the names of their module without coming by here."""

    def __getattribute__(self, name: str) -> Any:
        if name == "__module__":  # this class has one, and a module has none
            raise AttributeError(f"module {self.__name__!r} has no attribute {name!r}")
        value = super().__getattribute__(name)
        if name.startswith("_") or isinstance(value, ModuleType):
            return value
        module = self.__name__
        if instead := _instead(module, name):
            warn_removed_name("name", name=name, module=module, instead=instead)
        elif module.startswith("lionagi.service") and name not in _UNSAID:
            path = f"{module.removeprefix('lionagi.')}.{name}"
            warn_removed_name(_NAMES.get(name, "service-name"), name=path, module=module)
        return value

    def __setattr__(self, name: str, value: Any) -> None:
        # the import system sets each module of a package on it once that module is imported
        _leaves_with(self, name, value)
        super().__setattr__(name, value)


def _leaves_with(package: ModuleType, name: str, value: Any) -> None:
    if type(value) is ModuleType and value.__name__ == f"{package.__name__}.{name}":
        value.__class__ = _Leaving
        for name, inner in tuple(vars(value).items()):  # imported before this one was done
            _leaves_with(value, name, inner)


def module_leaves(name: str) -> None:
    """Say each name a program takes from the module `name`, or from one in it, whenever that is imported."""
    package, _, last = name.rpartition(".")
    _leaves_with(sys.modules[package], last, sys.modules[name])


# ------ a collection 2.0.0 holds in another type (ADR-0162 D8)

# By the name a program reads it as: what it is in 2.0.0, and what to ask in place of an id.
_HELD_BY_ID = {
    "Branch.messages": (
        "a tuple of the messages",
        "ask for the message itself, or look the id up with branch.msgs.get(id), which 2.0.0 has",
    ),
    "Session.branches": (
        "a tuple of the Branches",
        "ask for the Branch itself, or look the id up with session.get_branch(id)",
    ),
}
_KEYED = {"Graph.internal_nodes": "a node", "Graph.internal_edges": "an edge"}


def _is_element(item: Any) -> bool:
    return isinstance(getattr(item, "id", None), UUID)


def check_in(name: str, item: Any) -> None:
    """Says `item in` the collection a program reads as `name`, where 2.0.0 answers False."""
    if name in _HELD_BY_ID:
        if _is_element(item):
            return
        what = "an id"
        kind, instead = _HELD_BY_ID[name]
    elif name in _KEYED:
        if _is_element(item):
            what, instead = _KEYED[name], "ask for its id"
        elif isinstance(item, str):
            what, instead = "an id as text", "ask for the id as a UUID"
        else:
            return
        kind = "a dict by id"
    else:
        return
    warn_removed("asked-in", skip=2, what=what, name=name, kind=kind, instead=instead)


def check_loop(name: str) -> None:
    """Says a loop over the collection a program reads as `name`, where 2.0.0 gives the ids."""
    if name in _KEYED:
        warn_removed("graph-loop", skip=2, name=name.removeprefix("Graph."))


def _shown(names: Iterable[str]) -> str:
    return ", ".join(f"{name}=" for name in names)


# ------ a model

# the endpoints 2.0.0 has a backend for
_KEPT = {
    **dict.fromkeys(
        ("deepseek", "gemini", "groq", "nvidia_nim", "ollama", "openrouter", "perplexity"),
        ("chat/completions",),
    ),
    "openai": ("chat/completions", "responses"),
    "anthropic": ("messages",),
    "claude_code": ("query_cli",),
    "codex": ("query_cli",),
}
# those of them that are called at the provider's own address only
_OWN_SERVER = frozenset(("anthropic/messages", "gemini/chat/completions", "openai/responses"))
_WEB = frozenset(("brave", "exa", "firecrawl", "jina", "searxng", "tavily"))
_AGENTS = frozenset(("gemini_code", "pi"))

# arguments of `iModel` by key, and the value that means one was not given where that is not None
_MODEL_ARGUMENTS = {
    "hook_registry": "imodel-hooks",
    "exit_hook": "imodel-hooks",
    "streaming_process_func": "imodel-chunks",
    "queue_capacity": "imodel-limits",
    "capacity_refresh_time": "imodel-limits",
    "interval": "imodel-limits",
    "limit_requests": "imodel-limits",
    "limit_tokens": "imodel-limits",
}
_NOT_GIVEN = {"exit_hook": False, "capacity_refresh_time": 60}

_CONNECTION = (
    "allow_local_network",
    "api_key_env",
    "auth_type",
    "client_kwargs",
    "content_type",
    "default_headers",
    "endpoint_params",
    "extra_headers",
    "headers",
    "idempotent_retries",
    "kwargs",
    "method",
    "params",
    "request_options",
    "requires_tokens",
    "serialize_by_alias",
    "transport_type",
)
# options of a model, and of one call of it, by key
_OPTIONS = {
    **dict.fromkeys(_CONNECTION, "imodel-connection"),
    "context_window": "context-window",
    "retry_config": "imodel-retries",
    "circuit_breaker": "imodel-retries",
    "liveness_timeout": "run-timeouts",
    "idle_timeout": "run-timeouts",
}
# what 2.0.0's command-line agents take
_AGENT_OPTIONS = frozenset(
    ("cli", "effort", "env", "model", "reasoning_effort", "timeout", "unmeasured")
)
_CODEX_OPTIONS = _AGENT_OPTIONS | {"home", "max_retries", "retries"}


def check_model(model: Any, given: Mapping[str, Any]) -> None:
    """Says what `iModel(**given)` asks for that 2.0.0 does not have. `model` is the one it made."""
    say = functools.partial(warn_removed, passed_on=True)
    endpoint, options = model.__dict__["endpoint"], given["kwargs"]
    for key, names in _by_key(_MODEL_ARGUMENTS, given).items():
        say(key, names=_shown(names))
    if given.get("provider_catalog") is not None:
        say("imodel-catalog")
    if type(model).process_chunk.__module__ != "lionagi.service.imodel":
        say("imodel-chunks", names="process_chunk")

    kind = type(endpoint)
    if kind.__module__.startswith("lionagi.testing."):
        return  # a script in the place of a provider, as 2.0.0 has it too
    if isinstance(given.get("endpoint"), kind):
        say("imodel-endpoint", name="iModel(endpoint=) with an Endpoint")
        return
    meta = getattr(kind, "_ENDPOINT_META", None)
    provider = endpoint.config.provider if meta is None else meta.provider
    base_url = given.get("base_url")
    if meta is not None and provider in _WEB:
        say("imodel-web", provider=provider)
        return
    if meta is not None and provider in _AGENTS:
        say("imodel-agents", provider=provider)
        return
    if meta is None or (provider not in _KEPT and base_url and options.get("openai_compatible")):
        # a server the program names itself, whatever it calls the provider
        if (given.get("endpoint") or "chat") not in ("chat", "chat/completions"):
            say("imodel-path")
        elif base_url and not _reachable(base_url):
            say("imodel-address")
    elif provider not in _KEPT or not kind.__module__.startswith("lionhub."):
        say("imodel-provider", provider=provider)
        return
    elif meta.endpoint not in _KEPT[provider]:
        say("imodel-media", provider=provider, endpoint=meta.endpoint)
        return
    elif endpoint.is_cli:
        names = [n for n in ("api_key", "base_url", "max_input_tokens") if given.get(n)]
        if names:
            say("agent-setting", names=_shown(names), provider=provider)
    elif base_url and f"{provider}/{meta.endpoint}" in _OWN_SERVER:
        if _server(base_url) != _server(meta.base_url):
            say("imodel-base-url", provider=provider)
    elif base_url and not _reachable(base_url):
        say("imodel-address")

    if provider == "anthropic" and endpoint._account_routing_enabled():
        say("account-routing")
    if not endpoint.is_cli and not options.get("model"):
        from lionagi.config import settings

        if provider != settings.LIONAGI_CHAT_PROVIDER:
            say("imodel-unnamed", provider=provider)
    _check_options(options, endpoint)


def check_saved_model(model: Any, data: Mapping[str, Any]) -> None:
    """The same for `iModel.from_dict(data)`, which holds what the constructor was given and what it filled in."""
    if not listening(passed_on=True):
        return
    stored = data.get("endpoint")
    stored = stored if isinstance(stored, Mapping) else {}
    config, limits = stored.get("config") or {}, data.get("processor_config") or {}
    headers = [n for n in config.get("default_headers") or () if n.lower() != "anthropic-version"]
    options = {
        **(config.get("kwargs") or {}),
        "openai_compatible": config.get("openai_compatible"),
        "default_headers": headers or None,
        **{
            name: config.get(name) or None for name in ("client_kwargs", "context_window", "params")
        },
        **{name: stored.get(name) for name in ("circuit_breaker", "retry_config")},
    }
    if config.get("openai_compatible") and config.get("auth_type") not in (None, "bearer", "none"):
        options["auth_type"] = config["auth_type"]
    given = {
        **{name: limits.get(name) for name in ("interval", "limit_requests", "limit_tokens")},
        "base_url": None if model.is_cli else config.get("base_url"),
        "endpoint": config.get("endpoint"),
        "max_input_tokens": data.get("max_input_tokens"),
        "kwargs": options,
    }
    check_model(model, given)


def _by_key(keys: Mapping[str, str], given: Mapping[str, Any]) -> dict[str, list[str]]:
    """The names in `given` that `keys` lists, under the key of each, less those with the value of one left out."""
    found: dict[str, list[str]] = {}
    for name, value in given.items():
        if name in keys and value is not None and value != _NOT_GIVEN.get(name):
            found.setdefault(keys[name], []).append(name)
    return found


def _check_options(options: Mapping[str, Any], endpoint: Any, *, run: bool = False) -> None:
    say = functools.partial(warn_removed, passed_on=True)
    if options.get("cache_control") is True:
        say("cache-control")
    found = _by_key(_OPTIONS, options)
    if getattr(endpoint, "is_cli", False):
        found = {k: v for k, v in found.items() if k == "run-timeouts"}
        provider = getattr(getattr(type(endpoint), "_ENDPOINT_META", None), "provider", None)
        if provider in ("claude_code", "codex"):  # any other was said when the model was made
            taken = _CODEX_OPTIONS if provider == "codex" else _AGENT_OPTIONS
            passed = {"cache_control", "liveness_timeout", "idle_timeout", "openai_compatible"}
            passed |= {"max_turns"} if run else set()
            names = [n for n, v in options.items() if v is not None and n not in taken | passed]
            if names:
                say("agent-option", names=_shown(names), provider=provider)
    for key, names in found.items():
        say(key, names=_shown(names))


def _server(url: Any) -> tuple[str, str]:
    parts = urlsplit(str(url))
    return parts.scheme.lower(), parts.netloc.lower()


def _reachable(url: Any) -> bool:
    """Whether 2.0.0 sends a request to an address: https, or this machine over plain http, with nothing else in it."""
    import ipaddress

    try:
        parts = urlsplit(str(url))
        host = parts.hostname or ""
    except ValueError:
        return False
    if not host or parts.query or parts.fragment or "@" in parts.netloc:
        return False
    if parts.scheme.lower() == "https" or host == "localhost":
        return parts.scheme.lower() in ("http", "https")
    try:
        return parts.scheme.lower() == "http" and ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


# ------ a call of an operation

_ARGUMENTS = {
    "include_token_usage_to_model": "token-usage",
    "stream_persist": "run-files",
    "persist_dir": "run-files",
    "snapshot_dir": "run-files",
    "operative": "operate-operative",
    "exclude_fields": "operate-operative",
    "verbose_analysis": "react-verbose",
}
_OPERATIONS = (
    "chat",
    "parse",
    "operate",
    "communicate",
    "act",
    "interpret",
    "ReAct",
    "ReActStream",
    "run",
)
_LOOP = frozenset(
    ("between_rounds", "continue_after_failed_response", "field_models", "verbose_action")
)


@functools.cache
def _named_arguments(branch: type) -> frozenset[str]:
    """The arguments the operations name. Any other is an option of the request."""
    names = (inspect.signature(getattr(branch, name)).parameters for name in _OPERATIONS)
    return frozenset().union(*names) | _LOOP


def check_call(
    branch: Any,
    operation: str,
    given: Mapping[str, Any],
    /,
    *,
    passed_on: bool = False,
    **arguments: Any,
) -> None:
    """Says what one call of an operation asks for that 2.0.0 does not have. With `passed_on`, a flow or a
    Session makes the call for the program."""
    if not listening(passed_on=passed_on, skip=2):
        return
    if operation not in _OPERATIONS and operation != "chat_and_record":
        return
    if getattr(type(branch), "_over_runtime", False):  # a Branch of 2.0.0 refuses them itself
        return
    given = {**given, **arguments}
    for name in ("response_kwargs", "interpret_kwargs"):  # arguments of the calls it makes
        if isinstance(nested := given.get(name), Mapping):
            given = {**nested, **given}
    found = _by_key(
        _ARGUMENTS, {name: value or None for name, value in given.items() if name in _ARGUMENTS}
    )
    if operation in ("ReAct", "ReActStream") and given.get("verbose_action"):
        found.setdefault("react-verbose", []).append("verbose_action")
    for key, names in found.items():
        warn_removed(key, passed_on=True, names=_shown(names), operation=operation)
    middle = str(getattr(given.get("middle"), "__module__", ""))
    if middle.startswith(("lionagi.operations.run", "lionagi.operations.chat")):
        name = given["middle"].__name__
        warn_removed("operation-module", passed_on=True, name=name, method="operate")
    for name in ("imodel", "chat_model", "analysis_model", "interpret_model"):
        if (model := given.get(name)) is not None:
            break
    else:
        model = branch._imodel_manager.chat
    endpoint = getattr(model, "__dict__", {}).get("endpoint")
    if endpoint is not None:
        known = _named_arguments(type(branch))
        options = {n: v for n, v in given.items() if n not in known and n not in _ARGUMENTS}
        _check_options(options, endpoint, run=operation == "run")


def check_logs(logs: Iterable[Any]) -> None:
    """Says it when a program reads logs of which one holds the request of a model call."""
    if listening(skip=2) and any(
        isinstance(log.content, dict) and log.content.keys() >= {"payload", "execution"}
        for log in logs
    ):
        warn_removed("api-log", skip=2)


def check_observed(keys: Iterable[Any]) -> None:
    """Says it when a program asks to hear of the class of a model call."""
    if any(
        isinstance(key, type)
        and key.__name__ == "APICalling"
        and key.__module__.startswith("lionagi.")
        for key in keys
    ):
        warn_removed("observe-call", skip=2)


# ------ a tool

_KINDS = {
    inspect.Parameter.POSITIONAL_ONLY: "takes {name} by position only",
    inspect.Parameter.VAR_POSITIONAL: "takes *{name}",
    inspect.Parameter.VAR_KEYWORD: "takes **{name}",
}
# what the arguments of a tool a program registered are validated against in 2.0.0, None where that is no
# change: 1.x validates them too, or the tool is refused whole and that was said
_VALIDATED: WeakKeyDictionary[Any, Any] = WeakKeyDictionary()


def check_tool(tool: Any) -> None:
    """Says once of a tool being registered what 2.0.0 refuses it for."""
    if tool in _VALIDATED or not listening(passed_on=True):
        return
    if tool.mcp_config is not None:
        # load_mcp_tools leaves in the configuration the name the server has for the tool
        if not any("_original_tool_name" in server for server in tool.mcp_config.values()):
            warn_removed("mcp-descriptor", passed_on=True)
        return
    _VALIDATED[tool] = None
    names = [n for n in ("preprocessor", "postprocessor") if getattr(tool, n) is not None]
    if names:
        warn_removed("tool-processors", passed_on=True, names=_shown(names))
    function = tool.func_callable
    if tool.request_options is not None or str(getattr(function, "__module__", "")).startswith(
        ("lionagi.", "lionhub.")
    ):
        return
    from pydantic import BaseModel

    if isinstance(function, type) and issubclass(function, BaseModel):
        return
    found = _arguments_model(function)
    if isinstance(found, tuple):
        key, why = found
        warn_removed(key, passed_on=True, function=tool.function, why=why)
    else:
        _VALIDATED[tool] = found


def check_tool_call(tool: Any, arguments: Any, offered: frozenset[str] | None) -> None:
    """Says of a call that 1.x made why 2.0.0 would refuse it."""
    if not listening(passed_on=True):
        return
    say = functools.partial(warn_removed, passed_on=True, function=tool.function)
    if offered is not None and tool.function not in offered:
        say("tool-not-offered")
    model = _VALIDATED.get(tool)
    if model is None or not isinstance(arguments, dict):
        return
    from pydantic import ValidationError

    try:
        model.model_validate(arguments)
    except ValidationError as e:
        errors = e.errors(include_url=False, include_context=False, include_input=False)
        names = dict.fromkeys(str(x["loc"][0]) for x in errors)
        say("tool-arguments", names=", ".join(names))


def _arguments_model(function: Any) -> Any:
    """The pydantic model 2.0.0 makes of a function's parameters, or the key and the reason it cannot."""
    if inspect.isclass(function):
        return "tool-signature", "is a class"
    try:
        parameters = inspect.signature(function).parameters.values()
    except NameError:  # from Python 3.14 an annotation is evaluated only here
        return "tool-annotations", "annotations cannot be resolved"
    except (TypeError, ValueError):
        return "tool-signature", "has no signature"
    for p in parameters:
        if p.kind in _KINDS:
            return "tool-signature", _KINDS[p.kind].format(name=p.name)
        if p.name.startswith("_") or p.name == "model_config":
            return "tool-signature", f"has a parameter named {p.name}"
    owner = function if inspect.isroutine(function) else type(function).__call__
    try:
        hints = typing.get_type_hints(owner, include_extras=True)
    except Exception:  # noqa: BLE001 -- a name that is not there, or an annotation that is no type
        known = getattr(inspect.unwrap(owner), "__globals__", {})
        generic = getattr(owner, "__type_params__", ())

        def resolve(name: str, annotation: Any) -> None:
            alone = SimpleNamespace(__annotations__={name: annotation}, __type_params__=generic)
            typing.get_type_hints(alone, known, include_extras=True)

        which = _at_fault(getattr(owner, "__annotations__", {}), resolve)
        return "tool-annotations", f"{which} cannot be resolved"
    fields: dict[str, Any] = {
        p.name: (hints.get(p.name, Any), ... if p.default is p.empty else p.default)
        for p in parameters
    }
    try:
        return _model_of(fields)
    except Exception:  # noqa: BLE001 -- pydantic has several errors for a type it does not know
        which = _at_fault(fields, lambda name, field: _model_of({name: field}))
        return "tool-annotations", f"{which} cannot be written as a JSON schema"


def _model_of(fields: dict[str, Any]) -> Any:
    """A pydantic model of these fields that has a JSON schema."""
    from pydantic import ConfigDict, create_model

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # a parameter named as a method of a model
        config = ConfigDict(extra="forbid", protected_namespaces=())
        made = create_model("arguments", __config__=config, **fields)
        made.model_json_schema()
    return made


def _at_fault(annotations: Mapping[str, Any], check: Callable[[str, Any], Any]) -> str:
    """The first annotation that fails the check, as a warning names it."""
    for name, annotation in annotations.items():
        try:
            check(name, annotation)
        except Exception:  # noqa: BLE001 -- what failed for all of them, now for one
            return "annotation of its result" if name == "return" else f"annotation of {name}"
    return "annotations"
