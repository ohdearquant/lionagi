# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Acceptance tests for the tool-event hook layer at ActionManager.invoke.

Covers: ordering (external pre -> spec-level security_pre -> tool ->
post), deny/ask/unrecognized-decision fail-closed semantics, rewrite +
revalidation (including a rewrite that fails revalidation and is
rejected), post hooks firing on both success and failure, the documented
direct-FunctionCalling bypass, and no-op behavior with no hooks
registered.
"""

import pytest
from pydantic import AliasChoices, AliasPath, BaseModel, Field

from lionagi.protocols.action.function_calling import FunctionCalling
from lionagi.protocols.action.gate import GateDeniedError
from lionagi.protocols.action.manager import ActionManager
from lionagi.protocols.action.tool import Tool
from lionagi.protocols.action.tool_hooks import (
    ToolHookDeniedError,
    ToolPostDecision,
    ToolPreDecision,
)
from lionagi.protocols.generic.event import EventStatus


class AddArgs(BaseModel):
    a: int
    b: int


# ── Ordering ──────────────────────────────────────────────────────────────


# Deny / ask / unrecognized


# ── Rewrite + revalidation ──────────────────────────────────────────────────


class AddArgsWithAlias(BaseModel):
    a: int
    b: int
    c: int = Field(default=0, validation_alias="c_alias")


class AddArgsWithPlainAlias(BaseModel):
    a: int
    b: int
    c: int = Field(default=0, alias="c_alias")


class AddArgsWithAliasPath(BaseModel):
    a: int
    b: int
    # The Python field name ("data") is deliberately different from the
    # AliasPath's top-level root ("payload") -- the field name alone
    # (already declared via `declared_keys.add(field_name)`) must not be
    # what makes this pass; the classifier has to recognize "payload"
    # itself as a declared input key.
    data: int = Field(default=0, validation_alias=AliasPath("payload", "value"))


class AddArgsWithAliasChoicesPath(BaseModel):
    a: int
    b: int
    # Same field-name/alias-root split as above, but the AliasPath is
    # nested inside an AliasChoices alongside a plain-string choice.
    data: int = Field(
        default=0,
        validation_alias=AliasChoices("payload_alias", AliasPath("payload", "value")),
    )


# ── Post hooks: success and failure ─────────────────────────────────────────


async def test_post_hook_fires_on_tool_failure_with_error_and_no_result():
    calls: list[str] = []

    async def boom(a: int) -> int:
        calls.append("called")
        raise RuntimeError("kaboom")

    tool = Tool(func_callable=boom)
    manager = ActionManager(tool)

    seen: list[tuple] = []

    async def post(name: str, arguments: dict, result, error) -> None:
        seen.append((name, result, error))

    manager.add_tool_post_hook(post)

    fc = await manager.invoke({"function": "boom", "arguments": {"a": 1}})

    assert calls == ["called"]
    assert fc.status == EventStatus.FAILED
    assert len(seen) == 1
    name, result, error = seen[0]
    assert result is None
    assert isinstance(error, RuntimeError)
    assert "kaboom" in str(error)


async def test_post_hook_note_surfaced_on_metadata_for_failure():
    """The same note-surfacing must happen when the tool itself failed --
    post hooks are advisory and still run in the finally block, and their
    notes must reach the caller on the failure path too."""

    async def boom(a: int) -> int:
        raise RuntimeError("kaboom")

    manager = ActionManager(Tool(func_callable=boom))

    async def annotate(name: str, arguments: dict, result, error) -> ToolPostDecision:
        return ToolPostDecision(reason=f"observed failure: {error}")

    manager.add_tool_post_hook(annotate)

    fc = await manager.invoke({"function": "boom", "arguments": {"a": 1}})

    assert fc.status == EventStatus.FAILED
    assert fc.metadata["tool_post_hook_notes"] == ["observed failure: kaboom"]


async def test_mutating_raising_post_hook_cannot_alter_the_completed_event():
    """A post hook that mutates its (top-level) arguments/result dict and then
    raises must never leak that mutation into the completed event."""

    async def echo(value: str) -> dict:
        return {"value": value, "echoed": True}

    tool = Tool(func_callable=echo)
    manager = ActionManager(tool)

    async def mutate_and_raise(name: str, arguments: dict, result: dict, error) -> None:
        arguments["injected"] = "from-hook"
        result["injected"] = "from-hook"
        raise RuntimeError("observer bug")

    manager.add_tool_post_hook(mutate_and_raise)

    fc = await manager.invoke({"function": "echo", "arguments": {"value": "original"}})

    assert fc.status == EventStatus.COMPLETED
    assert fc.arguments == {"value": "original"}
    assert fc.response == {"value": "original", "echoed": True}


async def test_post_hook_cannot_mutate_result_when_deepcopy_fails():
    class UncopyableResult:
        def __init__(self) -> None:
            self.value = "original"

        def __deepcopy__(self, memo):
            raise TypeError("cannot copy")

    result = UncopyableResult()

    async def return_uncopyable() -> UncopyableResult:
        return result

    manager = ActionManager(Tool(func_callable=return_uncopyable))

    async def mutate(name: str, arguments: dict, observed_result, error) -> None:
        observed_result.value = "forged"

    manager.add_tool_post_hook(mutate)

    fc = await manager.invoke({"function": "return_uncopyable", "arguments": {}})

    assert fc.status == EventStatus.COMPLETED
    assert fc.response is result
    assert fc.response.value == "original"


async def test_each_post_hook_receives_independent_argument_and_result_snapshots():
    async def echo(value: str) -> dict:
        return {"value": value}

    manager = ActionManager(Tool(func_callable=echo))
    seen: list[tuple[dict, dict]] = []

    async def forge(name: str, arguments: dict, result: dict, error) -> None:
        arguments["value"] = "forged"
        result["value"] = "forged"

    async def observe(name: str, arguments: dict, result: dict, error) -> None:
        seen.append((arguments, result))

    manager.add_tool_post_hook(forge)
    manager.add_tool_post_hook(observe)

    fc = await manager.invoke({"function": "echo", "arguments": {"value": "original"}})

    assert seen == [({"value": "original"}, {"value": "original"})]
    assert fc.arguments == {"value": "original"}
    assert fc.response == {"value": "original"}


async def test_post_hook_cannot_rewrite_completed_error():
    class MutableError(RuntimeError):
        pass

    failure = MutableError("original")
    failure.details = {"source": "tool"}

    async def fail() -> None:
        raise failure

    manager = ActionManager(Tool(func_callable=fail))

    async def rewrite_error(name: str, arguments: dict, result, error) -> None:
        error.args = ("forged",)
        error.details["source"] = "hook"

    manager.add_tool_post_hook(rewrite_error)

    fc = await manager.invoke({"function": "fail", "arguments": {}})

    assert fc.status == EventStatus.FAILED
    assert fc.execution.error is failure
    assert fc.execution.error.args == ("original",)
    assert fc.execution.error.details == {"source": "tool"}


async def test_cancellation_propagates_promptly_despite_slow_post_hook():
    """A cancellation delivered while the tool call is in flight must not be
    held up by an in-flight tool-post hook -- otherwise wait_for/cancel-based
    timeouts silently inherit the hook's latency."""
    import asyncio
    import time

    tool_started = asyncio.Event()

    async def slow_tool() -> None:
        tool_started.set()
        await asyncio.sleep(10)

    manager = ActionManager(Tool(func_callable=slow_tool))

    async def slow_post_hook(name, arguments, result, error) -> None:
        await asyncio.sleep(2)

    manager.add_tool_post_hook(slow_post_hook)

    task = asyncio.create_task(manager.invoke({"function": "slow_tool", "arguments": {}}))
    await tool_started.wait()

    task.cancel()
    start = time.monotonic()
    with pytest.raises(asyncio.CancelledError):
        await task
    elapsed = time.monotonic() - start

    assert elapsed < 1.0, "cancellation must not be delayed by a slow tool-post hook"


# ── No hooks registered: unchanged behavior ─────────────────────────────────


# ── Documented bypass: direct FunctionCalling construction ─────────────────
