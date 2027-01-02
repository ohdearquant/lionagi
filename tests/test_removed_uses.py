# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""What lionagi 2.0.0 removes is said by 1.x, once, at the line of the program that uses it.

Each function in ``USES`` is a small program with one such use, on the line marked ``# said``. The programs of
``KEPT`` use none, and hear nothing.
"""

import asyncio
import contextlib
import importlib
import importlib.util
import inspect
import json
import linecache
import os
import pickle
import pkgutil
import subprocess
import sys
import tempfile
import typing
import warnings
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import anyio
import pytest
from pydantic import BaseModel, SecretStr, model_validator

import lionagi
from lionagi import Branch, Session, _removed, iModel
from lionagi._deprecation import REMOVAL_RELEASE
from lionagi._removed import LEFT, MANAGER_METHODS, REMOVED, unwarned
from lionagi.adapters import AdapterError, JsonAdapter
from lionagi.config import AppSettings, settings
from lionagi.hooks import HookBus, HookPoint
from lionagi.libs.schema.function_to_schema import FunctionSchema
from lionagi.ln.concurrency import CapacityLimiter, create_task_group
from lionagi.ln.types import Operable, Spec
from lionagi.operations.fields import Reason
from lionagi.operations.node import Operation
from lionagi.operations.operate.operative import Operative
from lionagi.operations.operate.step import Step
from lionagi.plugins.registry import PluginRegistry
from lionagi.protocols.action.manager import ActionManager
from lionagi.protocols.action.tool import Tool
from lionagi.protocols.generic.element import Element
from lionagi.protocols.generic.event import EventStatus
from lionagi.protocols.generic.log import Log
from lionagi.protocols.generic.pile import Pile
from lionagi.protocols.generic.progression import Progression, prog
from lionagi.protocols.graph.edge import Edge
from lionagi.protocols.graph.graph import Graph
from lionagi.protocols.graph.node import Node
from lionagi.protocols.graph.node_factory import NodeConfig
from lionagi.protocols.messages.action_request import ActionRequestContent
from lionagi.protocols.messages.action_response import ActionResponseContent
from lionagi.protocols.messages.instruction import InstructionContent
from lionagi.protocols.messages.message import Message
from lionagi.service.connections import (
    Endpoint,
    EndpointConfig,
    MCPConnectionPool,
    create_mcp_tool,
    match_endpoint,
)
from lionagi.service.connections.api_calling import APICalling
from lionagi.service.connections.registry import EndpointRegistry, register_endpoint
from lionagi.service.hooks import HookRegistry
from lionagi.service.resilience import RetryConfig
from lionagi.service.token_budget import get_token_budget, lookup_context_window
from lionagi.testing import TestBranch, scripted_imodel

try:
    from lionagi.service.connections import compose_provider_catalog
    from lionhub.providers import get_provider_manifest
except ImportError:
    get_provider_manifest = None

needs_hub = pytest.mark.skipif(
    get_provider_manifest is None, reason="the providers of 1.x are lionhub's"
)

KEY = "a.made.up.key"
HERE = "https://server.example/v1"
OPENAI = {"provider": "openai", "model": "m", "api_key": KEY}
MINE = {**OPENAI, "provider": "mine"}
CLAUDE = {"provider": "claude_code", "model": "sonnet"}
SCRIPTED = {"provider": "scripted", "model": "m"}
MESSAGES = [{"role": "user", "content": "hi"}]
USES: list = []
KEPT: list = []


@pytest.fixture(autouse=True)
def _no_variable_of_an_agent(monkeypatch):
    """What the machine that runs the tests has set is not said in them."""
    for names in (*_removed._AGENT_VARIABLES.values(), _removed._NETWORK_VARIABLES):
        for name in names:
            monkeypatch.delenv(name, raising=False)


def use(key, *, hub=False, **names):
    """A program whose line marked `# said` uses what `REMOVED[key]` says, with `names` filled in."""

    def add(program):
        marks = [needs_hub] if hub else []
        USES.append(pytest.param(key, names, program, id=program.__name__, marks=marks))
        return program

    return add


def kept(program=None, *, hub=False):
    if program is None:
        return lambda program: kept(program, hub=hub)
    marks = [needs_hub] if hub else []
    KEPT.append(pytest.param(program, id=program.__name__, marks=marks))
    return program


def heard(program):
    """What a program is told of 2.0.0's removals while it runs."""
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        result = program()
        if inspect.iscoroutine(result):
            asyncio.run(result)
    return [w for w in caught if f"lionagi {REMOVAL_RELEASE} removes " in str(w.message)]


def text(content):
    return {"type": "text", "content": content}


def calls(name, **arguments):
    """An answer that asks for one call of a tool."""
    asked = [{"function": name, "arguments": arguments}]
    return text(json.dumps({"action_required": True, "action_requests": asked}))


def a_branch(*answers, **kwargs):
    return TestBranch.from_responses(list(answers) or [text("hello")], **kwargs)


def a_model(*answers):
    return scripted_imodel(list(answers) or [text("hello")])


def a_catalog():
    return compose_provider_catalog(get_provider_manifest())


def an_endpoint():
    return Endpoint(
        EndpointConfig(
            name="mine", provider="mine", endpoint="chat/completions", base_url=HERE, api_key=KEY
        )
    )


def add(a: int) -> int:
    """Adds one."""
    return a + 1


def drop(a: int) -> int:
    """Drops one."""
    return a - 1


# ------ a model


@use("imodel-call", name="invoke")
async def invoking_a_model():
    await a_model().invoke(messages=MESSAGES)  # said


@use("imodel-call", name="stream")
async def streaming_a_model():
    async for _ in a_model().stream(messages=MESSAGES):  # said
        pass


@use("imodel-call", name="create_event")
async def making_an_event():
    await a_model().create_event(messages=MESSAGES)  # said


@use("imodel-call", name="create_api_calling")
def making_a_call():
    a_model().create_api_calling(messages=MESSAGES)  # said


@use("imodel-call", name="process_chunk")
async def processing_a_chunk():
    await a_model().process_chunk("a chunk")  # said


@use("imodel-limits", names="interval=, limit_requests=")
def limiting_requests():
    iModel(**SCRIPTED, interval=1, limit_requests=3)  # said


@use("imodel-hooks", names="hook_registry=, exit_hook=")
def hooks_of_a_model():
    hooks = HookRegistry()
    iModel(**SCRIPTED, hook_registry=hooks, exit_hook=True)  # said


@use("account-routing", hub=True)
def a_model_of_many_accounts():
    accounts = '[{"name": "a", "key_env": "KEY_OF_A", "budget_usd": "5"}]'
    with mock.patch("lionagi.config.settings", AppSettings(ANTHROPIC_ACCOUNTS=accounts)):
        iModel(provider="anthropic", model="m")  # said


def a_noted_graph():
    from lionagi import Builder

    async def note():
        return "noted"

    session, builder = Session(default_branch=a_branch()), Builder()
    session.register_operation("note", note)
    builder.add_operation("note")
    return session, builder.get_graph()


@use("flow-loop", library="trio")
def a_flow_under_trio():
    session, graph = a_noted_graph()

    async def main():
        done = await session.flow(graph)  # said
        assert [*done["operation_results"].values()] == ["noted"]

    anyio.run(main, backend="trio")


@use("flow-loop", library="trio")
def a_streamed_flow_under_trio():
    session, graph = a_noted_graph()

    async def main():
        events = session.flow_stream(graph)
        assert len([event async for event in events]) == 1  # said

    anyio.run(main, backend="trio")


@use("imodel-chunks", names="streaming_process_func=")
def a_function_for_chunks():
    iModel(**SCRIPTED, streaming_process_func=print)  # said


@use("imodel-chunks", names="process_chunk")
def a_method_for_chunks():
    class Mine(iModel):
        async def process_chunk(self, chunk):
            return chunk

    Mine(provider="scripted", model="m")  # said


@use("imodel-endpoint", name="iModel(endpoint=) with an Endpoint")
def a_model_from_an_endpoint():
    endpoint = an_endpoint()
    iModel(endpoint=endpoint, model="m")  # said


@use("imodel-endpoint", name="match_endpoint")
def matching_an_endpoint():
    match_endpoint("scripted", "")  # said


@use("imodel-catalog", hub=True)
def a_catalog_for_a_model():
    catalog = a_catalog()
    iModel(**OPENAI, provider_catalog=catalog)  # said


@use("imodel-catalog", hub=True)
def a_catalog_for_a_saved_model():
    catalog = a_catalog()
    saved = iModel(**OPENAI).to_dict()
    iModel.from_dict(saved, provider_catalog=catalog)  # said


@use("imodel-catalog", hub=True)
def a_catalog_for_a_saved_branch():
    catalog = a_catalog()
    saved = Branch(chat_model=iModel(**OPENAI)).to_dict()
    Branch.from_dict(saved, provider_catalog=catalog)  # said


@use("imodel-web", hub=True, provider="exa")
def a_search_as_a_model():
    iModel(provider="exa", endpoint="search", api_key=KEY)  # said


@use("imodel-media", hub=True, provider="openai", endpoint="embeddings")
def embeddings_as_a_model():
    iModel(provider="openai", endpoint="embeddings", model="m", api_key=KEY)  # said


@use("imodel-agents", hub=True, provider="pi")
def another_command_line_agent():
    iModel(provider="pi", model="m")  # said


@use("imodel-provider", hub=True, provider="lattice")
def a_provider_2_0_does_not_have():
    iModel(provider="lattice", model="m")  # said


@use("imodel-provider", hub=True, provider="a-plugin")
def a_provider_a_plugin_registers():
    class Theirs(Endpoint):
        pass

    EndpointRegistry.list_providers()
    register_endpoint("a-plugin", "chat/completions", base_url=HERE)(Theirs)
    try:
        iModel(provider="a-plugin", model="m", api_key=KEY)  # said
    finally:
        with EndpointRegistry._lock:
            entries = [e for e in EndpointRegistry._entries if e.cls is Theirs]
            EndpointRegistry._remove_entries(entries)


@use("imodel-base-url", hub=True, provider="gemini")
def a_gateway_for_gemini():
    iModel(provider="gemini", model="m", api_key=KEY, base_url=HERE)  # said


@kept(hub=True)
def a_gateway_for_any_other_provider():
    for provider, endpoint in (
        ("anthropic", "messages"),
        ("openai", "responses"),
        ("groq", "chat"),
    ):
        iModel(provider=provider, endpoint=endpoint, model="m", api_key=KEY, base_url=HERE)


@use("imodel-connection", hub=True, names="client_kwargs=")
def a_setting_of_the_connection():
    setting = {"trust_env": False}
    iModel(**OPENAI, client_kwargs=setting)  # said


@kept(hub=True)
def headers_of_a_model():
    iModel(**OPENAI, default_headers={"x-team": "one"})


@use("imodel-unsent-headers", hub=True, names="extra_headers=, headers=")
def headers_that_are_not_sent():
    team, trace = {"x-team": "one"}, {"x-trace": "7"}
    iModel(**OPENAI, extra_headers=team, headers=trace)  # said


@use("imodel-unsent-headers", hub=True, names="default_headers=")
async def headers_of_one_call():
    branch, trace = Branch(chat_model=iModel(**OPENAI)), {"x-trace": "7"}
    with mock.patch.object(iModel, "invoke", side_effect=LookupError):
        with contextlib.suppress(LookupError):
            await branch.chat("hi", default_headers=trace)  # said


@use("imodel-own-header", hub=True, names="Authorization, Content-Type")
def a_header_that_2_0_writes():
    headers = {"Authorization": "Bearer a.made.up.key", "Content-Type": "x", "x-team": "one"}
    iModel(**OPENAI, default_headers=headers)  # said


@use("imodel-saved-headers", hub=True)
def a_saved_model_with_headers():
    saved = iModel(**OPENAI, default_headers={"x-team": "one"}).to_dict()
    iModel.from_dict(saved)  # said


@use("imodel-connection", hub=True, names="auth_type=")
def a_saved_model_that_signs_in_its_own_way():
    given = {"provider": "mine", "model": "m", "api_key": KEY, "base_url": HERE}
    with unwarned():
        saved = iModel(**given, openai_compatible=True, auth_type="x-api-key").to_dict()
    iModel.from_dict(saved)  # said


@use("imodel-local-network", hub=True)
def a_saved_model_on_the_local_network():
    saved = iModel(**OPENAI).to_dict()
    iModel.from_dict(saved, allow_local_network=True)  # said


@use("imodel-retries", hub=True, names="retry_config=")
def a_retry_policy():
    policy = RetryConfig(max_retries=2)
    iModel(**OPENAI, retry_config=policy)  # said


@use("imodel-path", hub=True)
def another_path_of_a_server():
    where = {"base_url": HERE, "endpoint": "custom/path"}
    iModel(**MINE, openai_compatible=True, **where)  # said


@use("imodel-address", hub=True)
def an_address_with_a_query():
    where = {"base_url": f"{HERE}?version=1"}
    iModel(**MINE, openai_compatible=True, **where)  # said


@use("imodel-plain-http", hub=True, provider="groq")
def a_providers_own_key_over_plain_http():
    with mock.patch.dict(settings.__dict__, GROQ_API_KEY=SecretStr(KEY)):
        iModel(provider="groq", model="m", base_url="http://gateway.example/v1")  # said


