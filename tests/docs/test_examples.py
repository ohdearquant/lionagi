# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Every Python example of the documentation and of the README runs as it is written.

A comment on the line above an example says what the model answers in it, as a JSON list: a text, an object,
or a call as ``{"call": name, "arguments": {...}}``. An example under ``<!-- needs a server -->`` is only read.
"""

import ast
import asyncio
import inspect
import json
import re
from pathlib import Path

import pytest

from lionagi import iModel
from lionagi.testing import StructuredResponse, TextResponse, ToolCallResponse

DOCS = Path(__file__).parents[2] / "docs"
EXAMPLE = re.compile(r"(?:^<!-- (.*?) -->\n)?^```python\n(.*?)^```$", re.S | re.M)
ANSWERS = "the model answers: "
UNREAD = ("adr", "governance", "internals", "releases")
QUOTED = re.compile(r"^````.*?^````$", re.S | re.M)  # an example of an example


def examples():
    for page in [DOCS.parent / "README.md", *sorted(DOCS.rglob("*.md"))]:
        name = page.relative_to(DOCS if page.is_relative_to(DOCS) else DOCS.parent)
        if name.parts[0] not in UNREAD:
            text = QUOTED.sub("", page.read_text(encoding="utf-8"))
            for n, (note, code) in enumerate(EXAMPLE.findall(text), 1):
                yield pytest.param(note, code, id=f"{name}:{n}")


def response(answer):
    if isinstance(answer, str):
        return TextResponse(content=answer)
    if "call" in answer:
        return ToolCallResponse(name=answer["call"], arguments=answer["arguments"])
    return StructuredResponse(data=answer)


@pytest.mark.parametrize(("note", "code"), examples())
async def test_an_example_runs(note, code, monkeypatch):
    program = compile(code, "example", "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
    if note == "needs a server":
        return
    answers = json.loads(note.removeprefix(ANSWERS)) if note else []
    script = iModel("scripted", script=[response(a) for a in answers])
    resolve = iModel._resolve

    def scripted(self, provider, model):
        if provider == "scripted":
            return resolve(self, provider, model)
        if not answers:
            return provider, model or "", script._base
        self.native_tools = True
        return provider, model, script._base

    monkeypatch.setattr(iModel, "_resolve", scripted)
    # an example reads it, and fails without
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "no token")
    if "asyncio.run(" in code:  # a whole program, with a loop of its own
        await asyncio.to_thread(exec, program, {"__name__": "__main__"})  # noqa: S102
    elif inspect.isawaitable(ran := eval(program, {"__name__": "example"})):  # noqa: S307
        await ran
    assert len(script._base._player.calls) == len(answers), (
        "the model was asked another number of times"
    )
