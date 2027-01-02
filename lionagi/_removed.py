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
import os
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
    "NEW_ON_BRANCH",
    "REMOVED",
    "OldAttribute",
    "check_branch",
    "check_call",
    "check_in",
    "check_log_settings",
    "check_loop",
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
_MODEL_HOOKS = (
    "register the function with session.before_model, or hear model.answered with session.on, "
    "which 2.0.0 has"
)
_MESSAGE_FIELDS = (
    "use MESSAGE_FIELDS, a list of the same names, which 2.0.0 has in lionagi.conversation.message"
)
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
    "imodel-hooks": ("{names} of iModel", _MODEL_HOOKS),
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
    "imodel-local-network": (
        "allow_local_network= of iModel",
        "leave it out; 2.0.0 asks a server of the local network as it asks any other",
    ),
    "imodel-unsent-headers": (
        "leaving {names} unsent",
        "it sends them as headers; take them out, or give them to iModel as default_headers=, which 1.x sends too",
    ),
    "imodel-own-header": (
        "{names} among the headers of an iModel",
        "it writes each itself; give a key as api_key= and leave out the others",
    ),
    "imodel-saved-headers": (
        "the values of the headers of a saved iModel",
        "give them again when it is read, with iModel.from_dict(data, headers={{...}}) of 2.0.0",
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
        "a base_url= with a query, a fragment or a user",
        "give the address without them, and the key as api_key=",
    ),
    "imodel-plain-http": (
        "sending the key in the variable of {provider} to another machine over plain http",
        "give an https address, or the key for that server as api_key=",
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
    "agent-environment": (
        "what {provider} inherits of the program's environment, here {names}",
        "give it in env=, which is then all the agent has, so with HOME and PATH as well",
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
    "root-name": ("lionagi.{name}", _MODEL_HOOKS),
    "testing-name": ("lionagi.testing.{name}", "use TestBranch, ScriptModel or scripted_env"),
    "operation-module": ("{name} of lionagi.operations", "call Branch.{method}"),
    # ADR-0159 Amendment 1
    "observe-call": (
        "observing APICalling",
        "subscribe to model.asked or model.answered with session.on, which 2.0.0 has",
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
    # ADR-0159 Amendment 17
    "mcp-connections": (
        "max_connections_per_server= of MCPSecurityConfig",
        "leave it out, each server has one connection",
    ),
    "mcp-shell": (
        "MCP tools such as {name}, taken here although {why},",
        "name it there in MCPSecurityConfig(command_tools=...)",
    ),
    "flow-loop": ("a flow under {library}", "run it under asyncio, which runs all of 2.0.0"),
    # ADR-0159 Amendment 5
    "service-name": ("lionagi.{name}", f"lionagi.iModel stays; {_FUNCTION}"),
    # ADR-0159 Amendment 8
    "process-group": (
        "lionagi.ln.{name}",
        "start the command with start_new_session=True and end its group with os.killpg",
    ),
    "operation-manager": (
        "OperationManager of lionagi.operations.manager",
        "register an operation on a Session with register_operation",
    ),
    # ADR-0159 Amendment 13
    "operation-name": (
        "an operation named {name}",
        "register it under another name, since Branch has {name} itself in 2.0.0",
    ),
    # ADR-0119 D9
    "hash-strict": ("strict= of hash_obj", "leave it out, the hash is the same"),
    "cache-forget": (
        "forget of BoundedLRUCache",
        "make the cache with weak_values=True, which drops an entry with its value, or keep a dict",
    ),
    # ADR-0023 Amendment 4
    "flow-dependency": (
        "depends_on={given!r}, which names no operation of this builder and so waits for nothing",
        "give a list of the ids its methods returned",
    ),
    # ADR-0159 Amendments 10 to 12, with `instead` from `LEFT`
    "name": ("{name} from {module}", "{instead}"),
    # with `instead` from `METHODS`
    "method": ("{name}", "{instead}"),
    "adapt": (
        "{name}, with every adapter",
        "write each item with to_dict and read it back with from_dict, and keep a collection as a list of those dicts",
    ),
    # ADR-0162 D6
    "form-method": ("{name}", "call {instead}, which pydantic gives every model"),
    "branch-to-json": (
        "the Branch.to_json that leaves out the messages, the logs and the models",
        "there the same call writes them too; for the fields alone, call model_dump_json",
    ),
    "spec-adapter": ("adapter= of {name}", "leave it out; the model is a pydantic model"),
    "capabilities": ("Branch.{name}", "give the Branch a tool that takes the same fields"),
    # ADR-0162 Amendment 3
    "spec-q": ("Spec.q", "write a function that takes the value and returns True or False"),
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
    # ADR-0162 Amendment 4
    "branch-logs": (
        "{names} of Branch",
        "leave it out; in 2.0.0 Branch(store=...) writes each call of a model as it is made",
    ),
    "log-settings": (
        "the settings of the logs, here {names}",
        "unset them; in 2.0.0 Branch(store=...) writes each call of a model as it is made",
    ),
    "branch-to-dict": ("{names} of Branch.to_dict", "leave it out"),
    "lion-system-message": (
        "use_lion_system_message= of Branch",
        "leave it out, and write what the model needs to know in system=",
    ),
    "testing-fixture": (
        "the fixture {name} of lionagi.testing.pytest_plugin",
        "write a fixture of your own",
    ),
    # ADR-0163 Amendment 1
    "operate-middle": (
        "{names} of Branch.{operation}",
        "call a function of your own that takes the Branch",
    ),
    "react-interpret": (
        "{names} of Branch.{operation}",
        "ask for a clearer prompt with Branch.chat first, and give the answer as the instruction",
    ),
    # ADR-0163 Amendment 4
    "task-in-instruct": (
        "{names} of Branch.{operation}",
        "give what is in it as instruction=, guidance= and context=, which 1.x takes too",
    ),
    # ADR-0163 Amendment 2
    "form-schema": (
        "a JSON schema as the response_format= of Branch.{operation}",
        "give a pydantic class; a dict names the keys of the answer",
    ),
    # ADR-0163 Amendment 3
    "instruction-structure": (
        "structure= of InstructionContent",
        "leave it out; the form is shown as JSON, as it is without it",
    ),
    # #6069
    "from-dict-other": (
        "loading saved data of a {named} with {asked}.from_dict",
        "load it with Element.from_dict, or with its own class",
    ),
}

# The names `Branch` gains in 2.0.0. It is asked for an operation before the functions that were registered.
NEW_ON_BRANCH = frozenset(("actor", "after", "before", "before_model", "model_befores"))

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


def _later(module: str, *names: str) -> dict[str, str]:
    return dict.fromkeys(names, f"in 2.0.0, import it from {module}")


_FORM = "write a pydantic class, or make one with pydantic.create_model"
_FIELD = (
    "declare the field in a pydantic class and pass the class as response_format=; in 2.0.0 field_models= "
    "takes such a class too"
)
_ADAPTER = REMOVED["adapt"][1]
_GRANT = REMOVED["capabilities"][1]
_EVENT = "an operation of a flow is an Operation, with the same execution, status and invoke"
_EXECUTOR = "use asyncio.TaskGroup with an asyncio.Semaphore"
_UNION = "use get_origin and get_args of typing"
_QUEUE = "pass the items between two tasks with an asyncio.Queue, or give one Branch's answer to the next as the context of its call"
_MESSAGES = (
    "read and change the messages of a Branch through branch.msgs, which has get, add, remove, set_system and "
    "clear in 2.0.0"
)
_LOGS = (
    "read the calls of a model from the store of the Branch, which 2.0.0 has as branch.actor.store, and write "
    "logs of your own with logging"
)
_PATH = "use pathlib.Path, and make its folder with mkdir(parents=True, exist_ok=True)"
_CONTROL = (
    'call branch.control("cancel"), ("break") or ("continue") in 2.0.0, which has the class in '
    "lionagi.conversation"
)
# By the module a program takes it from, or a package that module is in, what to use instead of a name. `*` is any
# other name there.
LEFT: dict[str, dict[str, str]] = {
    "lionagi": {
        "Event": _EVENT,
        "FieldModel": _FIELD,
        "Pile": _COLLECTION,
        "Progression": _IDS,
        "Operable": _FORM,
        "OperableModel": _FORM,
        "Spec": _FIELD,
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
        "PydanticSpecAdapter": _FORM,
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
        "RevalidationDeniedError": "catch ActionGovernanceDeniedError of lionagi, which it is a kind of",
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
    "lionagi.protocols.messages": {
        "MessageField": _MESSAGE_FIELDS,
        "MessageManager": _MESSAGES,
    },
    "lionagi.models": {
        "FieldModel": _FIELD,
        "HashableModel": "use pydantic.BaseModel",
        "Note": "use a dict, with nget, nset and npop of lionagi.libs.nested for a nested path",
        "OperableModel": _FORM,
        "SchemaModel": "use pydantic.BaseModel",
        "*": _FORM,
    },
    "lionagi.protocols.types": {
        "Event": _EVENT,
        **dict.fromkeys(("DataLogger", "DataLoggerConfig", "Log"), _LOGS),
        "Pile": _COLLECTION,
        **dict.fromkeys(("Executor", "Processor"), _EXECUTOR),
        **dict.fromkeys(("Progression", "prog"), _IDS),
        "MessageField": _MESSAGE_FIELDS,
        "MessageManager": _MESSAGES,
    },
    "lionagi.service": _from("lionagi", "iModel"),
    "lionagi.session": {
        **_from("lionagi", "Branch", "Message", "Session"),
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
            "import_module",
            "is_coro_func",
            "is_import_installed",
            "is_same_dtype",
            "to_dict",
            "to_list",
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
        "create_path": _PATH,
        "LIONAGI_HOME": "read the environment variable LIONAGI_HOME, or take ~/.lionagi when it is not set",
        "UNDEFINED": "use Undefined of lionagi.ln.types",
        "get_bins": _STAYS,
        **dict.fromkeys(("is_union_type", "union_members"), _UNION),
        "hash_dict": "use hash_obj of lionagi.ln",
        "logger": "use logging.getLogger with a name of your own",
    },
}


# ------ what else 2.0.0 does not have: the hook bus, the signals and the observer (ADR-0161 D5), the helpers of
# lionagi.ln and lionagi.libs that nothing in 2.0.0 calls (ADR-0162 D6), and the settings of a project directory
# (ADR-0162 Amendment 1)

_HOOKS = "register the function with session.before, session.after or session.on, which 2.0.0 has"
_SIGNALS = "subscribe to the kind of event with session.on, which 2.0.0 has"
_OBSERVER = "subscribe with session.on, and read what each run did from the store of the Session, which 2.0.0 has"
_GATE = "check a tool call before it runs with session.before, which 2.0.0 has"
_COMPILED = (
    "a Branch puts its messages together for each call in 2.0.0, and no function of its own does it"
)
_PROJECT = "2.0.0 reads the user's settings.toml, and no settings file of a project directory"
_SIGNAL_HANDLERS = "use loop.add_signal_handler of asyncio"
_CHECK = "write a function that takes the value and returns True or False"

_WRITTEN = "leave it out; in 2.0.0 Branch(store=...) writes each call of a model as it is made"
_NODE = "declare a subclass of Node with the fields you want, and set them"

_RENDERED = "read rendered, or make a text of your own from its fields"
# What to use instead of each method and property that leaves a class which stays (ADR-0006, ADR-0161, ADR-0162).
METHODS: dict[str, str] = {
    "Session.hooks": _HOOKS,
    "Session.observer": _OBSERVER,
    "Session.observe": _SIGNALS,
    "Session.route": _SIGNALS,
    "Session.gate": _GATE,
    "Session.clear_gate": "take the function out of session.befores, which 2.0.0 has",
    "Session.authorize": _GATE,
    "Session.emit": "tell an event of your own with session.bus.emit, which 2.0.0 has",
    "Branch.attach_hook_bus": _HOOKS,
    "Branch.authorize": _GATE,
    "Branch.emit": "tell an event of your own with branch.actor.bus.emit, which 2.0.0 has",
    "Branch.emit_and_log": "tell an event of your own with branch.actor.bus.emit, which 2.0.0 has",
    "Branch.drain_signals": "wait for the events with branch.actor.bus.drain, which 2.0.0 has",
    "Branch.logs": "read the calls of a model from the store of the Branch, which 2.0.0 has as branch.actor.store, "
    "and those of tools from Branch.messages",
    "Branch.dump_logs": _WRITTEN,
    "Branch.adump_logs": _WRITTEN,
    "async with Branch": _WRITTEN,
    "Branch.aclone": "call clone",
    "Branch.interpret": "ask for a clearer prompt with Branch.chat, and give the answer as the instruction",
    "Branch.mdls.registry": "read Branch.chat_model and Branch.parse_model",
    "Branch.mdls.shutdown": "leave it out; in 2.0.0 there is nothing to shut down",
    "Branch.on_message_added": "give the Branch a function with on_turn=, which 2.0.0 has",
    "Message.is_broadcast": "leave it out; no message of 2.0.0 says how it is delivered, and its value is that of recipient is None",
    "Message.is_direct": "leave it out; no message of 2.0.0 says how it is delivered, and its value is that of recipient is not None",
    "MessageContent.render": "read rendered, which it gives back",
    "Message.image_content": "take the parts of type image_url from its rendered, when that is a list",
    "ActionRequestContent.render_compact": _RENDERED,
    "ActionResponseContent.render_summary": _RENDERED,
    "Node.touch": _NODE,
    "Node.soft_delete": _NODE,
    "Node.restore": _NODE,
    "Node.rehash": _NODE,
    "Event.assert_completed": "compare its status with EventStatus.COMPLETED",
    "Event.as_fresh_event": _STAYS,
    "TaskGroup.start": "call start_soon with an asyncio.Event that the function sets, and wait for the event",
    "CapacityLimiter.remaining_tokens": "read available_tokens",
    "CapacityLimiter.acquire_on_behalf_of": "call acquire; in 2.0.0 any task may release",
    "CapacityLimiter.release_on_behalf_of": "call release; in 2.0.0 any task may release",
    "PluginRegistry.active_provider_targets": _STAYS,
}
# What pydantic has in place of each method the forms of lionagi inherit from HashableModel.
FORM_METHODS: dict[str, str] = {
    "to_dict": "model_dump",
    "to_json": "model_dump_json",
    "from_dict": "model_validate",
    "from_json": "model_validate_json",
}

# Its other five names moved to lionhub, and are said as moved.
LEFT["lionagi.hooks.builtins"] = dict.fromkeys(
    ("log_api_metrics", "log_tool_call", "log_tool_use"), _HOOKS
)
LEFT["lionagi.hooks"] = dict.fromkeys(
    (
        "DEFAULT_HOOKS",
        "DORMANT_POINTS",
        "HookBus",
        "HookHandler",
        "HookPoint",
        "HookSignal",
        "StopHook",
        "build_session_bus",
        "hook",
        "load_hooks_for_agent",
        "register_handler",
        "resolve_handler",
        "route_message_persistence",
        "unroute_message_persistence",
    ),
    _HOOKS,
)
LEFT["lionagi.session.signal"] = {"*": _SIGNALS}
LEFT["lionagi.session.observer"] = {"*": _OBSERVER}
LEFT["lionagi.session"].update(
    {
        **dict.fromkeys(
            (
                "NodeAwaitingApproval",
                "NodeCancelled",
                "NodeEscalated",
                "NodeLifecycleState",
                "NodePaused",
                "NodeQueued",
                "NodeSpawned",
                "RunEnd",
                "RunFailed",
                "RunStart",
                "Signal",
                "StructuredOutput",
                "lane_for",
            ),
            _SIGNALS,
        ),
        "SessionObserver": _OBSERVER,
        "ToolInvocation": _GATE,
        "OUTBOX": _EXCHANGE,
        **dict.fromkeys(("LoopBreak", "LoopControl", "LoopDirective"), _CONTROL),
    }
)
LEFT["lionagi.protocols.action.manager"] = {
    "ActionManager": "register tools with branch.register_tools and read them from branch.tools, which 2.0.0 has",
    **_from("lionagi", "load_mcp_tools"),
    "qualified_mcp_name": _STAYS,
}
# ADR-0162 Amendment 2: the package goes, and each name that stays has another place
LEFT["lionagi.protocols"] = {
    **_from(
        "lionagi",
        "ActionGovernanceDeniedError",
        "ActionRequest",
        "ActionResponse",
        "AssistantResponse",
        "ContextProvider",
        "ContextProviderRegistry",
        "Element",
        "EscalationRequest",
        "InMemoryStore",
        "Instruction",
        "LionTool",
        "MCPSecurityConfig",
        "MemoryItem",
        "MemoryQuery",
        "MemoryStore",
        "Message",
        "ProviderReport",
        "SpawnRequest",
        "System",
        "Tool",
    ),
    **_later("lionagi.conversation.element", "EventStatus", "Execution", "ID", "validate_order"),
    **_later(
        "lionagi.conversation.message",
        "ActionRequestContent",
        "ActionResponseContent",
        "AssistantResponseContent",
        "InstructionContent",
        "MESSAGE_FIELDS",
        "MessageContent",
        "MessageRole",
        "RoledMessage",
        "SenderRecipient",
        "SystemContent",
        "serialize_sender_recipient",
        "validate_image_url",
        "validate_sender_recipient",
    ),
    **_later("lionagi.conversation.tool", "FuncTool", "FuncToolRef", "ToolRef"),
    **dict.fromkeys(
        ("read_mcp_config", "validate_mcp_tool_admission"),
        "call lionagi.load_mcp_tools, which reads the file and checks each tool",
    ),
    **dict.fromkeys(
        ("canonical_id", "to_uuid"),
        "use ID.get_id, which takes an id, its text or an object with an id; 2.0.0 has ID in "
        "lionagi.conversation.element",
    ),
    **dict.fromkeys(
        (
            "Collective",
            "Communicatable",
            "Composable",
            "Composed",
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
}
LEFT["lionagi.protocols.action.gate"] = {"*": _GATE}
LEFT["lionagi.protocols.action.tool_hooks"] = {
    "*": _GATE,
    **_from("lionagi", "ActionGovernanceDeniedError"),
}
LEFT["lionagi.protocols.flow_requests"] = {"SPAWN_ALLOWED_OPERATIONS": _STAYS}
LEFT["lionagi.protocols.generic"].update(
    {
        **dict.fromkeys(
            ("DataLogger", "DataLoggerConfig", "Log", "LogManager", "LogManagerConfig"), _LOGS
        ),
        "redact_binary_content": _STAYS,
    }
)
LEFT["lionagi.protocols.graph"] = dict.fromkeys(("NodeConfig", "create_node"), _STAYS)
LEFT["lionagi.protocols.messages"].update(
    {
        **dict.fromkeys(("CustomParser", "CustomRenderer", "StructureFormat"), _STAYS),
        "create_message": _MAKE,
        "parse_assistant_response": "a Branch reads the answer of a model itself in 2.0.0",
        "DEFAULT_SYSTEM": _STAYS,
        "prepare_messages_for_chat": _COMPILED,
    }
)
LEFT["lionagi.ln"].update(
    {
        **dict.fromkeys(
            (
                "BcallParams",
                "DuplicateRegistryKeyError",
                "DuplicateRegistryOwnerError",
                "GENESIS_HASH",
                "LeakInfo",
                "LeakTracker",
                "Registry",
                "RegistryCompositionError",
                "RegistryEntry",
                "RegistryFragment",
                "RegistryOverride",
                "RegistryOverrideRule",
                "RegistryRecord",
                "RegistrySource",
                "RegistryValueError",
                "bcall",
                "compute_chain_hash",
                "effective_deadline",
                "get_bins",
                "json_lines_iter",
                "make_options",
                "parse_duration",
                "raise_if_non_finite",
                "short_id",
                "track_resource",
                "untrack_resource",
            ),
            _STAYS,
        ),
        # ADR-0163 D7
        "CommonMeta": "give the default and the constraints to Field of pydantic, and write int | None or list[int] as the type",
        "Operable": _FORM,
        "Spec": _FIELD,
        "ToListParams": "call to_list of lionagi.ln with the same arguments",
        **dict.fromkeys(
            (
                "cache_cancelled_exc_class",
                "cancelled_exc_classes",
                "get_cancelled_exc_class",
            ),
            "catch asyncio.CancelledError",
        ),
        "is_cancelled": "use isinstance with asyncio.CancelledError",
        **dict.fromkeys(
            (
                "non_cancel_subgroup",
                "split_cancellation",
            ),
            "use the split method of the group with asyncio.CancelledError",
        ),
        **dict.fromkeys(
            (
                "BaseExceptionGroup",
                "ExceptionGroup",
            ),
            "Python has it without an import",
        ),
        "Condition": "use asyncio.Condition",
        **dict.fromkeys(
            (
                "ConcurrencyEvent",
                "Event",
            ),
            "use asyncio.Event",
        ),
        "Queue": "use asyncio.Queue",
        "CompletionStream": "use asyncio.as_completed",
        "run_async": "use asyncio.run",
        **dict.fromkeys(
            (
                "shield",
                "shield_quietly",
            ),
            "use asyncio.shield",
        ),
        "fail_after": "use asyncio.timeout",
        "fail_at": "use asyncio.timeout_at",
        "gather": "use asyncio.gather, or asyncio.TaskGroup, which stops the others on an error",
        "sleep": "use asyncio.sleep",
        "current_time": "use the time method of asyncio.get_running_loop()",
        "maybe_await": "await the value when inspect.isawaitable says it can be",
        "move_on_at": "use asyncio.timeout_at, and catch the TimeoutError it raises",
        "race": "use asyncio.wait with return_when=asyncio.FIRST_COMPLETED",
        **dict.fromkeys(("acreate_path", "create_path"), _PATH),
        "fuzzy_validate_pydantic": "use fuzzy_validate_mapping of lionagi.ln, then model_validate of the model",
        "get_orjson_default": "use get_json_default of lionagi.ln, which 2.0.0 has",
        "retry": "write the loop, and catch what you retry on",
        "bounded_map": _EXECUTOR,
        "async_synchronized": "take the lock with async with, in the method",
        **dict.fromkeys(
            (
                "extract_types",
                "is_union_type",
                "union_members",
                "unwrap_optional",
            ),
            _UNION,
        ),
        # ADR-0119 D9
        "LazyInit": "use functools.cache on the function that makes the value",
        "UnhashableStructuralValueError": "catch TypeError, which it is in 1.x too",
        "compute_hash": "use hashlib, over what json_dumpb writes for a value that is not text or bytes",
        **dict.fromkeys(
            (
                "hash_fd",
                "hash_file",
            ),
            "use hashlib.file_digest",
        ),
        "HashAlgorithm": "give hashlib the name of the algorithm",
        "MAX_HASH_INPUT_BYTES": "compare the length with a limit of your own",
        **dict.fromkeys(
            (
                "FieldRef",
                "Filter",
                "RoleFilter",
                "SpecFilter",
                "TypeFilter",
                "all_of",
                "as_filter",
                "resolve_path",
            ),
            _CHECK,
        ),
        **dict.fromkeys(
            (
                "SigtermInterrupt",
                "sigterm_received",
                "temporary_signal_handlers",
            ),
            _SIGNAL_HANDLERS,
        ),
    }
)
LEFT["lionagi.libs"] = {
    **dict.fromkeys(
        (
            "EXACT_SECRET_FIELD_NAMES",
            "SCHEMA_MODEL_MODULE",
            "SECRET_KEY_MARKERS",
            "deep_merge",
            "deep_update",
            "extract_code_block",
            "flatten",
            "fold_field_name",
            "get_target_container",
            "is_secret_field_name",
            "load_pydantic_model_from_schema",
            "unflatten",
        ),
        _STAYS,
    ),
    **dict.fromkeys(
        (
            "DANGEROUS_CHARS",
            "GLOB_CHARS",
            "check_add_dir_safe",
            "check_add_dirs_safe",
            "check_path_safe",
            "check_paths_safe",
            "contain_path_in_root",
            "contain_paths_in_root",
            "contain_relative_path",
            "safe_join",
            "validate_name",
            "validate_path_component",
        ),
        "use contain_and_resolve of lionagi.libs.path_safety, which raises ValueError for a path outside the root",
    ),
    **dict.fromkeys(
        ("DENIED_NAMES", "is_protected_name", "resolve_workspace_path"),
        "use contain_and_resolve of lionagi.libs.path_safety, and refuse a symlink and a file such as .env yourself",
    ),
    **dict.fromkeys(
        (
            "validate_dict_kwargs_params",
            "validate_list_dict_str_keys",
            "validate_nullable_jsonvalue_field",
            "validate_same_dtype_flat_list",
            "validate_str_str_dict",
        ),
        "declare a pydantic field of that type",
    ),
    **dict.fromkeys(
        ("FALSE_VALUES", "TRUE_VALUES", "validate_boolean", "validate_boolean_field"),
        "declare a pydantic field of type bool",
    ),
    "MinimalDumper": "use a dumper of PyYAML",
    "py_json_msp": "write a dict of your own",
    **dict.fromkeys(
        ("as_readable", "format_dict"),
        "write it with json.dumps, or with minimal_yaml of lionagi.libs.schema.minimal_yaml",
    ),
    **dict.fromkeys(
        ("DARK_THEME", "LIGHT_THEME", "RICH_AVAILABLE", "in_console", "in_notebook"),
        "write one of your own",
    ),
    **dict.fromkeys(
        (
            "NUM_TYPES",
            "NUM_TYPE_LITERAL",
            "PATTERNS",
            "TYPE_MAP",
            "apply_bounds",
            "apply_precision",
            "convert_complex",
            "convert_percentage",
            "convert_special",
            "convert_type",
            "extract_numbers",
            "infer_type",
            "parse_number",
            "to_num",
            "validate_num_type",
        ),
        "find the number with a regular expression and give it to float",
    ),
    "NumericType": "write a typing.TypeVar of your own",
}
# ADR-0163 D7: the ready-made fields, by the class of `lionagi.operations.fields` each one is a field of, and what
# built a form out of fields.
LEFT["lionagi.operations"] = {
    **{
        name: f"write {declared} in a pydantic class"
        for name, declared in {
            "ACTION_REQUESTS_FIELD": "action_requests: list[ActionRequestModel]",
            "ACTION_REQUIRED_FIELD": "action_required: bool",
            "ACTION_RESPONSES_FIELD": "action_responses: list[ActionResponseModel]",
            "REASON_FIELD": "reason: Reason",
            "get_default_field": "a field of Reason, ActionRequestModel or ActionResponseModel",
        }.items()
    },
    # ADR-0163 Amendment 4
    **dict.fromkeys(
        ("INSTRUCT_FIELD", "Instruct", "LIST_INSTRUCT_FIELD_MODEL"),
        "write a pydantic class with the fields you need, and give each to the operation by its name",
    ),
    "Operative": "pass a pydantic class as response_format=",
    "Step": "call Branch.operate with reason=, actions= and a pydantic class as response_format=",
    # ADR-0163 Amendment 3
    **dict.fromkeys(
        ("JsonStructure", "Structure"),
        "pass a pydantic class as response_format=; Branch.parse reads an answer, and the rendered text of the "
        "instruction has what a model is shown",
    ),
    # ADR-0163 Amendment 1
    **{
        name: f"call Branch.{name}, with the arguments it declares"
        for name in ("ReAct", "ReActStream", "act", "communicate", "operate")
    },
    **{
        prepare: f"call Branch.{name}, with the arguments it declares"
        for prepare, name in {
            "prepare_act_kw": "act",
            "prepare_communicate_kw": "communicate",
            "prepare_operate_kw": "operate",
            "prepare_react_kw": "ReAct",
        }.items()
    },
    **dict.fromkeys(("interpret", "prepare_interpret_kw"), METHODS["Branch.interpret"]),
    "ReAct_v1": "call Branch.ReAct",
    "handle_field_models": "give the forms to Branch.operate with field_models=",
    **dict.fromkeys(
        ("ActionParam", "ChatParam", "InterpretParam", "MorphParam", "ParseParam"),
        "give the arguments by name to the method of the Branch",
    ),
    "Middle": REMOVED["operate-middle"][1],
    **dict.fromkeys(
        ("Analysis", "ReActAnalysis"), "in 2.0.0, import it from lionagi.operations.react"
    ),
    **dict.fromkeys(("legacy_fallback_text", "legacy_stream_text"), _STAYS),
}
LEFT["lionagi.operations.parse"] = {
    **_from("lionagi.operations.types", "ParseFailureKind"),
    **dict.fromkeys(
        ("parse", "prepare_parse_kws"), "call Branch.parse, with the arguments it declares"
    ),
}
# ADR-0162 Amendment 4
LEFT["lionagi.testing"] = {
    "AsyncTestHelpers": "wait with asyncio.timeout, asyncio.sleep and asyncio.gather in the test",
    "MockElement": "write a subclass of Element in the test",
    **dict.fromkeys(
        ("TestDataHelpers", "ValidationHelpers"), "write an assert, or a function of your own"
    ),
    **dict.fromkeys(
        (
            "TestDataLoader",
            "get_api_response",
            "get_conversation",
            "get_error_scenario",
            "load_test_data",
        ),
        "keep the data in a file of your own and read it with json.loads",
    ),
}
# pytest reads each name of the plugin; a fixture is said when a test asks for it
LEFT["lionagi.testing.pytest_plugin"] = {}
# ADR-0147 Amendment 3: the errors 2.0.0 does not raise
LEFT["lionagi._errors"] = {
    "CredentialMissingError": "catch ConfigurationError of the same module in 1.x; in 2.0.0 a missing key is an ExecutionError",
    "ProviderStreamError": "catch ExecutionError of the same module, which a failed call of a model raises",
    "RateLimitError": "nothing raises it in 1.x either; in 2.0.0 catch ExecutionError, whose details have the HTTP status",
    "ValidationError": "catch ValueError, which it is a kind of, or declare an error of your own",
    **dict.fromkeys(
        ("ExistsError", "ItemExistsError", "ObservationError", "ResourceError", "TimeoutError"),
        "declare an error of your own",
    ),
    "RelationError": "a flow raises OperationError of the same module",
    **dict.fromkeys(
        (
            "CLIInputRefusedError",
            "ContainmentRefusedError",
            "FailedRoundError",
            "HookRefusedError",
            "RequireHooksRefusedError",
        ),
        _STAYS,
    ),
}
LEFT["lionagi._paths"] = {
    "LionagiHomeRelativeError": (
        "catch LionagiHomeNotAbsoluteError of lionagi.settings for the settings file, or ConfigurationError "
        "of lionagi._errors for every refusal of a relative LIONAGI_HOME, in 1.x too"
    )
}
LEFT["lionagi.settings"] = dict.fromkeys(
    (
        "check_project_settings_file",
        "find_project_settings_file",
        "load_global_settings_layer",
        "load_project_settings_layer",
        "load_settings",
        "merge_settings_layers",
        "project_search_dirs",
        "project_search_root",
        "settings_layers",
    ),
    _PROJECT,
)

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
    package = str(frame.f_globals.get("__name__")).partition(".")[0]
    if (
        package == "__main__"
    ):  # a module of lionagi or the hub that `python -m` runs is still theirs
        run = str(getattr(frame.f_globals.get("__spec__"), "name", None)).partition(".")[0]
        if run == "lionagi" or run in _HUB:
            return run
    return package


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
    frame, skip = sys._getframe(2), 2
    if frame.f_code is _Leaving.__getattribute__.__code__:  # the module is one whose names are said
        frame, skip = frame.f_back, 3
    if _package(frame) not in ("_frozen_importlib", "importlib", "inspect"):
        warn_removed(key, skip=skip, **names)


def warn_method(name: str) -> None:
    """Say `METHODS[name]` at the line of the program that calls or reads the method this is called from."""
    warn_removed("method", skip=2, name=name, instead=METHODS[name])


def warn_form_method(form: type, method: str) -> None:
    """Say what pydantic has in place of `method`, at the line of the program that calls it on `form`."""
    name = f"{form.__name__}.{method}"
    warn_removed("form-method", skip=2, name=name, instead=FORM_METHODS[method])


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
        names = LEFT.get(module, {})
        if instead := names.get(name) or names.get("*"):
            return instead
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
# those of them that 2.0.0 asks in another protocol than 1.x does
_OTHER_PROTOCOL = frozenset(("gemini/chat/completions",))
# the headers 2.0.0 writes itself, and the one it sends a provider's key in where that is not `Authorization`
_WRITTEN = frozenset(
    ("accept-encoding", "connection", "content-length", "content-type", "host", "transfer-encoding")
)
# the three names 1.x takes them under, as 2.0.0 does
_HEADERS = ("headers", "extra_headers", "default_headers")
_KEY_HEADER = {"anthropic": "x-api-key", "gemini": "x-goog-api-key"}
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
    "api_key_env",
    "auth_type",
    "client_kwargs",
    "content_type",
    "endpoint_params",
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
    "allow_local_network": "imodel-local-network",
    "extra_headers": "imodel-unsent-headers",
    "headers": "imodel-unsent-headers",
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
# the variables that choose an agent's login, its server and its way to the network, none of which reaches it in
# 2.0.0 by being set
_AGENT_VARIABLES = {
    "claude_code": (
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_PROFILE",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_FOUNDRY",
        "CLAUDE_CODE_USE_VERTEX",
        "CLAUDE_CONFIG_DIR",
    ),
    "codex": ("CODEX_ACCESS_TOKEN", "CODEX_API_KEY", "CODEX_HOME"),
}
_NETWORK_VARIABLES = (
    "ALL_PROXY",
    "HTTPS_PROXY",
    "HTTP_PROXY",
    "all_proxy",
    "https_proxy",
    "http_proxy",
    "NODE_EXTRA_CA_CERTS",
    "SSL_CERT_DIR",
    "SSL_CERT_FILE",
)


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
        elif base_url and not _plain(base_url):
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
        if options.get("env") is None:
            read = _AGENT_VARIABLES[provider] + _NETWORK_VARIABLES
            if names := [name for name in read if os.environ.get(name, "").strip()]:
                say("agent-environment", names=", ".join(names), provider=provider)
    elif base_url and f"{provider}/{meta.endpoint}" in _OTHER_PROTOCOL:
        if _server(base_url) != _server(meta.base_url):
            say("imodel-base-url", provider=provider)
    elif base_url and not _plain(base_url):
        say("imodel-address")
    elif base_url and given.get("api_key") is None and _has_key(endpoint) and _overheard(base_url):
        say("imodel-plain-http", provider=provider)
    if not endpoint.is_cli and (names := _own_headers(options, provider, _has_key(endpoint))):
        say("imodel-own-header", names=", ".join(names))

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
    options = dict(config.get("kwargs") or {})
    tables = [config.get("default_headers"), *(options.pop(name, None) for name in _HEADERS)]
    if any(name.lower() != "anthropic-version" for table in tables for name in table or ()):
        warn_removed("imodel-saved-headers", passed_on=True)
    options |= {
        "openai_compatible": config.get("openai_compatible"),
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


def _check_options(
    options: Mapping[str, Any], endpoint: Any, *, call: bool = False, run: bool = False
) -> None:
    """Says what the options of a model, or with `call` of one call of it, ask for that 2.0.0 does not have."""
    say = functools.partial(warn_removed, passed_on=True)
    if options.get("cache_control") is True:
        say("cache-control")
    keys = {**_OPTIONS, "default_headers": "imodel-unsent-headers"} if call else _OPTIONS
    found = _by_key(keys, options)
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


def _plain(url: Any) -> bool:
    """Whether 2.0.0 takes an address: http or https, with no query, fragment or user in it."""
    try:
        parts = urlsplit(str(url))
        host = parts.hostname
    except ValueError:
        return False
    more = parts.query or parts.fragment or "@" in parts.netloc
    return bool(host) and not more and parts.scheme.lower() in ("http", "https")


def _overheard(url: Any) -> bool:
    """Whether what is sent to an address can be read on the way: plain http, and not to this machine."""
    import ipaddress

    parts = urlsplit(str(url))
    host = parts.hostname or ""
    if parts.scheme.lower() != "http" or host == "localhost":
        return False
    try:
        return not ipaddress.ip_address(host).is_loopback
    except ValueError:
        return True


def _has_key(endpoint: Any) -> bool:
    """Whether a request of an endpoint carries a key, and not the word that stands for none."""
    key = endpoint.config._api_key
    return bool(key) and key != "ollama_key" and not key.startswith("dummy-key")


def _own_headers(options: Mapping[str, Any], provider: str, has_key: bool) -> list[str]:
    """The headers in `options` that 2.0.0 writes itself, and so refuses from a program."""
    own = set(_WRITTEN)
    if provider == "anthropic":
        own.add("anthropic-version")
    if has_key:
        own.add(_KEY_HEADER.get(provider, "authorization"))
    tables = (options.get(name) for name in _HEADERS)
    given = {str(name) for table in tables if isinstance(table, Mapping) for name in table}
    return sorted(name for name in given if name.lower() in own)


# ------ a call of an operation

_ARGUMENTS = {
    "include_token_usage_to_model": "token-usage",
    "stream_persist": "run-files",
    "persist_dir": "run-files",
    "snapshot_dir": "run-files",
    "operative": "operate-operative",
    "exclude_fields": "operate-operative",
    "verbose_analysis": "react-verbose",
    "middle": "operate-middle",
    "instruct": "task-in-instruct",
    **dict.fromkeys(
        (
            "interpret",
            "interpret_domain",
            "interpret_kwargs",
            "interpret_model",
            "interpret_sample",
            "interpret_style",
        ),
        "react-interpret",
    ),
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
    if operation == "interpret":  # it leaves whole
        name = "Branch.interpret"
        warn_removed("method", passed_on=True, name=name, instead=METHODS[name])
        return
    given = {**given, **arguments}
    # arguments of the calls it makes
    if isinstance(nested := given.get("response_kwargs"), Mapping):
        given = {**nested, **given}
    found = _by_key(
        _ARGUMENTS, {name: value or None for name, value in given.items() if name in _ARGUMENTS}
    )
    if operation in ("ReAct", "ReActStream") and given.get("verbose_action"):
        found.setdefault("react-verbose", []).append("verbose_action")
    for key, names in found.items():
        warn_removed(key, passed_on=True, names=_shown(names), operation=operation)
    reads = operation not in ("chat", "chat_and_record", "run") and not given.get("skip_validation")
    if reads and _is_schema(given.get("response_format") or given.get("request_type")):
        warn_removed("form-schema", passed_on=True, operation=operation)
    for name in ("imodel", "chat_model", "analysis_model"):
        if (model := given.get(name)) is not None:
            break
    else:
        model = branch._imodel_manager.chat
    endpoint = getattr(model, "__dict__", {}).get("endpoint")
    if endpoint is not None:
        known = _named_arguments(type(branch))
        options = {n: v for n, v in given.items() if n not in known and n not in _ARGUMENTS}
        _check_options(options, endpoint, call=True, run=operation == "run")


# what a JSON schema of an object or a list says beside its `type`, never as a text
_SCHEMA_WORDS = (
    *("properties", "required", "additionalProperties", "patternProperties", "propertyNames"),
    *("minProperties", "maxProperties", "items", "prefixItems", "minItems", "maxItems"),
)


def _is_schema(form: Any) -> bool:
    if not isinstance(form, dict):
        return False
    if not form.keys().isdisjoint(("$schema", "$ref", "$defs")):
        return True
    kind = form.get("type")
    if kind == "json_schema":  # as the provider's own argument has it, of either of its two APIs
        return "json_schema" in form or isinstance(form.get("schema"), dict)
    if isinstance(kind, list):  # one that may be null
        kind = next((one for one in kind if one in ("object", "array")), "")
    if kind in ("object", "array", "json_object") and len(form) == 1:
        return True
    if any(isinstance(form.get(word), list) for word in ("allOf", "anyOf", "oneOf")):
        return True
    if kind is None:  # the type may be left out
        return isinstance(form.get("properties"), dict) and isinstance(form.get("required"), list)
    return kind in ("object", "array") and any(
        not isinstance(form.get(word, ""), str) for word in _SCHEMA_WORDS
    )


def check_branch(given: Mapping[str, Any]) -> None:
    """Says what a program gives a new Branch that 2.0.0 does not have. A Branch that is loaded gives it to itself."""
    names = [name for name in ("log_config", "logs") if given.get(name) is not None]
    if names:
        warn_removed("branch-logs", skip=2, names=_shown(names))
    if given.get("use_lion_system_message"):
        warn_removed("lion-system-message", skip=2)


def check_log_settings() -> None:
    """Says the settings of the logs that are set where a program makes a Branch, which reads them."""
    from lionagi.config import settings

    names = sorted(name for name in settings.model_fields_set if name.startswith("LOG_"))
    if names:
        warn_removed("log-settings", passed_on=True, names=", ".join(names))


def check_observed(keys: Iterable[Any]) -> None:
    """Says Session.observe, and what to hear in place of the class of a model call."""
    if any(
        isinstance(key, type)
        and key.__name__ == "APICalling"
        and key.__module__.startswith("lionagi.")
        for key in keys
    ):
        warn_removed("observe-call", skip=2)
    else:
        warn_removed("method", skip=2, name="Session.observe", instead=METHODS["Session.observe"])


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