@kept(hub=True)
def a_server_over_plain_http():
    for where in (
        "http://gateway.example/v1",
        "http://10.0.0.5:8000/v1",
        "http://localhost:8000/v1",
    ):
        iModel(**OPENAI, base_url=where)
        iModel(**MINE, openai_compatible=True, base_url=where)


@use("imodel-fallback", hub=True, provider="'mine'")
def a_server_by_its_address_alone():
    iModel(**MINE, base_url=HERE)  # said


@use("imodel-unnamed", hub=True, provider="groq")
def a_model_without_a_name():
    iModel(provider="groq", api_key=KEY)  # said


@use("agent-option", hub=True, names="permission_mode=", provider="claude_code")
def an_option_of_an_agent():
    iModel(**CLAUDE, permission_mode="plan")  # said


@use("agent-option", hub=True, names="retry_config=", provider="claude_code")
def a_retry_policy_of_an_agent():
    iModel(**CLAUDE, retry_config=RetryConfig())  # said


@use("agent-setting", hub=True, names="api_key=", provider="claude_code")
def a_key_for_an_agent():
    iModel(**CLAUDE, api_key=KEY)  # said


@use("agent-environment", hub=True, names="CLAUDE_CONFIG_DIR, HTTPS_PROXY", provider="claude_code")
def an_agent_that_inherits_its_login():
    theirs = {"CODEX_HOME": "there"}  # of another agent
    with mock.patch.dict(os.environ, CLAUDE_CONFIG_DIR="here", HTTPS_PROXY=HERE, **theirs):
        iModel(**CLAUDE)  # said


@use("agent-environment", hub=True, names="CODEX_HOME", provider="codex")
def an_agent_with_a_home_of_its_own():
    theirs = {"CLAUDE_CONFIG_DIR": "there"}
    with mock.patch.dict(os.environ, CODEX_HOME="here", **theirs):
        iModel(provider="codex", model="m")  # said


@kept(hub=True)
def an_agent_given_its_environment():
    with mock.patch.dict(os.environ, CLAUDE_CONFIG_DIR="here"):
        iModel(**CLAUDE, env={"HOME": "/", "PATH": "/bin", "CLAUDE_CONFIG_DIR": "here"})


@kept(hub=True)
def an_agent_that_inherits_nothing_it_signs_in_with():
    with mock.patch.dict(os.environ, CLAUDE_CONFIG_DIR="", CODEX_HOME="there", OPENAI_API_KEY=KEY):
        iModel(**CLAUDE)


@kept(hub=True)
def a_model_that_is_no_agent():
    with mock.patch.dict(os.environ, HTTPS_PROXY=HERE):
        iModel(**OPENAI)


@use("branch-to-json")
def a_branch_as_text():
    a_branch().to_json()  # said


@kept
def a_branch_as_a_dict_or_its_fields_as_text():
    branch = a_branch()
    branch.to_dict(mode="json")
    branch.to_dict(mode="db")
    branch.model_dump_json()


@use("imodel-attribute", name="endpoint")
def the_endpoint_of_a_model():
    a_model().endpoint  # said


@use("imodel-attribute", name="hook_registry")
def setting_the_hooks_of_a_model():
    a_model().hook_registry = HookRegistry()  # said


@use("imodel-attribute", name="exit_hook")
def deleting_an_attribute_of_a_model():
    del a_model().exit_hook  # said


@use("imodel-attribute", name="request_options")
def the_request_of_a_model():
    a_model().request_options  # said


@use("imodel-attribute", name="provider_session_id")
def the_session_of_a_model():
    a_model().provider_session_id  # said


@use("imodel-to-dict", names="include_request_options=, include_processor_config=")
def arguments_of_to_dict():
    a_model().to_dict(include_request_options=False, include_processor_config=True)  # said


@use("cache-control", hub=True)
def keeping_replies():
    iModel(**OPENAI, cache_control=True)  # said


@use("share-session")
def sharing_a_session():
    a_model().copy(share_session=True)  # said


@use("context-window", hub=True, names="lookup_context_window")
def looking_up_a_window():
    lookup_context_window("gpt-4.1")  # said


@use("context-window", hub=True, names="get_token_budget")
def the_budget_of_a_branch():
    branch = a_branch()
    get_token_budget(branch)  # said


# ------ a branch


@use("branch-acts")
def the_acts_of_a_branch():
    a_branch().acts  # said


@use("action-manager")
def an_action_manager():
    ActionManager()  # said


@use("branch-connect")
def connecting_a_model():
    branch, model = a_branch(), a_model()
    branch.connect(imodel=model, name="ask")  # said


@use("token-usage")
async def telling_the_model_its_usage():
    await a_branch().chat("hi", include_token_usage_to_model=True)  # said


@use("token-usage")
async def telling_it_in_a_recorded_chat():
    await a_branch().chat_and_record("hi", include_token_usage_to_model=True)  # said


@use("cache-control")
async def keeping_the_reply_of_communicate():
    await a_branch().communicate("hi", cache_control=True)  # said


@use("cache-control")
async def keeping_the_reply_of_a_call_it_makes():
    branch = a_branch(text('{"analysis": "one", "extension_needed": false}'), text("done"))
    await branch.ReAct(instruction="go", response_kwargs={"cache_control": True})  # said


@use("cache-control")
async def keeping_one_reply():
    await a_branch().chat("hi", cache_control=True)  # said


A_TASK = LEFT["lionagi.operations"]["Instruct"]


@use("task-in-instruct", names="instruct=", operation="operate")
async def a_task_in_one_object():
    await a_branch().operate(instruct={"instruction": "go"})  # said


@use("task-in-instruct", names="instruct=", operation="ReAct")
async def a_task_in_one_object_by_its_place():
    branch = a_branch(text('{"analysis": "one", "extension_needed": false}'), text("done"))
    await branch.ReAct({"instruction": "go"})  # said


@use("task-in-instruct", names="instruct=", operation="ReActStream")
async def a_task_in_one_object_as_it_goes():
    branch = a_branch(text('{"analysis": "one", "extension_needed": false}'), text("done"))
    async for _ in branch.ReActStream({"instruction": "go"}):  # said
        pass


INTERPRETS = {"operation": "ReAct"}


@use("react-interpret", names="interpret=", **INTERPRETS)
async def asking_for_a_clearer_prompt():
    branch = a_branch(
        text("clearer"), text('{"analysis": "one", "extension_needed": false}'), text("done")
    )
    await branch.ReAct(instruction="go", interpret=True)  # said


@use("react-interpret", names="interpret=, interpret_domain=, interpret_style=", **INTERPRETS)
async def asking_for_a_clearer_prompt_of_a_kind():
    branch = a_branch(
        text("clearer"), text('{"analysis": "one", "extension_needed": false}'), text("done")
    )
    how = {"interpret_domain": "law", "interpret_style": "short"}
    await branch.ReAct(instruction="go", interpret=True, **how)  # said


@use(
    "react-interpret",
    names="interpret=, interpret_sample=, interpret_model=, interpret_kwargs=",
    operation="ReActStream",
)
async def asking_for_a_clearer_prompt_as_it_goes():
    branch = a_branch(text('{"analysis": "one", "extension_needed": false}'), text("done"))
    how = {"interpret_model": a_model(), "interpret_sample": "so", "interpret_kwargs": {"n": 1}}
    async for _ in branch.ReActStream(instruction="go", interpret=True, **how):  # said
        pass


@use("method", name="Branch.interpret", instead=_removed.METHODS["Branch.interpret"])
async def an_operation_that_leaves_by_its_name():
    session = Session(default_branch=a_branch())
    await session.run_operation("interpret", text="go")  # said


@use("operate-middle", names="middle=", operation="operate")
async def a_middle_of_its_own():
    async def middle(branch, instruction, *_, **__):
        return "answered"

    await a_branch().operate(instruction="go", middle=middle)  # said


A_SCHEMA = {"type": "object", "properties": {"total": {"type": "integer"}}}


@use("form-schema", operation="operate")
async def a_json_schema_as_the_form():
    branch = a_branch(text('{"total": 3}'))
    await branch.operate(instruction="go", response_format=A_SCHEMA)  # said


@use("form-schema", operation="parse")
async def a_json_schema_as_the_form_of_a_text():
    wrapped = {"type": "json_schema", "json_schema": {"schema": A_SCHEMA}}
    await a_branch().parse('{"type": 1, "json_schema": 2}', response_format=wrapped)  # said


@use("form-schema", operation="communicate")
async def a_json_schema_that_names_no_properties():
    closed = {"type": "object", "additionalProperties": False}
    branch = a_branch(text('{"type": 1, "additionalProperties": 2}'))
    await branch.communicate("go", response_format=closed)  # said


@use("form-schema", operation="communicate")
async def a_json_schema_of_either_form():
    either = {"anyOf": [A_SCHEMA, {"type": "object"}]}
    await a_branch(text('{"anyOf": 1}')).communicate("go", response_format=either)  # said


@use("form-schema", operation="communicate")
async def a_json_schema_without_its_type():
    untyped = {"properties": {"total": {"type": "integer"}}, "required": ["total"]}
    answer = text('{"properties": 1, "required": 2}')
    await a_branch(answer).communicate("go", response_format=untyped)  # said


@use("form-schema", operation="communicate")
async def a_json_schema_that_may_be_null():
    nullable = {**A_SCHEMA, "type": ["object", "null"]}
    await a_branch(text('{"type": 1}')).communicate("go", response_format=nullable)  # said


@use("form-schema", operation="communicate")
async def a_json_schema_with_its_name_beside_it():
    flat = {"type": "json_schema", "name": "q", "schema": A_SCHEMA}
    await a_branch(text('{"name": 1}')).communicate("go", response_format=flat)  # said


@use("instruction-structure")
def the_structure_of_an_instruction():
    InstructionContent(instruction="go", structure="json")  # said


@use("instruction-structure")
def the_structure_of_an_instruction_as_data():
    InstructionContent.from_dict({"instruction": "go", "structure": "json"})  # said


@use("branch-logs", names="log_config=, logs=")
def logs_of_a_branch():
    logs = [Log(content={"function": "add"})]
    Branch(chat_model=a_model(), log_config={"auto_save_on_exit": False}, logs=logs)  # said


@use("branch-logs", names="log_config=")
def logs_of_a_branch_a_session_makes():
    session = Session(default_branch=a_branch())
    session.new_branch(chat_model=a_model(), log_config={"auto_save_on_exit": False})  # said


@use("lion-system-message")
def the_prompt_of_lionagis_own():
    Branch(chat_model=a_model(), system="Be short.", use_lion_system_message=True)  # said


@use("log-settings", names="LOG_CAPACITY, LOG_PERSIST_DIR")
def the_settings_of_the_logs():
    given = AppSettings(LOG_PERSIST_DIR=None, LOG_CAPACITY=5)
    with (
        mock.patch("lionagi.config.settings", given),
        mock.patch("lionagi.session.branch.settings", given),
    ):
        Branch(chat_model=a_model())  # said


@use("branch-to-dict", names="include_logs=")
def saving_without_the_logs():
    a_branch().to_dict(include_logs=False)  # said


@use(
    "branch-to-dict",
    names="include_request_options=, include_log_config=, include_processor_config=",
)
def saving_what_only_1_x_has():
    more = ("include_request_options", "include_log_config", "include_processor_config")
    a_branch().to_dict(**dict.fromkeys(more, True))  # said


@use("run-own-tools")
async def watching_an_agent_use_its_tools():
    used = {"type": "tool_use", "tool_name": "look", "tool_id": "1", "tool_input": {}}
    done = {"type": "tool_result", "tool_id": "1", "tool_output": "seen"}
    again = [used | {"tool_id": "2"}, done | {"tool_id": "2"}, {"type": "text", "content": "ok"}]
    branch = a_branch({"type": "stream", "chunks": [used, done, *again]})
    async for _ in branch.run("go"):  # said
        pass


@use("run-files", names="stream_persist=, persist_dir=", operation="run")
async def files_of_a_run():
    branch = a_branch()
    with tempfile.TemporaryDirectory() as where:
        async for _ in branch.run("go", stream_persist=True, persist_dir=where):  # said
            pass


@use("run-files", names="stream_persist=, persist_dir=", operation="operate")
async def files_of_operate():
    branch = a_branch()
    with tempfile.TemporaryDirectory() as where:
        await branch.operate(instruction="go", stream_persist=True, persist_dir=where)  # said


@use("run-timeouts", names="liveness_timeout=, idle_timeout=")
async def timeouts_of_a_run():
    async for _ in a_branch().run("go", liveness_timeout=5, idle_timeout=5):  # said
        pass


@use("operate-operative", names="exclude_fields=", operation="operate")
async def leaving_fields_out():
    await a_branch().operate(instruction="go", exclude_fields=["reason"])  # said


@use("operate-operative", names="exclude_fields=", operation="operate")
async def an_operation_by_its_name():
    session = Session(default_branch=a_branch())
    await session.run_operation("operate", instruction="go", exclude_fields=["reason"])  # said


@use("react-verbose", names="verbose_analysis=", operation="ReAct")
async def a_verbose_analysis():
    branch = a_branch(text('{"analysis": "one", "extension_needed": false}'), text("done"))
    await branch.ReAct(instruction="go", verbose_analysis=True)  # said


@use("operation-module", name="RunParam", method="run")
def the_parameters_of_a_run():
    from lionagi.operations.types import RunParam

    RunParam()  # said


