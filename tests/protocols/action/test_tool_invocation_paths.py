# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Characterization of the two paths into a tool.

The act path (``operations/act/act.py``) asks the hooks of the Session and the
Branch; a direct ``FunctionCalling`` call does not.
Pinned here: the full order of the act path, what still refuses a direct call
(manager pre-hooks, plugin trust, a Tool's processors and argument validation),
the record a manager pre-hook denial leaves and what the caller receives, and
where the manager hooks sit relative to a Tool's own processors.
"""

from __future__ import annotations

import pytest
from pydantic import BaseModel

from lionagi import Branch, Session
from lionagi.ln.types import Unset
from lionagi.operations.act.act import _act
from lionagi.plugins.discovery import discover_plugins
from lionagi.plugins.registry import PluginRegistry
from lionagi.plugins.trust import trust_plugin
from lionagi.protocols.action.manager import ActionManager
from lionagi.protocols.action.tool import Tool
from lionagi.protocols.action.tool_hooks import (
    ToolHookDeniedError,
    ToolPostDecision,
    ToolPreDecision,
)
from lionagi.protocols.generic.event import EventStatus
from lionagi.protocols.messages import ActionRequest, ActionResponse

PLUGIN_MANIFEST = """\
name = "greeter"
version = "0.1.0"
lionagi = ">=0.0,<100.0"

[[capabilities.tools]]
name = "greet"
target = "tools/impl.py:do_greet"
"""

PLUGIN_FILES = {"tools/impl.py": "def do_greet():\n    return 'hi from plugin'\n"}


# ``match_tool`` reaches the plugin registry for every name: a registered tool is
# checked for a plugin that shadows it, and a miss is resolved against the plugins.
# Either way the registry discovers bundles under the git root, the cwd and its
# parents, and ``~/.lionagi``. Without this the file would read the developer's real
# plugins.
pytestmark = pytest.mark.usefixtures("plugin_home")


class AddArgs(BaseModel):
    a: int
    b: int


async def _deny_add(name: str, arguments: dict) -> ToolPreDecision:
    return ToolPreDecision(decision="deny", reason="not today")


def _branch_with_add() -> tuple[Branch, list[tuple[int, int]]]:
    calls: list[tuple[int, int]] = []

    def add(a, b):
        """Add two numbers."""
        calls.append((a, b))
        return a + b

    branch = Branch()
    branch.register_tools([add])
    return branch, calls


# ── the order of the act path ─────────────────────────────────────────────


async def test_the_managers_hooks_are_outside_those_of_the_session_and_the_branch():
    branch, _ = _branch_with_add()
    order: list[str] = []

    def tool(a, b):
        order.append("tool")
        return a + b

    branch.register_tools([tool], update=True)
    session = Session(default_branch=branch)
    session.before(lambda run, call, arguments: order.append("session-before"))
    session.after(lambda run, call, arguments, result: order.append("session-after"))
    branch.before(lambda run, call, arguments: order.append("branch-before"))
    branch.after(lambda run, call, arguments, result: order.append("branch-after"))
    branch._action_manager.add_tool_pre_hook(lambda name, arguments: order.append("manager-pre"))
    branch._action_manager.add_tool_post_hook(
        lambda name, arguments, result, error: order.append("manager-post")
    )

    result = await _act(branch, {"function": "tool", "arguments": {"a": 1, "b": 2}})

    assert result.output == 3
    assert order == [
        "manager-pre",
        "session-before",
        "branch-before",
        "tool",
        "session-after",
        "branch-after",
        "manager-post",
    ]


async def test_a_managers_own_call_asks_the_hooks_of_the_session():
    branch, calls = _branch_with_add()
    session = Session(default_branch=branch)
    gate_calls: list[str] = []
    session.before(lambda run, call, arguments: gate_calls.append(call.name))

    func_call = await branch._action_manager.invoke(
        {"function": "add", "arguments": {"a": 2, "b": 3}}
    )

    assert gate_calls == ["add"]
    assert func_call.status == EventStatus.COMPLETED
    assert func_call.response == 5
    assert calls == [(2, 3)]


# ── what can still refuse a call on the direct path ────────────────────────


async def test_a_manager_pre_hook_refuses_before_the_hooks_of_the_session():
    branch, calls = _branch_with_add()
    session = Session(default_branch=branch)
    gate_calls: list[str] = []
    session.before(lambda run, call, arguments: gate_calls.append(call.name))
    branch._action_manager.add_tool_pre_hook(_deny_add)

    func_call = await branch._action_manager.invoke(
        {"function": "add", "arguments": {"a": 1, "b": 2}}
    )

    assert gate_calls == []
    assert calls == []
    assert func_call.status == EventStatus.FAILED
    assert isinstance(func_call.execution.error, ToolHookDeniedError)


async def test_untrusted_plugin_tool_is_refused_before_any_manager_hook(write_plugin):
    write_plugin("p1", PLUGIN_MANIFEST, files=PLUGIN_FILES)
    assert [d.manifest.name for d in discover_plugins()] == [
        "greeter"
    ]  # it is there, and not trusted
    PluginRegistry.reset()
    manager = ActionManager()
    seen: list[str] = []
    manager.add_tool_pre_hook(lambda name, arguments: seen.append(name) or None)

    with pytest.raises(ValueError, match="Function greet is not registered"):
        await manager.invoke({"function": "greet", "arguments": {}})

    assert seen == []


async def test_trusted_plugin_tool_runs_direct_but_a_manager_pre_hook_can_still_refuse_it(
    write_plugin,
):
    write_plugin("p1", PLUGIN_MANIFEST, files=PLUGIN_FILES)
    trust_plugin(next(d for d in discover_plugins() if d.dir_name == "p1"))
    PluginRegistry.reset()
    manager = ActionManager()

    allowed = await manager.invoke({"function": "greet", "arguments": {}})
    assert allowed.status == EventStatus.COMPLETED
    assert allowed.response == "hi from plugin"

    manager.add_tool_pre_hook(_deny_add)
    refused = await manager.invoke({"function": "greet", "arguments": {}})
    assert refused.status == EventStatus.FAILED
    assert isinstance(refused.execution.error, ToolHookDeniedError)
    assert refused.response is None


async def test_plugin_tool_is_resolved_fresh_on_each_call_and_never_enters_the_registry(
    write_plugin,
):
    write_plugin("p1", PLUGIN_MANIFEST, files=PLUGIN_FILES)
    trust_plugin(next(d for d in discover_plugins() if d.dir_name == "p1"))
    PluginRegistry.reset()
    manager = ActionManager()

    first = manager.match_tool({"function": "greet", "arguments": {}}).func_tool
    second = manager.match_tool({"function": "greet", "arguments": {}}).func_tool

    assert first.id != second.id
    assert "greet" not in manager.registry


@pytest.mark.parametrize(
    "arguments",
    [{"a": 1}, {"a": "not-a-number", "b": 2}],
    ids=["missing-required-field", "wrong-type"],
)
async def test_invalid_arguments_refuse_the_call_before_any_hook(arguments):
    calls: list[tuple[int, int]] = []

    def add(a, b):
        calls.append((a, b))
        return a + b

    manager = ActionManager(Tool(func_callable=add, request_options=AddArgs))
    seen: list[str] = []
    manager.add_tool_pre_hook(lambda name, arguments: seen.append(name) or None)
    manager.add_tool_post_hook(lambda name, arguments, result, error: seen.append("post"))

    with pytest.raises(ValueError, match="validation error for FunctionCalling"):
        await manager.invoke({"function": "add", "arguments": arguments})

    assert seen == []
    assert calls == []


async def test_strict_tool_rejects_extra_arguments_before_any_hook():
    def add(a, b):
        return a + b

    manager = ActionManager(Tool(func_callable=add, strict_func_call=True))
    seen: list[str] = []
    manager.add_tool_pre_hook(lambda name, arguments: seen.append(name) or None)

    with pytest.raises(ValueError, match="arguments must match the function schema"):
        await manager.invoke({"function": "add", "arguments": {"a": 1, "b": 2, "c": 3}})

    assert seen == []


# ── a manager pre-hook denial: the record and what the caller receives ─────


async def test_direct_denial_record_shape():
    def add(a, b):
        return a + b

    manager = ActionManager(Tool(func_callable=add, request_options=AddArgs))
    manager.add_tool_pre_hook(_deny_add)

    func_call = await manager.invoke({"function": "add", "arguments": {"a": 1, "b": 2}})

    assert func_call.status == EventStatus.FAILED
    assert func_call.response is None
    assert func_call.arguments == {"a": 1, "b": 2}
    error = func_call.execution.error
    assert isinstance(error, ToolHookDeniedError)
    assert (error.hook_name, error.reason) == ("_deny_add", "not today")
    assert str(error) == "_deny_add: not today"
    assert func_call.execution.duration is Unset
    assert func_call.to_dict()["execution"] == {
        "status": "failed",
        "duration": None,
        "response": None,
        "error": {"error": "ToolHookDeniedError", "message": "_deny_add: not today"},
        "retryable": None,
    }


async def test_a_hook_that_raises_is_recorded_as_a_denial_naming_the_hook():
    def add(a, b):
        return a + b

    def broken_hook(name: str, arguments: dict) -> None:
        raise RuntimeError("policy backend down")

    manager = ActionManager(Tool(func_callable=add))
    manager.add_tool_pre_hook(broken_hook)

    func_call = await manager.invoke({"function": "add", "arguments": {"a": 1, "b": 2}})

    assert func_call.status == EventStatus.FAILED
    assert isinstance(func_call.execution.error, ToolHookDeniedError)
    assert func_call.execution.error.hook_name == "broken_hook"
    assert func_call.execution.error.reason == "hook error: policy backend down"


async def test_denial_discards_earlier_rewrites_and_skips_later_hooks():
    seen_by_hook: list[tuple[str, dict]] = []
    seen_by_post: list[dict] = []

    def add(a, b):
        return a + b

    def rewriter(name: str, arguments: dict) -> dict:
        seen_by_hook.append(("rewriter", dict(arguments)))
        return {"a": 100, "b": 200}

    def denier(name: str, arguments: dict) -> ToolPreDecision:
        seen_by_hook.append(("denier", dict(arguments)))
        return ToolPreDecision(decision="deny", reason="no")

    def never_reached(name: str, arguments: dict) -> None:
        seen_by_hook.append(("never_reached", dict(arguments)))

    manager = ActionManager(Tool(func_callable=add))
    for hook in (rewriter, denier, never_reached):
        manager.add_tool_pre_hook(hook)
    manager.add_tool_post_hook(
        lambda name, arguments, result, error: seen_by_post.append(dict(arguments))
    )

    func_call = await manager.invoke({"function": "add", "arguments": {"a": 1, "b": 2}})

    assert func_call.status == EventStatus.FAILED
    assert func_call.execution.error.reason == "no"
    assert seen_by_hook == [("rewriter", {"a": 1, "b": 2}), ("denier", {"a": 100, "b": 200})]
    assert func_call.arguments == {"a": 1, "b": 2}
    assert seen_by_post == [{"a": 1, "b": 2}]


async def test_pre_hooks_chain_rewrites_in_registration_order():
    seen: list[dict] = []

    def add(a, b):
        return a + b

    def first(name: str, arguments: dict) -> dict:
        seen.append(dict(arguments))
        return {"a": arguments["a"] + 10, "b": arguments["b"]}

    def second(name: str, arguments: dict) -> ToolPreDecision:
        seen.append(dict(arguments))
        return ToolPreDecision(decision="allow", updated_input={"a": arguments["a"], "b": 0})

    manager = ActionManager(Tool(func_callable=add))
    manager.add_tool_pre_hook(first)
    manager.add_tool_pre_hook(second)

    func_call = await manager.invoke({"function": "add", "arguments": {"a": 1, "b": 2}})

    assert seen == [{"a": 1, "b": 2}, {"a": 11, "b": 2}]
    assert func_call.response == 11
    assert func_call.arguments == {"a": 11, "b": 0}


async def test_act_returns_a_manager_denial_as_error_and_message_and_records_the_failed_call():
    branch, calls = _branch_with_add()
    branch._action_manager.add_tool_pre_hook(_deny_add)

    result = await _act(
        branch, {"function": "add", "arguments": {"a": 1, "b": 2}}, suppress_errors=True
    )

    assert calls == []
    assert result.function == "add"
    assert result.arguments == {"a": 1, "b": 2}
    assert result.output == {
        "error": "_deny_add: not today",
        "message": "Error invoking action 'add': _deny_add: not today",
    }

    requests = [m for m in branch.messages if isinstance(m, ActionRequest)]
    responses = [m for m in branch.messages if isinstance(m, ActionResponse)]
    assert len(requests) == 1
    assert [r.output for r in responses] == [
        {
            "error": "_deny_add: not today",
            "function": "add",
            "arguments": {"a": 1, "b": 2},
        }
    ]

    logs = list(branch._log_manager.logs)
    assert len(logs) == 1
    assert logs[0].content["function"] == "add"
    assert logs[0].content["execution"]["status"] == "failed"
    assert logs[0].content["execution"]["error"] == {
        "error": "ToolHookDeniedError",
        "message": "_deny_add: not today",
    }


async def test_act_denial_with_suppress_errors_false_raises_and_leaves_one_failed_log_and_one_response():
    branch, _ = _branch_with_add()
    branch._action_manager.add_tool_pre_hook(_deny_add)

    with pytest.raises(ToolHookDeniedError) as raised:
        await _act(
            branch, {"function": "add", "arguments": {"a": 1, "b": 2}}, suppress_errors=False
        )

    assert raised.value.hook_name == "_deny_add"

    logs = list(branch._log_manager.logs)
    assert len(logs) == 1
    assert logs[0].content["function"] == "add"
    assert logs[0].content["execution"]["status"] == "failed"
    assert logs[0].content["execution"]["error"] == {
        "error": "ToolHookDeniedError",
        "message": "_deny_add: not today",
    }

    responses = [m for m in branch.messages if isinstance(m, ActionResponse)]
    assert len(responses) == 1


# ── hook order relative to a Tool's own processors ─────────────────────────


async def test_post_hook_notes_are_attached_on_the_deny_path_too():
    def add(a, b):
        return a + b

    manager = ActionManager(Tool(func_callable=add))
    manager.add_tool_pre_hook(_deny_add)
    manager.add_tool_post_hook(
        lambda name, arguments, result, error: ToolPostDecision(reason="note-on-deny")
    )

    func_call = await manager.invoke({"function": "add", "arguments": {"a": 1, "b": 2}})

    assert func_call.status == EventStatus.FAILED
    assert func_call.metadata["tool_post_hook_notes"] == ["note-on-deny"]
