# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import json
import pickle
import subprocess
import sys
from pathlib import Path

import pytest

from lionagi.protocols.action.lion_tool import LionTool
from lionagi.protocols.action.tool import Tool
from lionagi.session.branch import Branch

pytestmark = pytest.mark.unit


def echo(value):
    return value


def test_lion_tool_remains_abstract():
    class IncompleteTool(LionTool):
        pass

    for abstract_tool in (LionTool, IncompleteTool):
        with pytest.raises(TypeError, match="abstract"):
            abstract_tool()


@pytest.mark.parametrize("form", ["class", "instance"])
def test_branch_adapts_nominal_tools(form):
    calls = []
    adapted = Tool(func_callable=echo)

    class ConcreteTool(LionTool):
        def __init__(self):
            calls.append("constructed")

        def to_tool(self) -> Tool:
            calls.append("adapted")
            return adapted

    supplied = ConcreteTool if form == "class" else ConcreteTool()
    branch = Branch(chat_model=lambda view: "")
    branch.register_tools(supplied)

    assert calls == ["constructed", "adapted"]
    assert branch.tools["echo"] is adapted


def test_branch_does_not_adapt_unrelated_duck():
    calls = []

    class DuckTool:
        is_lion_system_tool = True
        system_tool_name = "duck"

        def to_tool(self) -> Tool:
            calls.append("adapted")
            return Tool(func_callable=echo)

    duck = DuckTool()
    assert not isinstance(duck, LionTool)
    branch = Branch(chat_model=lambda view: "")
    with pytest.raises(TypeError, match="a tool is a function"):
        branch.register_tools(duck)
    assert calls == []
    assert "echo" not in branch.tools


def test_new_pickle_uses_core_module():
    payload = pickle.dumps(LionTool, protocol=0)

    assert b"clionagi.protocols.action.lion_tool\nLionTool\n" in payload
    assert pickle.loads(payload) is LionTool