@use("operation-module", name="run", method="run")
async def the_function_of_a_run():
    from lionagi.operations.run.run import run
    from lionagi.operations.types import RunParam

    branch = a_branch()
    with unwarned():
        param = RunParam()
    async for _ in run(branch, "go", param):  # said
        pass


@use("operate-middle", names="middle=", operation="operate")
async def a_run_as_the_middle_of_operate():
    from lionagi.operations.run.run import run_and_collect

    await a_branch().operate(instruction="go", middle=run_and_collect)  # said


@use("operation-module", name="chat", method="chat")
async def the_function_of_a_chat():
    from lionagi.operations.chat.chat import chat

    with unwarned():
        from lionagi.operations.types import ChatParam
    branch = a_branch()
    await chat(branch, "hi", ChatParam())  # said


# ------ a tool


@use("tool-signature", function="total", why="takes *numbers")
def a_tool_of_any_number():
    def total(*numbers: int) -> int:
        """Adds."""
        return sum(numbers)

    a_branch().register_tools(total)  # said


@use("tool-annotations", function="look", why="annotation of at cannot be resolved")
def a_tool_without_its_types():
    def look(name: "Branch", at: "Nowhere") -> str:  # noqa: F821
        """Looks."""

    a_branch().register_tools(look)  # said


@use("tool-annotations", function="look", why="annotation of its result cannot be resolved")
def a_tool_without_the_type_of_its_result():
    def look(at: str) -> "Nowhere":  # noqa: F821
        """Looks."""

    a_branch().register_tools(look)  # said


@use("tool-annotations", function="look", why="annotation of at cannot be written as a JSON schema")
def a_tool_of_a_type_without_a_schema():
    def look(name: str, at: HookBus = None) -> str:
        """Looks."""

    a_branch().register_tools(look)  # said


@use("tool-annotations", function="look", why="annotation of at cannot be written as a JSON schema")
def a_tool_that_takes_a_function():
    def look(at: Callable) -> str:
        """Looks."""
        return ""

    a_branch().register_tools(look)  # said


@use("tool-processors", names="preprocessor=")
def a_tool_with_a_processor():
    branch, tool = a_branch(), Tool(func_callable=add, preprocessor=dict)
    branch.register_tools(tool)  # said


@use("tool-arguments", function="add", names="a")
async def arguments_a_tool_does_not_take():
    def add(a: list[int]) -> str:
        """Adds."""
        return str(a)

    branch = a_branch(calls("add", a="one"), tools=[add])
    await branch.operate(instruction="go", actions=True)  # said


class Point(BaseModel):
    x: int
    y: int


@use("tool-arguments", function="look", names="at")
async def an_argument_with_a_part_left_out():
    def look(at: Point) -> str:
        """Looks."""
        return ""

    branch = a_branch(tools=[look])
    await branch.act({"function": "look", "arguments": {"at": {"x": 1}}})  # said


@use("tool-not-offered", function="drop")
async def a_tool_the_model_was_not_offered():
    branch = a_branch(calls("drop", a=1), tools=[add, drop])
    await branch.operate(instruction="go", actions=True, tools=["add"])  # said


# ------ an MCP server


class _Client:
    """In the place of fastmcp's client: a server with one tool, at any address."""

    def __init__(self, where):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        pass

    def is_connected(self):
        return True

    async def list_tools(self):
        schema = {"type": "object", "properties": {"at": {"type": "integer"}}, "required": ["at"]}
        return [SimpleNamespace(name="look", description="Looks.", inputSchema=schema)]


@asynccontextmanager
async def a_server(path):
    """The file that names a server at this path of an address, while there is one."""
    fastmcp = SimpleNamespace(Client=_Client)
    with tempfile.TemporaryDirectory() as folder, mock.patch.dict(sys.modules, fastmcp=fastmcp):
        file = Path(folder, ".mcp.json")
        file.write_text(
            json.dumps({"mcpServers": {"one": {"url": f"https://server.example{path}"}}})
        )
        try:
            yield str(file)
        finally:
            with unwarned():
                await MCPConnectionPool.cleanup()


@use("mcp-sse")
async def a_server_that_sends_events():
    async with a_server("/sse") as file:
        await lionagi.load_mcp_tools(file, mcp_security=lionagi.MCPSecurityConfig.trusted())  # said


@use("mcp-connections")
def more_connections_to_a_server():
    lionagi.MCPSecurityConfig(allow_urls=True, max_connections_per_server=2)  # said


_RUNS = "it runs any command a model writes"


def _a_tool(name, description, **properties):
    properties = properties or {"do": {"enum": ["status", "restart"]}}
    schema = {"type": "object", "properties": properties, "additionalProperties": False}
    tool = SimpleNamespace(name=name, description=description, inputSchema=schema)
    return mock.patch.object(_Client, "list_tools", mock.AsyncMock(return_value=[tool]))


@use("mcp-shell", name="mcp__one__exec", why=f"by its name {_RUNS}")
async def a_tool_of_a_server_with_the_name_of_a_shell():
    async with a_server("/mcp") as file:
        with _a_tool("exec", "Restarts it."):
            policy = lionagi.MCPSecurityConfig.trusted()
            await lionagi.load_mcp_tools(file, mcp_security=policy)  # said


@use("mcp-shell", name="mcp__one__manage", why=f"by its description {_RUNS}")
async def a_tool_of_a_server_that_says_it_runs_commands():
    async with a_server("/mcp") as file:
        with _a_tool("manage", "Execute shell commands on the host."):
            policy = lionagi.MCPSecurityConfig.trusted()
            await lionagi.load_mcp_tools(file, mcp_security=policy)  # said


@use("mcp-shell", name="mcp__one__manage", why=f"by what it takes (cmd_line) {_RUNS}")
async def a_tool_of_a_server_that_takes_a_command():
    async with a_server("/mcp") as file:
        with _a_tool("manage", "Restarts it.", cmdLine={"type": "string"}):
            policy = lionagi.MCPSecurityConfig.trusted()
            await lionagi.load_mcp_tools(file, mcp_security=policy)  # said


@use("mcp-descriptor")
def a_server_as_a_tool():
    a_branch().register_tools({"look": {"command": "a-server"}})  # said


@use("mcp-descriptor")
def a_tool_that_describes_a_server():
    a_branch().register_tools(Tool(mcp_config={"look": {"command": "a-server"}}))  # said


@use("mcp-pool", name="MCPConnectionPool.set_security_config")
def a_policy_for_the_whole_process():
    MCPConnectionPool.set_security_config(MCPConnectionPool._security)  # said


@use("mcp-pool", name="MCPConnectionPool.load_config")
async def servers_for_the_whole_process():
    async with a_server("/mcp") as file:
        MCPConnectionPool.load_config(file)  # said


@use("mcp-pool", name="MCPConnectionPool.get_client")
async def a_client_of_the_pool():
    async with a_server("/mcp"):
        given = {"url": "https://server.example/mcp"}
        await MCPConnectionPool.get_client(given, lionagi.MCPSecurityConfig.trusted())  # said


@use("mcp-pool", name="MCPConnectionPool.cleanup")
async def closing_the_pool():
    await MCPConnectionPool.cleanup()  # said


@use("mcp-pool", name="create_mcp_tool")
def a_function_that_calls_a_server():
    create_mcp_tool({"command": "a-server"}, "look")  # said


@use("mcp-policy", module="lionagi.service.connections")
def the_policy_from_where_it_was():
    from lionagi.service.connections import MCPSecurityConfig  # noqa: F401 # said


@use("mcp-policy", module="lionagi.service.connections.mcp_wrapper")
def the_policy_from_the_module_it_was_in():
    from lionagi.service.connections.mcp_wrapper import MCPSecurityConfig  # noqa: F401 # said


# ------ hooks, names and modules


@use("hook-chunk")
def a_handler_for_chunks():
    HookBus().on(HookPoint.API_STREAM_CHUNK, print)  # said


@use("observe-call")
def observing_the_calls_of_a_session():
    session = Session(default_branch=a_branch())
    session.observe(APICalling)(print)  # said


@use("process-group", name="terminate_process_group")
def a_function_that_ends_a_process_group():
    from lionagi.ln import terminate_process_group  # noqa: F401 # said


@use("process-group", name="prepare_process_group_env")
def a_function_for_process_groups_read_from_its_package():
    lionagi.ln.prepare_process_group_env  # noqa: B018 # said


@use("operation-manager")
def the_registry_of_operations():
    from lionagi.operations.manager import OperationManager  # noqa: F401 # said


async def a_step(**kwargs):
    return "done"


@use("operation-name", name="after")
def an_operation_with_a_name_the_branch_gains():
    Session(default_branch=a_branch()).register_operation("after", a_step)  # said


@use("operation-name", name="actor")
def an_operation_decorated_with_a_name_the_branch_gains():
    Session(default_branch=a_branch()).operation("actor")(a_step)  # said


@kept
def an_operation_with_a_name_of_its_own():
    Session(default_branch=a_branch()).register_operation("a_step", a_step)


@use("flow-dependency", given=["gather"])
def a_dependency_the_builder_does_not_know():
    from lionagi import Builder

    builder = Builder()
    known = builder.add_operation("operate")
    builder.add_operation("operate", depends_on=[known, "gather"])  # said


@use("flow-dependency", given="gather")
def a_dependency_given_without_a_list():
    from lionagi import Builder

    Builder().add_operation("operate", depends_on="gather")  # said


@kept
def dependencies_the_builder_knows():
    from lionagi import Builder

    builder = Builder()
    known = builder.add_operation("operate")
    builder.add_operation("operate", depends_on=[known])
    builder.add_operation("operate", depends_on=[str(known)])
    builder.add_operation("operate", depends_on=[])
    builder.add_operation("operate")


@use("root-name", name="HookRegistry")
def a_name_of_the_root():
    lionagi.HookRegistry  # said


@use("root-name", name="Broadcaster")
def a_name_imported_from_the_root():
    from lionagi import Broadcaster  # noqa: F401 # said


@use("testing-name", name="ScriptedEndpoint")
def a_name_for_tests():
    from lionagi.testing import ScriptedEndpoint  # noqa: F401 # said


@use("testing-name", name="helpers.MockClaudeCode")
def a_name_for_tests_from_its_module():
    from lionagi.testing.helpers import MockClaudeCode  # noqa: F401 # said


@use("service-name", name="service.resilience.CircuitBreaker")
def a_name_of_the_1_x_model_layer():
    from lionagi.service.resilience import CircuitBreaker  # noqa: F401 # said


@use("service-name", name="service.TokenCalculator")
def a_name_read_from_the_package():
    import lionagi.service

    lionagi.service.TokenCalculator  # said


@use("service-name", name="service.connections.CLIEndpoint")
def a_name_that_was_to_stay_until_2_1_0():
    from lionagi.service.connections import CLIEndpoint  # noqa: F401 # said


@use("root-name", name="service.hooks.HookRegistry")
def a_hook_of_the_1_x_model_layer():
    from lionagi.service.hooks import HookRegistry  # noqa: F401 # said


def left(module, name):
    return use("name", name=name, module=module, instead=LEFT[module][name])


@left("lionagi", "FieldModel")
def a_field_from_the_root():
    from lionagi import FieldModel  # noqa: F401 # said


@left("lionagi", "JsonAdapter")
def an_adapter_read_from_the_root():
    lionagi.JsonAdapter  # said


@left("lionagi.ln", "hash_dict")
def a_second_name_of_a_function():
    from lionagi.ln import hash_dict  # noqa: F401 # said


@left("lionagi.models", "Note")
def a_model_of_lionagis_own():
    from lionagi.models import Note  # noqa: F401 # said


@use("name", name="Branch", module="lionagi.session.branch", instead="import it from lionagi")
def a_branch_from_the_module_it_is_in():
    from lionagi.session.branch import Branch  # noqa: F401 # said


@use("name", name="Pile", module="lionagi.types", instead=LEFT["lionagi.protocols.types"]["Pile"])
def a_type_read_from_types():
    lionagi.types.Pile  # said


@use(
    "name",
    name="Reason",
    module="lionagi.types",
    instead="import it from lionagi.operations.fields",
)
def a_form_read_from_types():
    lionagi.types.Reason  # said


@use("name", name="Instruct", module="lionagi.types", instead=A_TASK)
def a_task_as_a_form_read_from_types():
    lionagi.types.Instruct  # said


@use(
    "name",
    name="ACTION_REQUESTS_FIELD",
    module="lionagi.types",
    instead="write action_requests: list[ActionRequestModel] in a pydantic class",
)
def a_ready_made_field_read_from_types():
    lionagi.types.ACTION_REQUESTS_FIELD  # said


@left("lionagi", "Spec")
def a_spec_read_from_the_root():
    lionagi.Spec  # said


@use("adapt", name="Pile.adapt_to")
def a_pile_through_an_adapter():
    with unwarned():
        pile = Pile([Element()])
    pile.adapt_to("json", many=True)  # said


@use("adapt", name="Pile.adapt_from")
def a_pile_from_an_adapter():
    with contextlib.suppress(AdapterError):
        Pile.adapt_from("{", "json")  # said


@use("adapt", name="Pile.list_adapters")
def the_adapters_of_a_pile():
    Pile.list_adapters()  # said


@use("adapt", name="Node.adapt_to")
def a_node_through_an_adapter():
    Node(content=1).adapt_to("json")  # said


@use("adapt", name="Node.adapt_from")
def a_node_from_an_adapter():
    Node.adapt_from('{"content": 1}', "json")  # said


