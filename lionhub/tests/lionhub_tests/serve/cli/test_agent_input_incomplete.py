# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""A turn that answered a prompt its CLI did not receive whole keeps its outcome, and the run
records the prompt writer's sentence as ``input_incomplete`` in run.json and on the ``--notify``
notice. An empty turn keeps failing with the sentence in its failure, and a run whose turns all
received their prompt carries no key."""

from __future__ import annotations

import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from lionagi.protocols.messages import AssistantResponse, AssistantResponseContent
from lionagi.service.types.stream_chunk import StreamChunk
from lionhub.providers.openai.codex import CodexCodeRequest, stream_codex_cli

from .test_agent_subscription_account import _capture

_SENTENCE = (
    "The CLI closed its input before the whole 72,000-byte prompt was written to it "
    "(BrokenPipeError), so it did not receive the whole prompt."
)
_TEXT = {"type": "item.completed", "item": {"type": "agent_message", "text": "answered"}}
_COMPLETED = {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 5}}


async def _chunks(events: list[dict]) -> list[StreamChunk]:
    async def fake_events(_request):
        for event in events:
            yield event

    collected = []
    with patch("lionhub.providers.openai.codex.stream_codex_cli_events", side_effect=fake_events):
        async for item in stream_codex_cli(CodexCodeRequest(prompt="x", verbose_output=False)):
            if isinstance(item, StreamChunk):
                collected.append(item)
    return collected


def _incomplete_chunks(chunks: list[StreamChunk]) -> list[StreamChunk]:
    return [c for c in chunks if c.type == "result" and "input_incomplete" in c.metadata]


# The codex stream


@pytest.mark.asyncio
async def test_a_turn_that_answered_carries_the_sentence_in_a_result_chunk_and_does_not_fail():
    chunks = await _chunks([_TEXT, _COMPLETED, {"type": "done", "input_incomplete": _SENTENCE}])

    (incomplete,) = _incomplete_chunks(chunks)
    assert incomplete.metadata == {"input_incomplete": _SENTENCE}
    assert not [c for c in chunks if c.is_error]


@pytest.mark.asyncio
async def test_a_turn_that_received_its_prompt_carries_nothing():
    chunks = await _chunks([_TEXT, _COMPLETED, {"type": "done"}])

    assert _incomplete_chunks(chunks) == []


@pytest.mark.asyncio
async def test_an_empty_turn_fails_with_the_sentence_and_no_result_chunk():
    chunks = await _chunks([_COMPLETED, {"type": "done", "input_incomplete": _SENTENCE}])

    assert _incomplete_chunks(chunks) == []
    (failure,) = [c for c in chunks if c.is_error]
    assert failure.metadata.get("empty_turn") is True
    assert _SENTENCE in failure.content


# Through a run, onto the reply


@pytest.mark.asyncio
async def test_the_run_puts_the_sentence_on_the_reply_and_the_agent_reads_it_back():
    from lionagi.operations.run.run import RunParam, run
    from lionagi.service.imodel import iModel
    from lionagi.session.branch import Branch
    from lionhub.serve.cli.agent import _newest_input_incomplete

    chunks = await _chunks([_TEXT, _COMPLETED, {"type": "done", "input_incomplete": _SENTENCE}])
    model = iModel(provider="openai", model="gpt-5.5-codex", api_key="test_key")
    model.endpoint = SimpleNamespace(
        is_cli=True, session_id=None, to_dict=lambda: {"type": "fake_cli"}
    )
    model.streaming_process_func = None

    async def create_event(**kw):
        return object()

    async def stream(api_call=None):
        for chunk in chunks:
            yield chunk

    model.create_event = create_event
    model.executor = SimpleNamespace(append=AsyncMock(), config={})
    model.stream = stream
    branch = Branch()
    branch.chat_model = model
    started_at = time.time()

    async for _ in run(branch, "hi", RunParam()):
        pass

    replies = [m for m in branch.msgs.messages if isinstance(m, AssistantResponse)]
    assert replies[-1].metadata["model_response"]["input_incomplete"] == _SENTENCE
    # The usage the turn reported is still on the same reply.
    assert replies[-1].metadata["model_response"]["usage"] == _COMPLETED["usage"]
    assert _newest_input_incomplete(branch, started_at) == _SENTENCE


def _reply(text: str, model_response: dict | None, created_at: float) -> AssistantResponse:
    reply = AssistantResponse(
        content=AssistantResponseContent(assistant_response=text),
        sender="assistant",
        recipient="user",
        created_at=created_at,
    )
    if model_response is not None:
        reply.metadata["model_response"] = model_response
    return reply


def test_only_this_runs_replies_count_and_the_newest_wins():
    from lionagi.session.branch import Branch
    from lionhub.serve.cli.agent import _newest_input_incomplete

    branch = Branch()
    for reply in (
        _reply("earlier run", {"input_incomplete": "from an earlier run"}, 100.0),
        _reply("first", {"input_incomplete": "first turn"}, 200.0),
        _reply("second", {"input_incomplete": "second turn"}, 300.0),
        _reply("third", {"usage": {}}, 400.0),
        _reply("fourth", {"input_incomplete": 7}, 500.0),
        _reply("fifth", None, 600.0),
    ):
        branch.msgs.messages.include(reply)

    assert _newest_input_incomplete(branch, 150.0) == "second turn"
    assert _newest_input_incomplete(branch, 50.0) == "second turn"
    assert _newest_input_incomplete(branch, 350.0) is None


# run.json and the notice


@pytest.mark.asyncio
@pytest.mark.parametrize("reported", [_SENTENCE, None], ids=["short-read", "whole"])
async def test_run_json_records_the_sentence_only_when_a_turn_reported_it(
    monkeypatch, tmp_path, reported
):
    from lionagi import Branch
    from lionhub.serve.cli.agent import _run_agent
    from lionhub.serve.cli.orchestrate._notify import _run_record_fields

    seen = _capture(monkeypatch, tmp_path)

    async def operate(self, instruction=None, **kw):
        response = {"usage": {}} if reported is None else {"input_incomplete": reported}
        await self.msgs.a_add_message(assistant_response=_reply("ok", response, time.time()))
        return "ok"

    monkeypatch.setattr(Branch, "operate", operate)

    await _run_agent("claude_code/sonnet", "do it")

    final = json.loads(seen["manifest"][-1])
    assert final.get("input_incomplete") == reported
    assert ("input_incomplete" in final) is (reported is not None)
    # The run keeps its outcome.
    assert final["status"] == "completed"
    run = SimpleNamespace(read_manifest=lambda: final)
    expected = {} if reported is None else {"input_incomplete": reported}
    assert {
        key: value for key, value in _run_record_fields(run).items() if key == "input_incomplete"
    } == expected


@pytest.mark.parametrize(
    ("recorded", "expected"),
    [(_SENTENCE, {"input_incomplete": _SENTENCE}), ("", {}), (3, {}), (None, {})],
    ids=["sentence", "empty", "not-text", "absent"],
)
def test_the_notice_copies_input_incomplete_only_as_text(recorded, expected):
    from lionhub.serve.cli.orchestrate._notify import _run_record_fields

    manifest = {"status": "completed"}
    if recorded is not None:
        manifest["input_incomplete"] = recorded
    assert _run_record_fields(SimpleNamespace(read_manifest=lambda: manifest)) == expected
