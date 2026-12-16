# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Characterize which compiler builds each model request, and how the two compilers differ.

Two functions turn a Branch's history into provider messages today.
``_prepare_run_kwargs`` builds the request for every model call the library makes.
``prepare_messages_for_chat`` is exported for callers that assemble their own request,
and no library module calls it. These tests pin both facts and the rendering each
compiler gives the same history, written against the code as it is.
"""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

import pytest
from pydantic import BaseModel

import lionagi
import lionagi.operations.chat._prepare as prepare_mod
import lionagi.operations.chat.chat as chat_mod
import lionagi.operations.run.run as run_mod
from lionagi.operations.types import ChatParam
from lionagi.protocols.messages import ActionRequest, prepare_messages_for_chat
from lionagi.session.branch import Branch
from lionagi.testing import TestBranch


class _Answer(BaseModel):
    x: int


@pytest.fixture
def compiles(monkeypatch):
    """Record which module's binding of the compiler each request goes through."""
    seen: list[str] = []
    for module, label in ((chat_mod, "chat"), (run_mod, "run")):
        real = module._prepare_run_kwargs

        def recording(*args, _real=real, _label=label, **kwargs):
            seen.append(_label)
            return _real(*args, **kwargs)

        monkeypatch.setattr(module, "_prepare_run_kwargs", recording)
    return seen


def test_chat_and_run_bind_the_same_compiler():
    assert chat_mod._prepare_run_kwargs is prepare_mod._prepare_run_kwargs
    assert run_mod._prepare_run_kwargs is prepare_mod._prepare_run_kwargs


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response", "call"),
    [
        pytest.param("hi", lambda b: b.chat("q"), id="chat"),
        pytest.param("hi", lambda b: b.communicate("q"), id="communicate"),
        pytest.param(
            '{"x": 2}',
            lambda b: b.parse("no json here", response_format=_Answer),
            id="parse-reformat-retry",
        ),
        pytest.param("better", lambda b: b.interpret("q"), id="interpret"),
    ],
)
@pytest.mark.parametrize("cli", [True, False], ids=["cli-model", "api-model"])
async def test_each_model_call_is_compiled_once_by_the_chat_binding(compiles, response, call, cli):
    branch = _scripted(response, cli=cli)
    await call(branch)
    assert len(TestBranch.calls(branch)) == 1
    assert compiles == ["chat"]


def _scripted(replies, *, cli: bool) -> Branch:
    """A scripted branch whose model reports the CLI or the API transport."""
    branch = TestBranch.from_text(replies)
    if not cli:
        branch.chat_model.endpoint.is_cli = False
    assert branch.chat_model.is_cli is cli
    return branch


@pytest.mark.asyncio
@pytest.mark.parametrize(("cli", "binding"), [(True, "run"), (False, "chat")])
async def test_operate_compiles_through_the_binding_of_its_models_transport(compiles, cli, binding):
    branch = _scripted('{"x": 1}', cli=cli)
    await branch.operate(instruction="q", response_format=_Answer)
    assert len(TestBranch.calls(branch)) == 1
    assert compiles == [binding]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cli", "interpret", "expected"),
    [
        (True, False, ["run", "run"]),
        (True, True, ["chat", "run", "run"]),
        (False, False, ["chat", "chat"]),
        (False, True, ["chat", "chat", "chat"]),
    ],
)
async def test_react_compiles_each_model_call_once(compiles, cli, interpret, expected):
    """Interpretation goes through chat; analysis and the answer go through operate."""
    replies = ['{"analysis": "a", "extension_needed": false}', '{"answer": "FINAL"}']
    if interpret:
        replies.insert(0, "a clearer task")
    branch = _scripted(replies, cli=cli)
    result = await branch.ReAct(
        instruct={"instruction": "solve"}, interpret=interpret, extension_allowed=False
    )
    assert result == "FINAL"
    assert len(TestBranch.calls(branch)) == len(expected)
    assert compiles == expected