@use("adapt", name="Node.adapt_to_async")
async def a_node_through_an_async_adapter():
    with contextlib.suppress(AdapterError):
        await Node(content=1).adapt_to_async("none")  # said


@use("adapt", name="Node.adapt_from_async")
async def a_node_from_an_async_adapter():
    with contextlib.suppress(AdapterError):
        await Node.adapt_from_async({}, "none")  # said


@use("adapt", name="Pile.adapt_to_async")
async def a_pile_through_an_async_adapter():
    with contextlib.suppress(AdapterError):
        await PILE.adapt_to_async("none")  # said


@use("adapt", name="Pile.adapt_from_async")
async def a_pile_from_an_async_adapter():
    with contextlib.suppress(AdapterError):
        await Pile.adapt_from_async({}, "none")  # said


@use("adapt", name="Mine.register_adapter")
def an_adapter_of_ones_own():
    class Mine(Node):
        pass

    Mine.register_adapter(JsonAdapter)  # said


@use("spec-adapter", name="Operable.create_model")
def the_adapter_of_a_model():
    Operable((Spec(int, name="n"),)).create_model("pydantic", "M")  # said


@use("spec-adapter", name="Operative")
def the_adapter_of_an_operative():
    Operative(adapter="pydantic")  # said


@use("spec-adapter", name="Step.request_operative")
def the_adapter_of_a_step():
    Step.request_operative(adapter="pydantic")  # said


# ------ ADR-0162 D8: the data classes and the machinery that leave with them

with unwarned():
    PILE = Pile([Element()])


def a_graph():
    graph, first, second = Graph(), Node(content=1), Node(content=2)
    graph.add_node(first)
    graph.add_node(second)
    graph.add_edge(Edge(head=first, tail=second))
    return graph, first


@use("pile")
def making_a_pile():
    Pile([Element()])  # said


@use("pile")
def a_pile_from_its_saved_form():
    Pile.from_dict(PILE.to_dict())  # said


class Job(Element):
    title: str = ""


class Invoice(Element):
    total: int = 0


@use("from-dict-other", named="Invoice", asked="Job")
def loading_another_class_than_the_one_asked_for():
    data = Invoice(total=3).to_dict()
    assert type(Job.from_dict(data)) is Invoice  # said


@use("from-dict-other", named="Invoice", asked="Job")
def loading_another_class_from_json():
    text = Invoice(total=3).to_json()
    assert type(Job.from_json(text)) is Invoice  # said


class LateInvoice(Invoice):
    days: int = 0


@kept
def loading_the_class_asked_for_or_one_under_it():
    late = LateInvoice(days=3).to_dict()
    assert type(LateInvoice.from_dict(late)) is LateInvoice
    assert type(Invoice.from_dict(late)) is LateInvoice
    assert type(Element.from_dict(late)) is LateInvoice
    assert type(Job.from_dict({"title": "a"})) is Job


@use("progression", name="Progression")
def making_a_progression():
    Progression(order=[])  # said


@use("progression", name="prog")
def making_a_progression_with_prog():
    prog([])  # said


def manager(name):
    return use("message-manager", name=name, instead=MANAGER_METHODS[name])


@manager("add_message")
def adding_a_message_through_the_manager():
    a_branch().msgs.add_message(instruction="hi")  # said


@manager("a_add_message")
async def adding_a_message_in_a_coroutine():
    await a_branch().msgs.a_add_message(instruction="hi")  # said


@manager("create_instruction")
def making_an_instruction_through_the_manager():
    a_branch().msgs.create_instruction(instruction="hi")  # said


@manager("clear_messages")
def emptying_the_manager():
    a_branch().msgs.clear_messages()  # said


@manager("aclear_messages")
async def emptying_the_manager_in_a_coroutine():
    await a_branch().msgs.aclear_messages()  # said


@manager("create_assistant_response")
def making_an_answer_through_the_manager():
    a_branch().msgs.create_assistant_response(assistant_response="hi")  # said


@manager("create_action_request")
def making_a_request_through_the_manager():
    a_branch().msgs.create_action_request(function="add", arguments={})  # said


@manager("create_action_response")
def making_a_response_through_the_manager():
    branch = a_branch()
    with unwarned():
        request = branch.msgs.create_action_request(function="add", arguments={})
    branch.msgs.create_action_response(action_request=request, action_output=1)  # said


@manager("create_system")
def making_a_system_message_through_the_manager():
    a_branch().msgs.create_system(system="Be short.")  # said


@manager("remove_messages")
def removing_a_message_through_the_manager():
    branch = a_branch()
    with unwarned():
        message = branch.msgs.add_message(instruction="hi")
    branch.msgs.remove_messages(message)  # said


@manager("remove_last_instruction_tool_schemas")
def taking_the_tools_off_the_last_instruction():
    a_branch().msgs.remove_last_instruction_tool_schemas()  # said


@manager("concat_recent_action_responses_to_instruction")
def putting_the_answers_of_tools_into_an_instruction():
    branch = a_branch()
    with unwarned():
        instruction = branch.msgs.create_instruction(instruction="hi")
    branch.msgs.concat_recent_action_responses_to_instruction(instruction)  # said


@manager("actions")
def the_actions_of_the_manager():
    a_branch().msgs.actions  # noqa: B018 # said


@manager("to_chat_msgs")
def the_request_the_manager_makes():
    a_branch().msgs.to_chat_msgs()  # said


@use("exchange", name="Session.register_participant")
def a_mailbox_of_a_session():
    session = Session(default_branch=a_branch())
    session.register_participant(session.id)  # said


@use("exchange", name="Session.sync")
async def routing_the_mail_of_a_session():
    await Session(default_branch=a_branch()).sync()  # said


def a_mailed_session():
    session = Session(default_branch=a_branch())
    with unwarned():
        session.register_participant(session.id)
    return session


@use("exchange", name="Session.exchange")
def the_mail_of_a_session():
    Session(default_branch=a_branch()).exchange  # noqa: B018 # said


def a_mailbox():
    with unwarned():
        from lionagi.session.exchange import Exchange

        return Exchange()


@use("exchange", name="Session.exchange")
def a_session_given_its_mail():
    mail = a_mailbox()
    Session(exchange=mail, default_branch=a_branch())  # said


@use("exchange", name="Session.exchange")
def giving_a_session_its_mail():
    session, mail = Session(default_branch=a_branch()), a_mailbox()
    session.exchange = mail  # said


@pytest.mark.parametrize("given", ["made with it", "assigned it"])
def test_a_session_sends_and_receives_through_the_mail_it_is_given(given):
    mail = a_mailbox()
    with unwarned():
        if given == "made with it":
            session = Session(exchange=mail, default_branch=a_branch())
            branch = session.default_branch.id
            assert mail.has(branch)
        else:
            session = Session(default_branch=a_branch())
            session.exchange = mail
            branch = session.default_branch.id
            session.register_participant(branch)
        assert session.exchange is mail
        session.register_participant(session.id)
        session.send(session.id, branch, "hi")
        assert mail.collect_all_sync() == 1
        assert [message.content for message in session.receive(branch)] == ["hi"]
        assert [message.content for message in mail.receive(branch)] == ["hi"]


def test_a_session_made_with_mail_in_its_dict_shape_holds_an_exchange_made_from_it():
    from lionagi.session.exchange import Exchange

    mail = a_mailbox()
    with unwarned():
        session = Session(exchange=mail.to_dict(), default_branch=a_branch())
        assert isinstance(session.exchange, Exchange)
        assert session.exchange.id == mail.id
        assert session.exchange.has(session.default_branch.id)


def test_a_session_refuses_mail_that_is_no_exchange_with_the_error_its_field_gave():
    from pydantic import ValidationError

    from lionagi.session.exchange import Exchange

    class Held(BaseModel):
        exchange: Exchange

    with pytest.raises(ValidationError) as expected:
        Held(exchange="mail")
    with unwarned(), pytest.raises(ValidationError) as refused:
        Session(exchange="mail", default_branch=a_branch())
    assert refused.value.title == "Session"
    assert refused.value.errors() == expected.value.errors()


@use("exchange", name="Session.send")
def sending_through_a_session():
    session = a_mailed_session()
    session.send(session.id, None, "hi")  # said


@use("exchange", name="Session.receive")
def receiving_through_a_session():
    session = a_mailed_session()
    session.receive(session.id)  # said


@use("exchange", name="Session.pop_message")
def popping_a_message_of_a_session():
    session = a_mailed_session()
    session.pop_message(session.id, session.id)  # said


@use("exchange", name="Session.collect")
async def collecting_the_mail_of_a_session():
    session = a_mailed_session()
    await session.collect(session.id)  # said


THE_MESSAGES = (
    "a tuple of the messages",
    "ask for the message itself, or look the id up with branch.msgs.get(id), which 2.0.0 has",
)


def asked_in(name, what, kind, instead):
    return use("asked-in", name=name, what=what, kind=kind, instead=instead)


@asked_in("Branch.messages", "an id", *THE_MESSAGES)
def an_id_asked_of_the_messages():
    branch = a_branch(system="Be short.")
    assert branch.messages[0].id in branch.messages  # said


@asked_in("Branch.messages", "an id", *THE_MESSAGES)
def an_id_as_text_asked_of_the_messages():
    branch = a_branch(system="Be short.")
    assert str(branch.messages[0].id) in branch.msgs.messages  # said


@asked_in(
    "Session.branches",
    "an id",
    "a tuple of the Branches",
    "ask for the Branch itself, or look the id up with session.get_branch(id)",
)
def an_id_asked_of_the_branches():
    session = Session(default_branch=a_branch())
    assert session.default_branch.id in session.branches  # said


@asked_in("Graph.internal_nodes", "a node", "a dict by id", "ask for its id")
def a_node_asked_of_a_graph():
    graph, node = a_graph()
    assert node in graph.internal_nodes  # said


@asked_in("Graph.internal_nodes", "an id as text", "a dict by id", "ask for the id as a UUID")
def an_id_as_text_asked_of_a_graph():
    graph, node = a_graph()
    assert str(node.id) in graph.internal_nodes  # said


@asked_in("Graph.internal_edges", "an edge", "a dict by id", "ask for its id")
def an_edge_asked_of_a_graph():
    graph, _ = a_graph()
    [edge] = graph.internal_edges.values()
    assert edge in graph.internal_edges  # said


@use("graph-loop", name="internal_nodes")
def looping_over_the_nodes_of_a_graph():
    graph, _ = a_graph()
    assert len(list(graph.internal_nodes)) == 2  # said


@use("graph-loop", name="internal_edges")
def looping_over_the_edges_of_a_graph():
    graph, _ = a_graph()
    for edge in graph.internal_edges:  # said
        assert edge.head


@use(
    "name", name="Event", module="lionagi.protocols.generic.event", instead=LEFT["lionagi"]["Event"]
)
def an_event_from_the_module_it_is_in():
    from lionagi.protocols.generic.event import Event  # noqa: F401 # said


def a_flow_from_where_it_was():
    from lionagi.protocols.generic import Flow  # noqa: F401


# One use of each key of ADR-0162 D8, with the words a program reads written out, so a wrong text fails.
SAID = [
    (making_a_pile, "Pile: keep the items in a dict by id, or in a list or a tuple"),
    (making_a_progression, "Progression: keep the ids in a list"),
    (
        adding_a_message_through_the_manager,
        "MessageManager.add_message: add the message with branch.msgs.add, which 2.0.0 has in its place",
    ),
    (
        the_mail_of_a_session,
        "Session.exchange: give one Branch's answer to another as the context of its next call, "
        "or as an edge of a flow",
    ),
    (
        an_id_asked_of_the_messages,
        "asking `in` of Branch.messages with an id: in 2.0.0 the answer is False, with no error, "
        "because Branch.messages is a tuple of the messages; ask for the message itself, or look the "
        "id up with branch.msgs.get(id), which 2.0.0 has",
    ),
    (
        a_node_asked_of_a_graph,
        "asking `in` of Graph.internal_nodes with a node: in 2.0.0 the answer is False, with no "
        "error, because Graph.internal_nodes is a dict by id; ask for its id",
    ),
    (
        looping_over_the_nodes_of_a_graph,
        "looping over Graph.internal_nodes: loop over Graph.internal_nodes.values(), since in 2.0.0 "
        "it is a dict by id and looping over it gives the ids",
    ),
    (
        a_flow_from_where_it_was,
        "Flow from lionagi.protocols.generic: pass the items between two tasks with an asyncio.Queue, "
        "or give one Branch's answer to the next as the context of its call",
    ),
]


@pytest.mark.parametrize(("program", "words"), SAID, ids=[p.__name__ for p, _ in SAID])
def test_what_a_program_reads_of_a_data_class(program, words):
    assert [str(w.message) for w in heard(program)] == [f"lionagi 2.0.0 removes {words}."]


def test_a_pickled_pile_still_answers_in_and_loops():
    # A Graph, a Branch and a Session do not pickle in 1.x; a Pile does, the nodes of a graph included.
    graph, node = a_graph()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        pile, nodes = pickle.loads(pickle.dumps((PILE, graph.internal_nodes)))  # noqa: S301
    [element] = list(pile)
    assert element in pile
    assert node.id in nodes
    assert len(list(nodes.values())) == 2
    [said] = heard(lambda: list(nodes))
    assert "looping over Graph.internal_nodes" in str(said.message)


