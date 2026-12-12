# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""KhiveInjectionProvider runs its recall, graph and compose reads together.

The khive transport is replaced by a fake that answers each read by its verb, so a test can
hold one read open until the others have started, fail one read, or set the order in which
the reads finish."""

import asyncio

import pytest

import lionhub.tools.khive_injection as injection
from lionhub.tools.khive_injection import (
    ComposePolicy,
    GraphPolicy,
    KhiveInjectionPolicy,
    KhiveInjectionProvider,
)

# A provider that reads one after another never starts the second read while the first
# waits for it, so the reads that wait on each other would hang; this bounds that wait so
# the test fails instead.
_DEADLINE_S = 5.0


def _recalled(content="remembered fact"):
    return {"results": [{"ok": True, "tool": "memory.recall", "result": [{"content": content}]}]}


def _composed(text="corpus frame"):
    return {"results": [{"ok": True, "tool": "knowledge.compose", "result": text}]}


def _refused(tool):
    return {"results": [{"ok": False, "tool": tool, "error": {"kind": "denied", "message": "no"}}]}


def _no_neighbors():
    return {"results": [{"ok": True, "tool": "neighbors", "result": {"neighbors": []}}]}


def _verb(ops):
    for verb in ("memory.recall", "knowledge.compose", "neighbors"):
        if ops.startswith(verb + "(") or ops.startswith("[" + verb + "("):
            return verb
    raise AssertionError(f"unexpected khive request: {ops}")


def _provider(*, graph=False):
    return KhiveInjectionProvider(
        KhiveInjectionPolicy(
            profile_id="tester-recall-v1",
            compose=ComposePolicy(enabled=True, max_tokens=2000),
            graph=GraphPolicy(enabled=graph, anchors=("proj",) if graph else ()),
        )
    )


class _Instruction:
    rendered = "fix the parser"


class _Msgs:
    last_response = None


class _Branch:
    name = "tester"
    msgs = _Msgs()


async def _provide(provider):
    """The injected text and the degradation reason, both read in the task that ran
    ``provide()``: the reason is per task, and ``wait_for`` runs its awaitable in a task of
    its own."""

    async def run():
        text = await provider.provide(_Branch(), _Instruction())
        return text, provider.degradation_reason

    return await asyncio.wait_for(run(), _DEADLINE_S)


@pytest.mark.asyncio
async def test_the_recall_graph_and_compose_reads_are_in_flight_together(monkeypatch):
    started: set[str] = set()
    all_started = asyncio.Event()

    async def call(ops, mcp_config):
        verb = _verb(ops)
        started.add(verb)
        if started == {"memory.recall", "knowledge.compose", "neighbors"}:
            all_started.set()
        await all_started.wait()
        if verb == "memory.recall":
            return _recalled()
        if verb == "knowledge.compose":
            return _composed()
        return _no_neighbors()

    monkeypatch.setattr(injection, "_call_khive", call)

    text, reason = await _provide(_provider(graph=True))

    assert "remembered fact" in text
    assert "corpus frame" in text
    assert reason is None


@pytest.mark.asyncio
async def test_a_recall_transport_failure_keeps_the_compose_block(monkeypatch):
    async def call(ops, mcp_config):
        if _verb(ops) == "memory.recall":
            raise ConnectionError("khive went away")
        return _composed()

    monkeypatch.setattr(injection, "_call_khive", call)

    text, reason = await _provide(_provider())

    assert text is not None and "corpus frame" in text
    assert "remembered fact" not in text
    assert reason == "transport_failure:ConnectionError"


@pytest.mark.asyncio
async def test_a_compose_transport_failure_keeps_the_recall_block(monkeypatch):
    async def call(ops, mcp_config):
        if _verb(ops) == "knowledge.compose":
            raise TimeoutError("compose timed out")
        return _recalled()

    monkeypatch.setattr(injection, "_call_khive", call)

    text, reason = await _provide(_provider())

    assert text is not None and "remembered fact" in text
    assert "corpus frame" not in text
    assert reason == "transport_failure:TimeoutError"


@pytest.mark.asyncio
async def test_no_injection_when_every_read_fails_in_transport(monkeypatch):
    async def call(ops, mcp_config):
        raise ConnectionError("khive went away")

    monkeypatch.setattr(injection, "_call_khive", call)

    text, reason = await _provide(_provider())

    assert text is None
    assert reason == "transport_failure:ConnectionError"


@pytest.mark.asyncio
async def test_the_reason_reported_follows_read_order_not_finish_order(monkeypatch):
    # Compose finishes first and recall last. The reported reason is still compose's, as
    # when the reads ran one after another: recall, then graph, then compose.
    compose_done = asyncio.Event()

    async def call(ops, mcp_config):
        if _verb(ops) == "knowledge.compose":
            compose_done.set()
            return _refused("knowledge.compose")
        await compose_done.wait()
        await asyncio.sleep(0)
        return _refused("memory.recall")

    monkeypatch.setattr(injection, "_call_khive", call)

    text, reason = await _provide(_provider())

    assert "khive recall unavailable" in text
    assert "khive compose unavailable" in text
    assert reason == "op_refused:knowledge.compose"


@pytest.mark.asyncio
async def test_a_read_that_degrades_alone_reports_its_reason(monkeypatch):
    # Each read may run in a task of its own; the reason it sets has to reach the caller.
    async def call(ops, mcp_config):
        if _verb(ops) == "memory.recall":
            return _refused("memory.recall")
        return _composed()

    monkeypatch.setattr(injection, "_call_khive", call)

    text, reason = await _provide(_provider())

    assert "corpus frame" in text
    assert reason == "op_refused:memory.recall"
