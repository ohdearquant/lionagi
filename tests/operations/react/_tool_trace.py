# Copyright (c) 2023-2025, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Script only model replies while exercising real ReAct, parsing and tools."""

import json

from lionagi.operations.ReAct.utils import ReActAnalysis
from lionagi.runtime.spec import spec_name
from lionagi.testing import TestBranch
from tests.conversation._programs import command, out


def said(turn, form=ReActAnalysis):
    """One turn as a model writes it: its calls are commands, and its answer is in OUT{}."""
    answer = {name: value for name, value in turn.items() if name != "action_requests"}
    if len(answer) == len(turn):
        return json.dumps(answer)
    asked = enumerate(turn["action_requests"])
    calls = [command(f"c{n}", call["function"], **call["arguments"]) for n, call in asked]
    return "\n".join([*calls, out(spec_name(form), **answer)])


def tool_branch(rounds, tools, answer):
    """Build a branch whose model replies are scripted and whose tools really run.

    Each tool-executing branch logs its events and would dump them to ``./data/logs``
    at interpreter exit; the config below keeps a test run from writing there.
    """
    responses = [
        said({"analysis": "Use the requested tools", "extension_needed": False, **data})
        for data in rounds
    ]
    responses.append(json.dumps({"answer": answer}))
    return TestBranch.from_text(
        responses,
        tools=tools,
        log_config={"auto_save_on_exit": False},
    )