def test_a_pile_saved_by_1_x_still_loads():
    with unwarned():
        saved = Pile([Node(content=1)]).to_dict()
        assert [node.content for node in Pile.from_dict(saved)] == [1]


@use("cache-forget")
def an_entry_forgotten():
    from lionagi.ln import BoundedLRUCache

    cache = BoundedLRUCache("A_SIZE_NOBODY_SETS", 10)
    cache.put("a", 1)
    cache.forget("a")  # said
    assert cache.get("a") is None


@use("hash-strict")
def a_hash_of_a_copy():
    from lionagi.ln import hash_obj

    hash_obj({"a": [1]}, strict=True)  # said


@use("spec-q")
def a_check_written_with_a_field():
    Spec(int, name="n").q > 3  # noqa: B015 # said


@use("form-method", name="Reason.to_dict", instead="model_dump")
def a_form_as_a_dict():
    Reason(title="t").to_dict()  # said


@use("form-method", name="Reason.to_json", instead="model_dump_json")
def a_form_as_json():
    Reason(title="t").to_json()  # said


@use("form-method", name="Reason.from_dict", instead="model_validate")
def a_form_from_a_dict():
    Reason.from_dict({"title": "t"})  # said


@use("form-method", name="Reason.from_json", instead="model_validate_json")
def a_form_from_json():
    Reason.from_json('{"title": "t"}')  # said


@kept
def a_schema_of_a_function_as_a_dict():
    FunctionSchema(name="f").to_dict()


@use("capabilities", name="grant_capabilities")
def granting():
    a_branch().grant_capabilities(Operable((Spec(int, name="n"),)))  # said


@use("capabilities", name="revoke_capabilities")
def revoking():
    a_branch().revoke_capabilities()  # said


@use("capabilities", name="capabilities")
def reading_a_grant():
    a_branch().capabilities  # noqa: B018 # said


@use("capabilities", name="capabilities")
def setting_a_grant():
    a_branch().capabilities = None  # said


@pytest.mark.parametrize(("key", "names", "program"), USES)
def test_a_use_is_said_once_at_its_line(key, names, program):
    what, instead = (part.format(**names) for part in REMOVED[key])
    said = heard(program)
    assert [str(w.message) for w in said] == [
        f"lionagi {REMOVAL_RELEASE} removes {what}: {instead}."
    ]
    [warning] = said
    assert (warning.category, warning.filename) == (DeprecationWarning, __file__)
    assert linecache.getline(__file__, warning.lineno).rstrip().endswith("# said")


def test_each_removal_has_a_use():
    # each `method` has its program in METHODS_THAT_LEAVE
    # and each fixture in the test of the fixtures
    assert {use.values[0] for use in USES} | {"testing-fixture"} == set(REMOVED)


def _names(package):
    """Each public name of each public module of a package."""
    modules = [package]
    path = getattr(importlib.import_module(package), "__path__", ())
    for found in pkgutil.walk_packages(path, f"{package}."):
        if not any(part.startswith("_") for part in found.name.split(".")):
            modules.append(found.name)
    for module in modules:
        held = vars(importlib.import_module(module))
        own = [n for n, v in held.items() if getattr(v, "__module__", None) == module]
        for name in sorted(held.get("__all__", own)):
            if not name.startswith("_"):
                yield module, name


@needs_hub
def test_each_name_of_the_service_is_said_where_a_program_takes_it():
    silent = {}
    for module, name in _names("lionagi.service"):
        said = heard(lambda m=module, n=name: exec(f"from {m} import {n}", {"__name__": "program"}))
        if len(said) != 1:
            silent.setdefault(name, []).append((module, len(said)))
    assert set(silent) == {
        # these are said when they are called
        "MCPConnectionPool",
        "create_mcp_tool",
        "get_context_window",
        "get_token_budget",
        "lookup_context_window",
        "match_endpoint",
    }
    assert {count for found in silent.values() for _, count in found} == {0}


@pytest.mark.parametrize("name", ["connections", "imodel", "_removed_name"])
def test_a_module_or_a_private_name_of_the_service_is_not_said(monkeypatch, name):
    import lionagi.service as service

    monkeypatch.setitem(vars(service), "_removed_name", object())
    assert not heard(lambda: getattr(service, name) and None)


@pytest.mark.parametrize(
    "package",
    ["lionagi.adapters", "lionagi.models", "lionagi.utils"],
)
def test_each_name_of_a_module_that_goes_is_said_where_a_program_takes_it(package):
    taken = 0
    for module, name in _names(package):
        if module.endswith("pandas_") and importlib.util.find_spec("pandas") is None:
            continue
        said = heard(lambda m=module, n=name: exec(f"from {m} import {n}", {"__name__": "program"}))
        [warning] = said
        assert f" removes {name} from {module}: " in str(warning.message)
        taken += 1
    assert taken >= len(LEFT[package]) - 1


_GENERIC = "lionagi.protocols.generic"
LEFT_WITH_THE_DATA_CLASSES = [
    ("lionagi", "Event"),
    ("lionagi", "Pile"),
    ("lionagi", "Progression"),
    *(
        (_GENERIC, name)
        for name in ("Event", "Executor", "Flow", "Pile", "Processor", "Progression")
    ),
    (f"{_GENERIC}.event", "Event"),
    (f"{_GENERIC}.flow", "Flow"),
    (f"{_GENERIC}.pile", "Pile"),
    (f"{_GENERIC}.pile", "to_list_type"),
    (f"{_GENERIC}.processor", "Executor"),
    (f"{_GENERIC}.processor", "Processor"),
    (f"{_GENERIC}.progression", "Progression"),
    (f"{_GENERIC}.progression", "prog"),
    ("lionagi.protocols.messages", "MessageManager"),
    ("lionagi.protocols.messages.manager", "MessageManager"),
    ("lionagi.protocols.action.function_calling", "FunctionCalling"),
    ("lionagi.protocols.action.function_calling", "RevalidationDeniedError"),
    ("lionagi.protocols.types", "Event"),
    ("lionagi.protocols.types", "MessageManager"),
    ("lionagi.protocols.types", "Pile"),
    ("lionagi.protocols.types", "prog"),
    ("lionagi.session", "Exchange"),
    ("lionagi.session.exchange", "Exchange"),
]


@pytest.mark.parametrize(("module", "name"), LEFT_WITH_THE_DATA_CLASSES)
def test_each_name_that_leaves_with_the_data_classes_is_said_where_a_program_takes_it(module, name):
    [warning] = heard(lambda: exec(f"from {module} import {name}", {"__name__": "program"}))
    assert f" removes {name} from {module}: " in str(warning.message)
    assert "import it from" not in str(warning.message)


# Not said as names: whether 2.0.0 has them is open.
NOT_SAID_OF_PROTOCOLS = {"Edge", "EdgeCondition", "Graph", "Node"}


def test_each_name_of_the_protocols_is_said_where_a_program_takes_it():
    silent, taken = set(), 0
    for module, name in _names("lionagi.protocols"):
        said = heard(lambda m=module, n=name: exec(f"from {m} import {n}", {"__name__": "program"}))
        if said:
            [warning] = said
            assert f" removes {name} from {module}: " in str(warning.message)
            taken += 1
        else:
            silent.add(name)
    assert silent == NOT_SAID_OF_PROTOCOLS
    assert taken > 100


def test_a_name_lionagi_has_itself_is_not_said():
    names = [n for n, text in LEFT["lionagi.protocols"].items() if text == "import it from lionagi"]
    assert len(names) == 20
    assert not heard(
        lambda: exec(f"from lionagi import {', '.join(names)}", {"__name__": "program"})
    )


