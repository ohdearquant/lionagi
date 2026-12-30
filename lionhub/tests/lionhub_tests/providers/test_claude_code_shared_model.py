# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Branches that share one CLI model each continue their own session, and a call that is no part of
a conversation, a parse repair or a rewrite of the user's text, continues and leaves none."""

from __future__ import annotations

import asyncio

import pytest
from pydantic import BaseModel

import lionhub.providers.anthropic.claude_code as cc
from lionagi.service.imodel import iModel
from lionagi.session.branch import Branch


class Answer(BaseModel):
    number: int


class _CLI:
    """A stand-in for the CLI's process: it starts a session for a command line that resumes none, and
    goes on in the one named otherwise."""

    def __init__(self):
        self.resumed: list[str | None] = []
        self.prompts: list[str] = []
        self.answers: list[str] = []
        self.wait: asyncio.Event | None = None

    async def __call__(self, cmd, **kwargs):
        resumed = cmd[cmd.index("--resume") + 1] if "--resume" in cmd else None
        self.resumed.append(resumed)
        self.prompts.append(kwargs.get("stdin_data") or "")
        turn = len(self.resumed)
        session = resumed or f"session-{turn}"
        text = self.answers.pop(0) if self.answers else f"answer {turn}"
        yield {"type": "system", "subtype": "init", "session_id": session}
        if self.wait is not None:
            await self.wait.wait()
        yield {
            "type": "assistant",
            "message": {"id": f"m{turn}", "content": [{"type": "text", "text": text}]},
        }
        yield {
            "type": "result",
            "subtype": "success",
            "result": text,
            "is_error": False,
            "session_id": session,
            "usage": {"input_tokens": 10, "output_tokens": 5},
        }


@pytest.fixture
def cli(monkeypatch, tmp_path):
    stand_in = _CLI()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cc, "resolve_claude_cli", lambda: "claude")
    monkeypatch.setattr(cc, "ndjson_from_cli", stand_in)
    return stand_in


def _model() -> iModel:
    return iModel(provider="claude_code", model="claude-sonnet-5-5", api_key="test-key")


async def _say(branch: Branch, how: str, text: str) -> None:
    if how == "run":
        async for _ in branch.run(text):
            pass
    else:
        await branch.chat_and_record(text)


async def _at_once(cli: _CLI, *turns) -> None:
    """Run ``turns`` so that each has reached the CLI before any of them is answered."""
    before = len(cli.resumed)
    cli.wait = asyncio.Event()
    calls = [asyncio.create_task(turn) for turn in turns]

    async def all_reached() -> None:
        while len(cli.resumed) < before + len(calls):
            await asyncio.sleep(0)

    try:
        await asyncio.wait_for(all_reached(), timeout=10)
    finally:
        cli.wait.set()
        await asyncio.gather(*calls)  # a turn that failed says why
    cli.wait = None


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["run", "chat"])
async def test_branches_sharing_a_cli_model_do_not_continue_each_others_session(cli, how):
    model = _model()
    one, two = Branch(chat_model=model), Branch(chat_model=model)

    await _say(one, how, "the first branch's question")
    await _say(two, how, "the second branch's question")
    assert cli.resumed == [None, None]
    assert "the first branch's question" not in cli.prompts[1]

    # the model holds the second branch's session now, so the first one's next turn is sent whole
    await _say(one, how, "the first branch goes on")
    assert cli.resumed[2] is None
    assert "the first branch's question" in cli.prompts[2]
    assert "the second branch's question" not in cli.prompts[2]

    # and a branch whose session the model holds continues it, sent only what is new
    await _say(one, how, "once more")
    assert cli.resumed[3] == "session-3"
    assert "the first branch's question" not in cli.prompts[3]


