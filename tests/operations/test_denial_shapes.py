# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Characterize the shape of a tool-call denial at each enforcement layer.

A pre-hook of the ActionManager that refuses records a failed call. The tests pin what the
model sees next (the chat history), what the caller receives, and what is logged. A refusal by
`before` of a Session or a Branch is in tests/conversation/test_hooks_and_events.py.
"""

from __future__ import annotations

import pytest

from lionagi import Branch
from lionagi.operations.act.act import _act
from lionagi.operations.fields import ActionResponseModel
from lionagi.protocols.action.tool_hooks import (
    ActionGovernanceDeniedError,
    ToolHookDeniedError,
    ToolPreDecision,
)
from lionagi.protocols.generic.event import EventStatus
from lionagi.protocols.messages import ActionResponse

# Every test that reaches ActionManager.match_tool runs the plugin-shadow lookup,
# which scans `.lionagi` from the git root, the cwd and its parents, and $HOME.
# Point HOME and cwd at a scratch dir so that lookup never reads the real tree.
pytestmark = pytest.mark.usefixtures("plugin_home")


def _add_tool():
    """An 'add' tool that records every execution, so a test can prove a denial never ran it.

    The callable is deliberately unannotated: a function schema is built from
    ``inspect.signature`` annotations, and under ``from __future__ import
    annotations`` they arrive as strings the schema builder cannot read.
    """
    calls: list[tuple[int, int]] = []

    def add(a, b):
        calls.append((a, b))
        return a + b

    return add, calls


def _responses(branch: Branch) -> list[ActionResponse]:
    return [m for m in branch.messages if isinstance(m, ActionResponse)]


def _log_status(branch: Branch) -> list[tuple[str, str | None]]:
    """(execution.status, error class name) for every logged call, in order."""
    out: list[tuple[str, str | None]] = []
    for log in branch.logs:
        execution = log.content["execution"]
        error = execution["error"]
        out.append((execution["status"], error.get("error") if isinstance(error, dict) else None))
    return out


# ── a manager pre-hook records a failed call ──────────────────────────────────


def _manager_hook(result=None, *, raises=None):
    async def hook(name, arguments):
        if raises is not None:
            raise raises
        return result

    return hook


_MANAGER_HOOK_ROWS = [
    (
        "deny",
        _manager_hook(ToolPreDecision(decision="deny", reason="manager says no")),
        "manager says no",
    ),
    (
        "ask",
        _manager_hook(ToolPreDecision(decision="ask", reason="needs a human")),
        "approval ('ask')",
    ),
    (
        "unrecognized-decision",
        _manager_hook(ToolPreDecision(decision="defer", reason="?")),
        "unrecognized decision 'defer'",
    ),
    ("unsupported-return", _manager_hook("not a decision"), "unsupported type str"),
    ("hook-raises", _manager_hook(raises=RuntimeError("hook broke")), "hook broke"),
]


@pytest.mark.parametrize(
    "label,hook,fragment", _MANAGER_HOOK_ROWS, ids=[row[0] for row in _MANAGER_HOOK_ROWS]
)
async def test_manager_pre_hook_records_a_failed_call(label, hook, fragment):
    """A manager pre-hook refusal (deny, ask, an unrecognized or unsupported
    return, or a raising hook) is captured as a failed FunctionCalling: the
    caller still gets a response carrying the reason, the history shows it, and
    the failed call is logged."""
    add, calls = _add_tool()
    branch = Branch()
    branch.register_tools([add])
    branch._action_manager.add_tool_pre_hook(hook)

    result = await _act(
        branch, {"function": "add", "arguments": {"a": 1, "b": 2}}, suppress_errors=True
    )

    # what the caller receives: a visible error, never a bare None
    assert isinstance(result, ActionResponseModel)
    assert result.output["error"] is not None
    assert fragment in str(result.output["error"])
    assert result.output["message"] == f"Error invoking action 'add': {result.output['error']}"

    # what the model sees next: the error response in history
    responses = _responses(branch)
    assert len(responses) == 1
    assert fragment in str(responses[0].output["error"])

    # what is persisted: a failed call recorded as the hook-denied governance error
    assert calls == []
    assert _log_status(branch) == [("failed", "ToolHookDeniedError")]
    failed = branch.logs[0].content
    assert failed["function"] == "add"
    assert failed["metadata"]["lion_class"].endswith("FunctionCalling")


async def test_manager_pre_hook_denial_raises_without_error_suppression():
    add, _ = _add_tool()
    branch = Branch()
    branch.register_tools([add])
    branch._action_manager.add_tool_pre_hook(
        _manager_hook(ToolPreDecision(decision="deny", reason="manager says no"))
    )

    with pytest.raises(ToolHookDeniedError, match="manager says no"):
        await _act(
            branch, {"function": "add", "arguments": {"a": 1, "b": 2}}, suppress_errors=False
        )


async def test_manager_pre_hook_denial_is_captured_on_the_managed_call():
    add, calls = _add_tool()
    branch = Branch()
    branch.register_tools([add])
    branch._action_manager.add_tool_pre_hook(
        _manager_hook(ToolPreDecision(decision="deny", reason="manager says no"))
    )

    denied = await branch._action_manager.invoke({"function": "add", "arguments": {"a": 1, "b": 2}})

    assert calls == []
    assert denied.status == EventStatus.FAILED
    assert isinstance(denied.execution.error, ActionGovernanceDeniedError)