A_FIELD = (
    "declare the field in a pydantic class and pass the class as response_format=; in 2.0.0 field_models= "
    "takes such a class too"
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
A_FORM = "write a pydantic class, or make one with pydantic.create_model"
REPLACES_STRUCTURE = (
    "pass a pydantic class as response_format=; Branch.parse reads an answer, and the rendered text of the "
    "instruction has what a model is shown"
)
# What a program is told for each kind of name that leaves with the hook bus, the signals and the observer, the helpers
# nothing in 2.0.0 calls, and the settings of a project directory: one text of each, written out.
TOLD = [
    (
        "lionagi.hooks",
        "HookBus",
        "register the function with session.before, session.after or session.on, which 2.0.0 has",
    ),
    (
        "lionagi.hooks.loader",
        "load_hooks_for_agent",
        "register the function with session.before, session.after or session.on, which 2.0.0 has",
    ),
    (
        "lionagi.session.signal",
        "RunEnd",
        "subscribe to the kind of event with session.on, which 2.0.0 has",
    ),
    (
        "lionagi.session",
        "RunEnd",
        "subscribe to the kind of event with session.on, which 2.0.0 has",
    ),
    (
        "lionagi.session",
        "SessionObserver",
        "subscribe with session.on, and read what each run did from the store of the Session, which 2.0.0 has",
    ),
    (
        "lionagi.session.control",
        "ToolInvocation",
        "check a tool call before it runs with session.before, which 2.0.0 has",
    ),
    (
        "lionagi.protocols.action.gate",
        "GateEvaluator",
        "check a tool call before it runs with session.before, which 2.0.0 has",
    ),
    (
        "lionagi.protocols.action.tool_hooks",
        "ToolPreHook",
        "check a tool call before it runs with session.before, which 2.0.0 has",
    ),
    (
        "lionagi.protocols.action.tool_hooks",
        "ActionGovernanceDeniedError",
        "import it from lionagi",
    ),
    (
        "lionagi.protocols.action.manager",
        "ActionManager",
        "register tools with branch.register_tools and read them from branch.tools, which 2.0.0 has",
    ),
    ("lionagi.protocols.action.manager", "load_mcp_tools", "import it from lionagi"),
    *(
        (module, name, _LOGS)
        for module in ("lionagi.protocols.generic", "lionagi.protocols.generic.log")
        for name in ("DataLogger", "DataLoggerConfig", "Log")
    ),
    ("lionagi.protocols.generic.log", "LogManager", _LOGS),
    ("lionagi.protocols.generic.log", "redact_binary_content", "lionagi 1.x keeps it"),
    ("lionagi.protocols.types", "Log", _LOGS),
    *(
        (
            module,
            "MessageField",
            "use MESSAGE_FIELDS, a list of the same names, which 2.0.0 has in lionagi.conversation.message",
        )
        for module in ("lionagi.protocols.messages.base", "lionagi.protocols.types")
    ),
    *(
        (module, name, _PATH)
        for module, name in (
            ("lionagi.ln", "create_path"),
            ("lionagi.ln", "acreate_path"),
            ("lionagi.utils", "create_path"),
        )
    ),
    *(
        ("lionagi.session.control", name, _CONTROL)
        for name in ("LoopBreak", "LoopControl", "LoopDirective")
    ),
    *(
        (
            f"lionagi.operations.{path}",
            name,
            f"call Branch.{method}, with the arguments it declares",
        )
        for path, name, method in (
            ("act.act", "act", "act"),
            ("act.act", "prepare_act_kw", "act"),
            ("communicate.communicate", "communicate", "communicate"),
            ("communicate.communicate", "prepare_communicate_kw", "communicate"),
            ("operate.operate", "operate", "operate"),
            ("operate.operate", "prepare_operate_kw", "operate"),
            ("parse.parse", "parse", "parse"),
            ("parse.parse", "prepare_parse_kws", "parse"),
            ("ReAct.ReAct", "ReAct", "ReAct"),
            ("ReAct.ReAct", "ReActStream", "ReActStream"),
            ("ReAct.ReAct", "prepare_react_kw", "ReAct"),
        )
    ),
    *(
        ("lionagi.operations.interpret.interpret", name, _removed.METHODS["Branch.interpret"])
        for name in ("interpret", "prepare_interpret_kw")
    ),
    ("lionagi.operations.ReAct.ReAct", "ReAct_v1", "call Branch.ReAct"),
    (
        "lionagi.operations.ReAct.ReAct",
        "handle_field_models",
        "give the forms to Branch.operate with field_models=",
    ),
    (
        "lionagi.operations.ReAct.utils",
        "ReActAnalysis",
        "in 2.0.0, import it from lionagi.operations.react",
    ),
    *(
        (
            "lionagi.operations.types",
            name,
            "give the arguments by name to the method of the Branch",
        )
        for name in ("ActionParam", "ChatParam", "InterpretParam", "MorphParam", "ParseParam")
    ),
    ("lionagi.operations.types", "Middle", REMOVED["operate-middle"][1]),
    ("lionagi.operations.parse", "ParseFailureKind", "import it from lionagi.operations.types"),
    (
        "lionagi.operations.schema.json_structure",
        "JsonStructure",
        REPLACES_STRUCTURE,
    ),
    ("lionagi.operations.schema", "JsonStructure", REPLACES_STRUCTURE),
    (
        "lionagi._errors",
        "ProviderStreamError",
        "catch ExecutionError of the same module, which a failed call of a model raises",
    ),
    (
        "lionagi._errors",
        "RateLimitError",
        "nothing raises it in 1.x either; in 2.0.0 catch ExecutionError, whose details have the HTTP status",
    ),
    (
        "lionagi._errors",
        "CredentialMissingError",
        "catch ConfigurationError of the same module in 1.x; in 2.0.0 a missing key is an ExecutionError",
    ),
    ("lionagi._errors", "TimeoutError", "declare an error of your own"),
    ("lionagi._errors", "HookRefusedError", "lionagi 1.x keeps it"),
    ("lionagi.testing", "MockElement", "write a subclass of Element in the test"),
    (
        "lionagi.testing.loaders",
        "load_test_data",
        "keep the data in a file of your own and read it with json.loads",
    ),
    ("lionagi.protocols.graph", "create_node", "lionagi 1.x keeps it"),
    ("lionagi.protocols.flow_requests", "SPAWN_ALLOWED_OPERATIONS", "lionagi 1.x keeps it"),
    (
        "lionagi.protocols.messages",
        "prepare_messages_for_chat",
        "a Branch puts its messages together for each call in 2.0.0, and no function of its own does it",
    ),
    ("lionagi.protocols.messages.rendering", "CustomRenderer", "lionagi 1.x keeps it"),
    ("lionagi.ln.concurrency", "fail_at", "use asyncio.timeout_at"),
    ("lionagi.ln.concurrency.utils", "sigterm_received", "use loop.add_signal_handler of asyncio"),
    ("lionagi.ln.concurrency", "bounded_map", "use asyncio.TaskGroup with an asyncio.Semaphore"),
    ("lionagi.ln", "get_orjson_default", "use get_json_default of lionagi.ln, which 2.0.0 has"),
    ("lionagi.ln.types", "Registry", "lionagi 1.x keeps it"),
    ("lionagi.ln.concurrency", "fail_after", "use asyncio.timeout"),
    ("lionagi.ln.concurrency", "Event", "use asyncio.Event"),
    ("lionagi.ln.concurrency", "ExceptionGroup", "Python has it without an import"),
    ("lionagi.ln", "is_cancelled", "use isinstance with asyncio.CancelledError"),
    ("lionagi.ln", "hash_file", "use hashlib.file_digest"),
    (
        "lionagi.ln",
        "compute_hash",
        "use hashlib, over what json_dumpb writes for a value that is not text or bytes",
    ),
    *(
        (module, "UnhashableStructuralValueError", "catch TypeError, which it is in 1.x too")
        for module in ("lionagi.ln", "lionagi.ln.types")
    ),
    ("lionagi.ln", "LazyInit", "use functools.cache on the function that makes the value"),
    ("lionagi.ln", "union_members", "use get_origin and get_args of typing"),
    ("lionagi.utils", "union_members", "use get_origin and get_args of typing"),
    (
        "lionagi.ln.types",
        "Filter",
        "write a function that takes the value and returns True or False",
    ),
    ("lionagi.libs.nested", "deep_merge", "lionagi 1.x keeps it"),
    (
        "lionagi.libs.path_safety",
        "safe_join",
        "use contain_and_resolve of lionagi.libs.path_safety, which raises ValueError for a path outside the root",
    ),
    (
        "lionagi.libs.path_safety",
        "resolve_workspace_path",
        "use contain_and_resolve of lionagi.libs.path_safety, and refuse a symlink and a file such as .env yourself",
    ),
    (
        "lionagi.libs.validate.common_field_validators",
        "validate_str_str_dict",
        "declare a pydantic field of that type",
    ),
    ("lionagi.libs.schema.minimal_yaml", "MinimalDumper", "use a dumper of PyYAML"),
    ("lionagi.libs.schema.function_to_schema", "py_json_msp", "write a dict of your own"),
    (
        "lionagi.libs.schema.as_readable",
        "as_readable",
        "write it with json.dumps, or with minimal_yaml of lionagi.libs.schema.minimal_yaml",
    ),
    (
        "lionagi.libs.validate.to_num",
        "to_num",
        "find the number with a regular expression and give it to float",
    ),
    (
        "lionagi.libs.validate.to_num",
        "NumericType",
        "write a typing.TypeVar of your own",
    ),
    (
        "lionagi.protocols.messages.assistant_response",
        "parse_assistant_response",
        "a Branch reads the answer of a model itself in 2.0.0",
    ),
    ("lionagi.protocols.messages.manager", "DEFAULT_SYSTEM", "lionagi 1.x keeps it"),
    ("lionagi.libs.credential_fields", "is_secret_field_name", "lionagi 1.x keeps it"),
    (
        "lionagi.settings",
        "load_settings",
        "2.0.0 reads the user's settings.toml, and no settings file of a project directory",
    ),
    (
        "lionagi._paths",
        "LionagiHomeRelativeError",
        "catch LionagiHomeNotAbsoluteError of lionagi.settings for the settings file, or ConfigurationError "
        "of lionagi._errors for every refusal of a relative LIONAGI_HOME, in 1.x too",
    ),
    *((module, "Spec", A_FIELD) for module in ("lionagi", "lionagi.ln", "lionagi.ln.types")),
    *((module, "Operable", A_FORM) for module in ("lionagi", "lionagi.ln", "lionagi.ln.types")),
    ("lionagi.ln.types.spec", "Spec", A_FIELD),
    ("lionagi.ln.types.operable", "Operable", A_FORM),
    (
        "lionagi.ln.types",
        "CommonMeta",
        "give the default and the constraints to Field of pydantic, and write int | None or list[int] as the type",
    ),
    ("lionagi", "FieldModel", A_FIELD),
    ("lionagi.models", "OperableModel", A_FORM),
    ("lionagi.adapters.spec_adapters.pydantic_field", "PydanticSpecAdapter", A_FORM),
    ("lionagi.operations.fields", "REASON_FIELD", "write reason: Reason in a pydantic class"),
    (
        "lionagi.operations.fields",
        "LIST_INSTRUCT_FIELD_MODEL",
        A_TASK,
    ),
    ("lionagi.operations.fields", "Instruct", A_TASK),
    (
        "lionagi.libs.validate.validate_boolean",
        "validate_boolean",
        "declare a pydantic field of type bool",
    ),
    (
        "lionagi.libs.validate.common_field_validators",
        "validate_nullable_jsonvalue_field",
        "declare a pydantic field of that type",
    ),
    (
        "lionagi.operations.fields",
        "get_default_field",
        "write a field of Reason, ActionRequestModel or ActionResponseModel in a pydantic class",
    ),
    (
        "lionagi.operations.operate.operative",
        "Operative",
        "pass a pydantic class as response_format=",
    ),
    (
        "lionagi.operations.operate.step",
        "Step",
        "call Branch.operate with reason=, actions= and a pydantic class as response_format=",
    ),
    (
        "lionagi.operations.schema",
        "Structure",
        REPLACES_STRUCTURE,
    ),
]


# Modules without `__all__`, whose names the guide lists too.
_UNLISTED = {
    "lionagi.libs.schema.as_readable": {"MINIMAL", "ROUNDED"},  # of rich
    "lionagi.libs.validate.to_num": set(),
    "lionagi.libs.path_safety": {"contain_and_resolve", "has_traversal", "validate_bare_name"},
    "lionagi.libs.validate.common_field_validators": {
        "validate_callable",
        "validate_model_to_type",
        "validate_nullable_string_field",
    },
}


@pytest.mark.parametrize("module", _UNLISTED)
def test_each_name_of_an_unlisted_module_is_said_unless_it_stays(module):
    held = vars(importlib.import_module(module))
    names = {
        name
        for name, value in held.items()
        if not name.startswith("_")
        and (name.isupper() or getattr(value, "__module__", None) == module)
    }
    assert _UNLISTED[module] < names
    assert len(names) > 3
    for name in sorted(names):
        said = heard(lambda n=name: exec(f"from {module} import {n}", {"__name__": "program"}))
        assert len(said) == (name not in _UNLISTED[module]), name


@pytest.mark.parametrize(("module", "name", "instead"), TOLD)
def test_a_program_is_told_what_to_use_in_place_of_a_name_that_leaves(module, name, instead):
    [warning] = heard(lambda: exec(f"from {module} import {name}", {"__name__": "program"}))
    assert str(warning.message) == f"lionagi 2.0.0 removes {name} from {module}: {instead}."


def test_the_errors_named_for_a_relative_home_catch_what_1x_raises(monkeypatch):
    from lionagi import _paths
    from lionagi._errors import ConfigurationError
    from lionagi.settings import LionagiHomeNotAbsoluteError, user_settings_path

    monkeypatch.setenv("LIONAGI_HOME", "here")
    monkeypatch.setattr(_paths, "LIONAGI_HOME", Path("here"))
    with pytest.raises(LionagiHomeNotAbsoluteError) as settings:
        user_settings_path()
    assert isinstance(settings.value, ConfigurationError)
    with pytest.raises(ConfigurationError, match="the runs would be read"):
        _paths.checked_lionagi_home("the runs")


_WITH_THE_HOOK_BUS = (
    "lionagi.hooks",
    "lionagi.libs",
    "lionagi.ln",
    "lionagi.operations",
    "lionagi.protocols.action.gate",
    "lionagi.protocols.action.tool_hooks",
    "lionagi.protocols.flow_requests",
    "lionagi.protocols.generic",
    "lionagi.protocols.graph",
    "lionagi.session.observer",
    "lionagi.session.signal",
    "lionagi.settings",
    "lionagi.testing",
)


def _left_under(package):
    """Each module of `package` with each name LEFT has for it, where the module has the name."""
    modules = [package]
    path = getattr(importlib.import_module(package), "__path__", ())
    modules += [m.name for m in pkgutil.walk_packages(path, f"{package}.") if "._" not in m.name]
    for module in modules:
        held = vars(importlib.import_module(module))
        for name in sorted(held.get("__all__", ())):
            if not name.startswith("_") and _removed._instead(module, name):
                yield module, name


@pytest.mark.parametrize("package", _WITH_THE_HOOK_BUS)
def test_each_name_that_leaves_with_the_hook_bus_or_the_helpers_is_said_once(package):
    taken = 0
    for module, name in _left_under(package):
        try:
            said = heard(
                lambda m=module, n=name: exec(f"from {m} import {n}", {"__name__": "program"})
            )
        except (
            ModuleNotFoundError
        ) as error:  # a name lionhub holds, which lionagi without lionhub has not
            assert str(error.name).partition(".")[0] == "lionhub", error
            continue
        assert [str(w.message).partition(":")[0] for w in said] == [
            f"lionagi 2.0.0 removes {name} from {module}"
        ]
        taken += 1
    assert taken >= 1


def test_lionagis_own_imports_of_the_helpers_and_the_hook_bus_are_not_said():
    """Also where a program makes each such warning an error, which would end the import."""
    program = (
        "import importlib, pkgutil\n"
        "found = []\n"
        f"for package in {_WITH_THE_HOOK_BUS!r} + ('lionagi.session',):\n"
        "    path = getattr(importlib.import_module(package), '__path__', ())\n"
        "    found += [m.name for m in pkgutil.walk_packages(path, package + '.')]\n"
        "for name in found:\n"
        "    importlib.import_module(name)\n"
        "print(len(found))\n"
    )
    command = [sys.executable, "-W", "error::DeprecationWarning", "-c", program]
    proc = subprocess.run(  # noqa: S603 -- this interpreter, a fixed program
        command, capture_output=True, text=True, timeout=120
    )
    assert proc.returncode == 0, proc.stderr
    assert int(proc.stdout) > 40


def test_where_a_name_is_to_be_imported_from_has_it_in_1_x_too():
    checked = 0
    for module, names in LEFT.items():
        for name, instead in names.items():
            if instead.startswith("import it from "):
                home = importlib.import_module(instead.removeprefix("import it from "))
                there = [m for m, n in _names(module) if n == name]
                assert there, (module, name)
                for path in there:
                    held = getattr(importlib.import_module(path), name)
                    assert getattr(home, name) is held, (path, name)
                checked += 1
    assert checked > 40


def test_what_python_reads_about_a_method_is_not_said():
    assert not heard(lambda: inspect.getdoc(Branch.clone) and None)


def test_the_package_of_concurrency_is_imported_from_ln_in_a_new_process():
    command = [
        sys.executable,
        "-c",
        "from lionagi.ln import concurrency; print(concurrency.__name__)",
    ]
    proc = subprocess.run(command, capture_output=True, text=True, timeout=60)  # noqa: S603
    assert proc.stdout == "lionagi.ln.concurrency\n", proc.stderr


def test_a_module_that_leaves_answers_as_a_module():
    assert not hasattr(importlib.import_module("lionagi.models"), "__module__")
    assert not hasattr(lionagi.types, "__module__")
    assert heard(lambda: lionagi.types.__all__) == []


def test_a_name_that_stays_in_a_module_others_leave_is_not_said():
    def program():
        from lionagi.config import settings  # noqa: F401
        from lionagi.libs.nested import nget  # noqa: F401
        from lionagi.ln import (  # noqa: F401
            alcall,
            hash_obj,  # noqa: F401
            json_dumps,
        )

    assert not heard(program)


@pytest.mark.parametrize("package", ["lionagi.service", "lionagi.protocols"])
def test_lionagis_own_imports_of_the_service_are_not_said(package):
    """Also where a program makes each such warning an error, which would end the import."""
    program = (
        f"import importlib, pkgutil, {package} as service\n"
        f"found = [m.name for m in pkgutil.walk_packages(service.__path__, '{package}.')]\n"
        "for name in found:\n"
        "    importlib.import_module(name)\n"
        "print(len(found))\n"
    )
    command = [sys.executable, "-W", "error::DeprecationWarning", "-c", program]
    proc = subprocess.run(  # noqa: S603 -- this interpreter, a fixed program
        command, capture_output=True, text=True, timeout=120
    )
    assert proc.returncode == 0, proc.stderr
    assert int(proc.stdout) > 30


@pytest.mark.parametrize(
    "name",
    [
        "mock_factory",
        "make_mocked_branch",
        pytest.param("mocked_branch", marks=needs_hub),
        pytest.param("mocked_error_branch", marks=needs_hub),
    ],
)
def test_a_fixture_that_goes_is_said_when_a_test_asks_for_it(request, name):
    [warning] = heard(lambda: request.getfixturevalue(name) and None)
    assert f"removes lionagi.testing.pytest_plugin.{name}: " in str(warning.message)


@pytest.mark.parametrize(
    "name",
    [
        "async_helpers",
        "validation_helpers",
        "test_data_helpers",
        "test_data_loader",
        "sample_conversation_data",
        "sample_api_responses",
        "sample_error_scenarios",
        "test_messages",
        "test_payload",
        "performance_benchmark",
    ],
)
def test_a_fixture_any_test_can_have_of_its_own_is_said(request, name):
    from lionagi.testing import pytest_plugin

    # pytest makes a fixture once in its scope, and the project has some of these names of its own
    fixture = inspect.unwrap(getattr(pytest_plugin, name))
    fixture = getattr(fixture, "_get_wrapped_function", lambda: fixture)()
    with unwarned():
        given = {n: pytest_plugin.TestDataLoader() for n in inspect.signature(fixture).parameters}
        if "test_data_helpers" in given:
            given["test_data_helpers"] = pytest_plugin.TestDataHelpers
    [warning] = heard(lambda: fixture(**given) and None)
    assert str(warning.message) == (
        f"lionagi 2.0.0 removes the fixture {name} of lionagi.testing.pytest_plugin: "
        "write a fixture of your own."
    )


def test_a_fixture_that_stays_is_not_said(request):
    assert not heard(lambda: request.getfixturevalue("scripted_branch") and None)


# ------ a method of a class that stays

ON = "subscribe to the kind of event with session.on, which 2.0.0 has"
BEFORE = "check a tool call before it runs with session.before, which 2.0.0 has"
REGISTER = "register the function with session.before, session.after or session.on, which 2.0.0 has"
STORE = "subscribe with session.on, and read what each run did from the store of the Session, which 2.0.0 has"
WRITTEN = "leave it out; in 2.0.0 Branch(store=...) writes each call of a model as it is made"
TELL = "tell an event of your own with branch.actor.bus.emit, which 2.0.0 has"
FIELDS = "declare a subclass of Node with the fields you want, and set them"


class Kept(Node):
    node_config = NodeConfig(soft_delete=True, content_hashing=True)


def an_operation():
    operation = Operation(operation="chat", parameters={})
    operation.execution.status = EventStatus.COMPLETED
    return operation


async def entering(branch):
    async with branch:
        pass


async def starting_a_task():
    async def ready(*, task_status):
        task_status.started()

    async with create_task_group() as group:
        await group.start(ready)


async def releasing_for_another():
    limiter = CapacityLimiter(2)
    with unwarned():
        await limiter.acquire_on_behalf_of("one")
    limiter.release_on_behalf_of("one")


RENDERED = "read rendered, or make a text of your own from its fields"
METHODS_THAT_LEAVE = {
    "Session.hooks": (lambda s, b: s.hooks, REGISTER),
    "Session.observer": (lambda s, b: s.observer, STORE),
    "Session.observe": (lambda s, b: s.observe(str)(print), ON),
    "Session.route": (lambda s, b: s.route(bool, into="one"), ON),
    "Session.gate": (lambda s, b: s.gate(lambda *_: True), BEFORE),
    "Session.clear_gate": (
        lambda s, b: s.clear_gate(),
        "take the function out of session.befores, which 2.0.0 has",
    ),
    "Session.authorize": (lambda s, b: s.authorize(1), BEFORE),
    "Session.emit": (
        lambda s, b: s.emit("an event"),
        "tell an event of your own with session.bus.emit, which 2.0.0 has",
    ),
    "Branch.attach_hook_bus": (lambda s, b: b.attach_hook_bus(HookBus()), REGISTER),
    "Branch.authorize": (lambda s, b: b.authorize(1), BEFORE),
    "Branch.emit": (lambda s, b: b.emit("an event"), TELL),
    "Branch.emit_and_log": (lambda s, b: b.emit_and_log(Element()), TELL),
    "Branch.drain_signals": (
        lambda s, b: b.drain_signals(),
        "wait for the events with branch.actor.bus.drain, which 2.0.0 has",
    ),
    "Branch.on_message_added": (
        lambda s, b: b.on_message_added,
        "give the Branch a function with on_turn=, which 2.0.0 has",
    ),
    "Branch.logs": (
        lambda s, b: b.logs,
        "read the calls of a model from the store of the Branch, which 2.0.0 has as branch.actor.store, "
        "and those of tools from Branch.messages",
    ),
    "Branch.dump_logs": (lambda s, b: b.dump_logs(), WRITTEN),
    "Branch.adump_logs": (lambda s, b: b.adump_logs(), WRITTEN),
    "async with Branch": (lambda s, b: entering(b), WRITTEN),
    "Branch.aclone": (lambda s, b: b.aclone(), "call clone"),
    "Branch.interpret": (
        lambda s, b: b.interpret("go"),
        "ask for a clearer prompt with Branch.chat, and give the answer as the instruction",
    ),
    "Branch.mdls.registry": (
        lambda s, b: b.mdls.registry,
        "read Branch.chat_model and Branch.parse_model",
    ),
    "Branch.mdls.shutdown": (
        lambda s, b: b.mdls.shutdown(),
        "leave it out; in 2.0.0 there is nothing to shut down",
    ),
    "Message.is_broadcast": (
        lambda s, b: Message(recipient=None).is_broadcast,
        "leave it out; no message of 2.0.0 says how it is delivered, and its value is that of recipient is None",
    ),
    "Message.is_direct": (
        lambda s, b: Message().is_direct,
        "leave it out; no message of 2.0.0 says how it is delivered, and its value is that of recipient is not None",
    ),
    "MessageContent.render": (
        lambda s, b: ActionRequestContent(function="look").render(),
        "read rendered, which it gives back",
    ),
    "Message.image_content": (
        lambda s, b: Message().image_content,
        "take the parts of type image_url from its rendered, when that is a list",
    ),
    "ActionRequestContent.render_compact": (
        lambda s, b: ActionRequestContent(function="look").render_compact(),
        RENDERED,
    ),
    "ActionResponseContent.render_summary": (
        lambda s, b: ActionResponseContent(output=1).render_summary(),
        RENDERED,
    ),
    "Node.touch": (lambda s, b: Node(content=1).touch(), FIELDS),
    "Node.soft_delete": (lambda s, b: Kept(content=1).soft_delete(), FIELDS),
    "Node.restore": (lambda s, b: Kept(content=1).restore(), FIELDS),
    "Node.rehash": (lambda s, b: Kept(content=1).rehash(), FIELDS),
    "Event.assert_completed": (
        lambda s, b: an_operation().assert_completed(),
        "compare its status with EventStatus.COMPLETED",
    ),
    "Event.as_fresh_event": (lambda s, b: an_operation().as_fresh_event(), "lionagi 1.x keeps it"),
    "TaskGroup.start": (
        lambda s, b: starting_a_task(),
        "call start_soon with an asyncio.Event that the function sets, and wait for the event",
    ),
    "CapacityLimiter.remaining_tokens": (
        lambda s, b: CapacityLimiter(2).remaining_tokens,
        "read available_tokens",
    ),
    "CapacityLimiter.acquire_on_behalf_of": (
        lambda s, b: CapacityLimiter(2).acquire_on_behalf_of("one"),
        "call acquire; in 2.0.0 any task may release",
    ),
    "CapacityLimiter.release_on_behalf_of": (
        lambda s, b: releasing_for_another(),
        "call release; in 2.0.0 any task may release",
    ),
    "PluginRegistry.active_provider_targets": (
        lambda s, b: PluginRegistry.active_provider_targets(),
        "lionagi 1.x keeps it",
    ),
}


def test_every_method_that_leaves_has_a_program_here():
    assert METHODS_THAT_LEAVE.keys() == _removed.METHODS.keys()


@pytest.mark.parametrize("name", METHODS_THAT_LEAVE)
def test_a_method_that_leaves_is_said_once_where_a_program_uses_it(name):
    use_it, instead = METHODS_THAT_LEAVE[name]
    session = Session(default_branch=a_branch())

    async def program():
        found = use_it(session, session.default_branch)
        if inspect.isawaitable(found):
            await found

    [warning] = heard(program)
    assert str(warning.message) == f"lionagi 2.0.0 removes {name}: {instead}."
    assert warning.filename == __file__


def test_the_registry_of_models_may_still_be_set():
    branch, model = a_branch(), a_model()

    def program():
        branch.mdls.registry = {"chat": model}

    [warning] = heard(program)
    assert " removes Branch.mdls.registry: " in str(warning.message)
    assert branch.chat_model is model


def test_a_class_of_the_programs_own_is_not_taken_for_a_model_call():
    session = Session(default_branch=a_branch())
    [warning] = heard(lambda: session.observe(type("APICalling", (), {})) and None)
    assert " removes Session.observe: " in str(warning.message)


@needs_hub
async def test_what_lionagi_does_with_them_itself_is_not_said():
    """A Session with an observer, a gate and a hook bus runs a tool, a chat and a flow."""
    from lionagi import Builder

    session = Session(default_branch=a_branch(*[text("one")] * 6, tools=[add]))
    seen = []
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        session.observe(object, handler=lambda event, _: seen.append(event))
        session.gate(lambda *_: True)
        session.hooks.on(HookPoint.TOOL_PRE, lambda **_: seen.append("asked"))
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        branch = session.default_branch
        await branch.act({"function": "add", "arguments": {"a": 1}})
        await branch.communicate("go")
        builder = Builder()
        builder.add_operation("communicate", instruction="one")
        await session.flow(builder.get_graph())
        session.new_branch()
        session.split(branch)
        branch.clone()
    assert "asked" in seen and len(seen) > 3


@needs_hub
def test_the_signals_of_a_graph_an_engine_runs_reach_the_observer_where_warnings_are_errors():
    """The engine sends each signal in a task of its own, above which there is only the program's loop."""
    from lionagi import Builder
    from lionhub.orchestration.engines import Engine

    session = Session(default_branch=a_branch(text("one")))
    seen = []
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        session.observe(object, handler=lambda event, _: seen.append(type(event).__name__))
    builder = Builder()
    builder.add_operation("communicate", instruction="go")

    async def program():
        await Engine().new_run(session=session).run_dag(builder.get_graph())

    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        asyncio.run(program())
    assert [name for name in seen if name.startswith("Node")] == [
        "NodeQueued",
        "NodeStarted",
        "NodeCompleted",
    ]


async def test_a_method_that_leaves_still_answers_what_it_did():
    session = Session(default_branch=a_branch())
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        session.gate(lambda action: action == "read")
        assert await session.authorize("read") is True
        assert await session.authorize("write") is False
        assert await session.default_branch.authorize("write") is False
        session.clear_gate()
        assert await session.authorize("write") is True
        kept = Kept(content=1)
        first = kept.rehash()
        assert first and first == kept.rehash()
        kept.content = 2
        assert kept.rehash() != first


# ------ programs that use none of them


@kept
async def chats():
    branch = a_branch(text("one"), text("two"), system="Be short.")
    await branch.chat("hi")
    await branch.communicate("hi")
    list(branch.messages)
    branch.system, branch.tools, branch.metadata, branch.chat_model.model_name


@kept
async def an_answer_in_a_form():
    class Answer(BaseModel):
        value: int

    branch = a_branch(text('{"value": 1}'), text('{"value": 2}'))
    await branch.operate(instruction="go", response_format=Answer, reason=False)
    await branch.communicate("go", response_format=Answer)
    await branch.parse('{"value": 3}', response_format=Answer)


@kept
async def tools_the_model_was_offered():
    async def look(at: str, more: list[str] | None = None) -> str:
        """Looks."""
        return at

    def total(**numbers) -> int:
        """Adds them."""
        return sum(numbers.values())

    branch = a_branch(calls("add", a=1), tools=[add])
    branch.register_tools([look, Tool(func_callable=drop), Point])
    branch.register_tools(Tool(func_callable=total, request_options=Point))
    await branch.operate(instruction="go", actions=True, verbose_action=True)
    await branch.act({"function": "look", "arguments": {"at": "here"}}, strategy="sequential")
    for arguments in ({}, {"a": 1, "b": 2}):  # the function refuses them in 1.x too
        await branch.act({"function": "add", "arguments": arguments}, suppress_errors=True)


@kept
async def the_tools_of_a_server():
    from lionagi import MCPSecurityConfig

    async with a_server("/mcp/ssed") as file:
        tools = await lionagi.load_mcp_tools(file, mcp_security=MCPSecurityConfig.trusted())
        branch = a_branch(tools=tools)
    assert list(branch.tools) == ["mcp__one__look"]


@kept
async def loads_what_1_x_saved_with_its_logs():
    branch = a_branch(tools=[add])
    await branch.act({"function": "add", "arguments": {"a": 1}})
    with unwarned():
        saved = branch.to_dict(include_log_config=True)
    assert saved["logs"] and saved["log_config"]
    model = branch.chat_model
    Branch.from_dict(saved, chat_model=model, parse_model=model)


@kept
async def takes_a_schema_for_what_is_not_read():
    branch = a_branch(text("one"), text("two"))
    for ask in (branch.operate, branch.communicate):
        await ask(instruction="go", response_format=A_SCHEMA, skip_validation=True)


@kept
async def splits_a_branch():
    session = Session(default_branch=a_branch())
    await session.asplit(session.default_branch)


@kept
async def thinks_in_rounds():
    branch = a_branch(text('{"analysis": "one", "extension_needed": false}'), text("done"))
    await branch.ReAct(instruction="go")


@kept
async def runs():
    branch = a_branch(text("one"), text("two"))
    async for _ in branch.run("go", max_turns=3):
        pass
    await branch.operate(instruction="go")


@kept
async def a_flow():
    from lionagi import Builder

    session = Session(default_branch=a_branch(*[text("one")] * 6))
    builder = Builder()
    first = builder.add_operation("communicate", instruction="one")
    builder.add_operation("operate", depends_on=[first], instruction="two")
    await session.flow(builder.get_graph())


@kept
async def copies_and_saves():
    branch = a_branch(tools=[add], system="Be short.")
    branch.clone()
    session = Session(default_branch=branch)
    session.split(branch)
    branch.chat_model.copy()
    branch.chat_model.to_dict()
    branch.to_dict(), session.to_dict()


@kept
def asks_what_2_0_answers_alike():
    branch, session = a_branch(system="Be short."), Session(default_branch=a_branch())
    message = branch.messages[0]
    assert message in branch.messages and [message] == list(branch.messages)
    assert session.default_branch in session.branches and len(list(session.branches)) == 1
    graph, node = a_graph()
    assert node.id in graph.internal_nodes and graph.internal_nodes[node.id] is node
    assert len(list(graph.internal_nodes.values())) == 2 and len(graph.internal_edges) == 1
    assert set(graph.internal_nodes.keys()) == {n.id for n in graph.internal_nodes.values()}


@kept(hub=True)
def what_a_program_leaves_out():
    Branch(), Session()
    Branch.from_dict(Branch().to_dict())
    Session.from_dict(Session().to_dict())
    values = {"queue_capacity": None, "capacity_refresh_time": 60, "exit_hook": False}
    iModel(**OPENAI, cache_control=False, **values)
    iModel(provider=settings.LIONAGI_CHAT_PROVIDER, api_key=KEY)  # the settings name its model


@kept(hub=True)
def a_server_that_speaks_the_chat_protocol():
    for where in (HERE, "http://localhost:8000/v1", "http://127.0.0.1:8000/v1"):
        iModel(**MINE, base_url=where, openai_compatible=True)


@pytest.mark.parametrize("program", KEPT)
def test_a_program_that_uses_none_hears_nothing(program):
    assert [str(w.message) for w in heard(program)] == []


A_PROGRAM_OF_BOTH = """
import asyncio

from pydantic import BaseModel, create_model

from lionagi import Branch, Builder, Node, Session, load_mcp_tools
from lionagi.operations.fields import ActionRequestModel, ActionResponseModel, Reason
from lionagi.testing import TestBranch


class Answer(BaseModel):
    value: int
    reason: Reason | None = None
    steps: list[str] = []


def add(a: int, b: int) -> int:
    return a + b


def text(content):
    return {"type": "text", "content": content}


async def main():
    branch = TestBranch.from_responses(
        [text("one"), text('{"value": 2}'), text("three"), text("four")], tools=[add], system="Be short."
    )
    assert await branch.chat("hi") == "one"
    assert (await branch.operate(instruction="go", response_format=Answer)).value == 2
    await branch.act({"function": "add", "arguments": {"a": 1, "b": 2}})
    session = Session(default_branch=branch)
    builder = Builder()
    first = builder.add_operation("communicate", instruction="one")
    builder.add_operation("communicate", depends_on=[first], instruction="two")
    await session.flow(builder.get_graph())
    branch.clone()
    Branch.from_dict(Branch().to_dict())


asyncio.run(main())
form = create_model("Form", value=(int, ...))
assert form(value=1).value == 1
assert Node.from_dict(Node(content=1).to_dict()).content == 1
print("done")
"""


def test_a_program_of_1_x_and_2_0_runs_with_every_warning_an_error(tmp_path):
    program = tmp_path / "program.py"
    program.write_text(A_PROGRAM_OF_BOTH)
    ran = subprocess.run(  # noqa: S603
        [sys.executable, "-W", "error", str(program)],
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, sys.path))},
        timeout=60,
    )
    assert (ran.returncode, ran.stdout) == (0, "done\n"), ran.stderr