@pytest.mark.asyncio
async def test_run_compiles_through_its_own_binding(compiles):
    branch = TestBranch.from_text("ok")
    chunks = [chunk async for chunk in branch.run("q")]
    assert chunks
    assert compiles == ["run"]


def _calls_to(name: str, path: Path) -> int:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    count = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            called = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
            if called == name:
                count += 1
    return count


def test_no_library_module_calls_prepare_messages_for_chat():
    package = Path(lionagi.__file__).parent
    modules = sorted(package.rglob("*.py"))
    assert len(modules) > 100
    callers = [p for p in modules if _calls_to("prepare_messages_for_chat", p)]
    assert callers == []
    # The same scan finds the calls this file makes.
    assert _calls_to("prepare_messages_for_chat", Path(__file__)) == 3


def _history() -> Branch:
    branch = TestBranch.from_text("unused", system="SYS-TEXT")
    branch.msgs.add_message(instruction="FIRST-QUESTION")
    branch.msgs.add_message(assistant_response="ASSISTANT-SAYS")
    request = ActionRequest(
        content={"function": "lookup", "arguments": {"key": "K1"}},
        sender="x",
        recipient="user",
    )
    branch.msgs.add_message(action_request=request)
    branch.msgs.add_message(action_request=request, action_output={"value": "TOOL-RESULT"})
    return branch


_EARLIER = {"role": "assistant", "content": "ASSISTANT-SAYS"}


def test_library_compiler_puts_system_text_in_guidance_and_tool_output_in_context():
    branch = _history()
    _ins, kwargs, _view = prepare_mod._prepare_run_kwargs(branch, "CURRENT-PROMPT", ChatParam())
    assert kwargs["messages"] == [
        {"role": "user", "content": "Guidance: SYS-TEXT\nInstruction: FIRST-QUESTION"},
        _EARLIER,
        {
            "role": "user",
            "content": (
                "Instruction: CURRENT-PROMPT\nContext:\n- function: lookup\n  arguments:\n"
                "    key: K1\n  output:\n    value: TOOL-RESULT"
            ),
        },
    ]


def test_exported_compiler_prefixes_system_text_and_renders_the_tool_response():
    branch = _history()
    ins, _kwargs, _view = prepare_mod._prepare_run_kwargs(branch, "CURRENT-PROMPT", ChatParam())
    messages = prepare_messages_for_chat(branch.messages, new_instruction=ins)
    assert messages == [
        {"role": "user", "content": "Instruction: |-\n  SYS-TEXT\n\n  FIRST-QUESTION"},
        _EARLIER,
        {
            "role": "user",
            "content": (
                "Instruction: CURRENT-PROMPT\nContext:\n- |-\n  Function: lookup\n  Arguments:\n"
                "    key: K1\n  Output:\n    value: TOOL-RESULT"
            ),
        },
    ]


def test_exported_compiler_with_aggregate_actions_summarizes_the_round():
    branch = _history()
    ins, _kwargs, _view = prepare_mod._prepare_run_kwargs(branch, "CURRENT-PROMPT", ChatParam())
    messages = prepare_messages_for_chat(
        branch.messages, new_instruction=ins, aggregate_actions=True
    )
    current = re.sub(r"time: \d+", "time: <t>", messages[-1]["content"])
    assert messages[:-1] == [
        {"role": "user", "content": "Instruction: |-\n  SYS-TEXT\n\n  FIRST-QUESTION"},
        _EARLIER,
    ]
    assert current == (
        "Instruction: CURRENT-PROMPT\nContext:\n- |\n  round: 1\n  time: <t>\n  actions:\n"
        "    - lookup(key='K1'): value: TOOL-RESULT"
    )


def test_neither_compiler_sends_the_bare_action_request():
    branch = _history()
    ins, kwargs, _view = prepare_mod._prepare_run_kwargs(branch, "CURRENT-PROMPT", ChatParam())
    exported = prepare_messages_for_chat(branch.messages, new_instruction=ins)
    for messages in (kwargs["messages"], exported):
        assert [m["role"] for m in messages] == ["user", "assistant", "user"]
        assert sum(json.dumps(m).count("K1") for m in messages) == 1