@pytest.mark.asyncio
async def test_branches_calling_a_shared_cli_model_at_once_keep_their_sessions_apart(cli):
    model = _model()
    one, two = Branch(chat_model=model), Branch(chat_model=model)
    await _at_once(
        cli,
        _say(one, "chat", "the first branch's question"),
        _say(two, "chat", "the second branch's question"),
    )

    # the model holds the session of whichever call ended last, and only its branch continues it
    held = model.endpoint.session_id
    asked = cli.prompts[["session-1", "session-2"].index(held)]
    last, other = (one, two) if "the first branch's question" in asked else (two, one)
    await _say(last, "chat", "again")
    await _say(other, "chat", "again")
    assert cli.resumed[2:] == [held, None]


@pytest.mark.asyncio
async def test_a_parse_repair_leaves_the_conversations_session_as_it_was(cli):
    branch = Branch(chat_model=_model())
    await _say(branch, "chat", "hello")

    cli.answers = ['{"number": 7}']
    parsed = await branch.parse("no number here", response_format=Answer, max_retries=1)
    assert parsed == Answer(number=7)
    assert cli.resumed[1] is None  # the repair is a session of its own

    await _say(branch, "chat", "and then")
    assert cli.resumed[2] == "session-1"
    assert "reformat text" not in cli.prompts[2]


@pytest.mark.asyncio
async def test_a_rewrite_of_the_users_text_leaves_the_conversations_session_as_it_was(cli):
    branch = Branch(chat_model=_model())
    await _say(branch, "chat", "hello")
    await branch.interpret("make this clear")
    await _say(branch, "chat", "and then")
    assert cli.resumed == [None, None, "session-1"]


@pytest.mark.asyncio
async def test_a_session_set_on_the_model_is_continued_by_the_first_branch_that_calls_it(cli):
    model = _model()
    model.endpoint.session_id = "set-by-the-caller"
    one, two = Branch(chat_model=model), Branch(chat_model=model)
    await _say(one, "chat", "one")
    await _say(two, "chat", "two")
    assert cli.resumed == ["set-by-the-caller", None]


@pytest.mark.asyncio
@pytest.mark.parametrize("restored", [True, False])
@pytest.mark.parametrize("how", ["run", "chat"])
async def test_a_session_no_branch_owns_is_continued_by_one_of_two_that_call_at_once(
    cli, how, restored
):
    model = _model()
    held = "0b6f3c1e-5d0a-4f0e-9a51-7c2f4f9f3a10"
    if restored:
        model.endpoint.restore_session_id(held)
    else:
        model.endpoint.session_id = held
    one, two = Branch(chat_model=model), Branch(chat_model=model)
    await _at_once(
        cli,
        _say(one, how, "the first branch's question"),
        _say(two, how, "the second branch's question"),
    )
    assert sorted(cli.resumed, key=str) == [held, None]
    # whichever got it, the other never does
    asked = cli.prompts[cli.resumed.index(held)]
    other = two if "the first branch's question" in asked else one
    await _say(other, how, "again")
    assert cli.resumed[2] != held


@pytest.mark.asyncio
async def test_a_direct_call_continues_a_branchs_session_and_leaves_it_to_that_branch(cli):
    model = _model()
    one, two = Branch(chat_model=model), Branch(chat_model=model)
    await _say(one, "chat", "one")
    await model.invoke(messages=[{"role": "user", "content": "direct"}])
    await _say(two, "chat", "two")
    assert cli.resumed == [None, "session-1", None]


@pytest.mark.asyncio
async def test_a_session_the_caller_names_is_resumed_whoever_the_model_belongs_to(cli):
    model = _model()
    one, two = Branch(chat_model=model), Branch(chat_model=model)
    await _say(one, "chat", "one")
    await two.chat_and_record("two", resume="named-by-the-caller")
    # the model holds this branch's own session now, and the one named is resumed all the same
    async for _ in two.run("two again", resume="named-again"):
        pass
    async for _ in one.run("one again", resume="named-by-the-other"):
        pass
    assert cli.resumed[1:] == ["named-by-the-caller", "named-again", "named-by-the-other"]