# ------ whose line it is

PROBE = """
import asyncio

async def _ask(branch):
    await branch.chat("hi", include_token_usage_to_model=True)

def ask(branch):
    asyncio.run(_ask(branch))

def run(program):
    asyncio.run(program)

def start(server, program):
    server(program)
"""


def probe(name):
    """The functions above, as if a module of that name held them."""
    module = {"__name__": name}
    exec(compile(PROBE, f"<{name}>", "exec"), module)  # noqa: S102
    return module


@pytest.mark.parametrize(
    "name",
    [
        "aterminate_process_group",
        "capture_group_witnesses",
        "observe_process_group_leader",
        "prepare_process_group_env",
        "terminate_process_group",
    ],
)
def test_a_function_for_process_groups_is_said_to_the_program_after_lionhub_took_it(name):
    take = f"from lionagi.ln import {name}"
    assert not heard(lambda: exec(take, {"__name__": "lionhub.tools"}))
    assert len(heard(lambda: exec(take, {"__name__": "program"}))) == 1


@pytest.mark.parametrize(
    ("run", "said"),
    [
        ("lionagi_studio.a_server", 0),
        ("lionhub.a_command", 0),
        ("a_program.__main__", 1),
        (None, 1),
    ],
)
def test_a_module_run_as_main_is_whose_it_is_by_the_name_it_is_run_by(run, said):
    spec = run and importlib.machinery.ModuleSpec(run, None)
    module = {"__name__": "__main__", "__spec__": spec}
    take = "from lionagi.ln.concurrency import sleep"
    assert len(heard(lambda: exec(take, module))) == said


def test_what_lionhub_uses_is_not_said():
    assert len(heard(lambda: probe("a_program")["ask"](a_branch()))) == 1
    assert heard(lambda: probe("lionhub.a_module")["ask"](a_branch())) == []
    assert heard(lambda: probe("lionagi_studio.a_module")["ask"](a_branch())) == []


def test_what_runs_in_a_loop_of_lionhub_is_not_said():
    async def ask(branch):
        task = asyncio.create_task(branch.chat("hi", include_token_usage_to_model=True))
        await task

    assert len(heard(lambda: probe("a_program")["run"](ask(a_branch())))) == 1
    assert heard(lambda: probe("lionhub.a_module")["run"](ask(a_branch()))) == []
    server = probe("a_server")["run"]  # a server the hub starts, which runs the loop
    assert len(heard(lambda: probe("a_program")["start"](server, ask(a_branch())))) == 1
    assert heard(lambda: probe("lionhub.a_module")["start"](server, ask(a_branch()))) == []


def test_a_call_in_a_task_is_said_at_the_line_that_runs_the_loop():
    async def ask():
        branch = a_branch(text("one"), text("two"))
        asked = [branch.chat("hi", include_token_usage_to_model=True) for _ in range(2)]
        await asyncio.gather(*asked)

    said = heard(ask)
    assert [w.filename for w in said] == [__file__, __file__]
    assert "asyncio.run(result)" in linecache.getline(__file__, said[0].lineno)


def test_a_flow_makes_its_calls_for_the_program():
    from lionagi import Builder

    async def ask():
        session = Session(default_branch=a_branch())
        builder = Builder()
        builder.add_operation("operate", instruction="go", exclude_fields=["reason"])
        await session.flow(builder.get_graph())

    [warning] = heard(ask)
    assert "exclude_fields= of Branch.operate" in str(warning.message)
    assert warning.filename == __file__


def test_a_model_made_in_a_validator_is_said_at_the_validator():
    class Mine(BaseModel):
        @model_validator(mode="after")
        def _made(self):
            iModel(**SCRIPTED, limit_requests=3)  # said
            return self

    [warning] = heard(Mine)
    assert linecache.getline(__file__, warning.lineno).rstrip().endswith("# said")


def test_a_tool_is_said_once_wherever_it_is_registered():
    tool = Tool(func_callable=add, preprocessor=dict)
    assert len(heard(lambda: [a_branch(tools=[tool]) for _ in range(2)])) == 1


def test_a_clone_says_nothing_of_the_tools_it_is_handed():
    with unwarned():
        branch = a_branch(tools=[Tool(func_callable=add, preprocessor=dict)])
    assert heard(branch.clone) == []


@needs_hub
def test_only_a_function_the_program_registers_has_its_annotations_evaluated(monkeypatch):
    """Python evaluates an annotation written as text. That is done for a function the program wrote and
    registered, and never for a tool that something else describes: an MCP server, a plugin, a request model."""
    from lionagi.plugins.registry import PluginRegistry

    read = []
    real = typing.get_type_hints

    def hints(owner, *args, **kwargs):
        read.append(owner)
        return real(owner, *args, **kwargs)

    def look(at: "str") -> str:
        """Looks."""
        return at

    class Where(BaseModel):
        at: str

    async def of_a_plugin():
        branch = a_branch()
        done = await branch.act({"function": "look", "arguments": {"at": "here"}})
        assert done[0].output == "here"

    server = {"look": {"command": "no-such-program"}}
    monkeypatch.setattr(typing, "get_type_hints", hints)
    heard(lambda: a_branch().register_tools(server))
    of_a_server = Tool(mcp_config=server)
    heard(lambda: a_branch().register_tools(of_a_server))
    heard(lambda: a_branch().register_tools(Tool(func_callable=look, request_options=Where)))
    with monkeypatch.context() as m:
        found = SimpleNamespace(plugin_name="theirs", target="look")
        m.setattr(PluginRegistry, "resolve_tool_target", lambda name: found)
        m.setattr(PluginRegistry, "activate_target", lambda plugin, target: look)
        heard(of_a_plugin)
    assert look not in read and of_a_server.func_callable not in read
    heard(lambda: a_branch().register_tools(look))
    assert look in read


@needs_hub
def test_a_run_of_an_agent_takes_max_turns_and_a_chat_does_not():
    agent = iModel(**CLAUDE)
    branch, given = a_branch(), {"max_turns": 3}
    assert heard(lambda: _removed.check_call(branch, "run", given, imodel=agent)) == []
    [warning] = heard(lambda: _removed.check_call(branch, "chat", given, imodel=agent))
    assert "max_turns= of claude_code" in str(warning.message)


def test_an_attribute_a_model_does_not_have_is_no_attribute():
    model = a_model()
    with unwarned():
        del model.exit_hook
    for ask in (getattr, delattr):
        with pytest.raises(AttributeError, match="has no attribute 'exit_hook'"):
            ask(model, "exit_hook")


def test_a_line_is_told_once():
    model = a_model()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("default")
        for _ in range(3):
            model.copy(share_session=True)
    assert [w.category for w in caught if w.category is not ResourceWarning] == [DeprecationWarning]


def test_a_run_param_has_every_field_set():
    from lionagi.operations.types import RunParam

    with unwarned():
        param = RunParam(snapshot_dir="here")
    assert [name for name in param.field_names() if not hasattr(param, name)] == []
    assert (param.snapshot_dir, param.stream_persist) == ("here", False)


def test_python_shows_it_to_the_program_that_is_run_and_to_no_other():
    with warnings.catch_warnings(record=True) as caught:
        warnings.resetwarnings()
        warnings.filterwarnings("default", category=DeprecationWarning, module="__main__")
        warnings.simplefilter("ignore", append=True)
        probe("a_package")["ask"](a_branch())
        assert caught == []
        probe("__main__")["ask"](a_branch())
    assert [w.filename for w in caught] == ["<__main__>"]


def test_the_settings_for_a_stalled_agent_are_said_when_a_run_uses_them(monkeypatch):
    async def run():
        branch = a_branch()
        monkeypatch.setattr(
            type(TestBranch.scripted(branch)), "streams_first_output_early", True, raising=False
        )
        async for _ in branch.run("go"):
            pass

    before = settings.model_fields_set
    monkeypatch.setattr(
        type(settings), "model_fields_set", before - {"LIONAGI_WORKER_IDLE_TIMEOUT"}
    )
    assert heard(run) == []
    monkeypatch.setattr(type(settings), "model_fields_set", {"LIONAGI_WORKER_IDLE_TIMEOUT"})
    [warning] = heard(run)
    assert "removes LIONAGI_WORKER_IDLE_TIMEOUT" in str(warning.message)


class _Odd:
    """A model of a program's own that has none of what a check reads."""

    is_cli = False
    endpoint = object()


@pytest.mark.parametrize("model", [_Odd(), object(), "a name"], ids=["odd", "object", "name"])
def test_a_check_takes_whatever_it_is_given(model):
    branch, odd = a_branch(), object()
    given = {"interpret_kwargs": odd, "response_kwargs": 3, "middle": odd, "temperature": odd}
    said = heard(lambda: _removed.check_call(branch, "ReAct", given, imodel=model))
    assert [str(w.message).partition(":")[0] for w in said] == [
        "lionagi 2.0.0 removes interpret_kwargs= of Branch.ReAct",
        "lionagi 2.0.0 removes middle= of Branch.ReAct",
    ]
