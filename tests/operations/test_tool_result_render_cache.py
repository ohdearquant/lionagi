# Copyright (c) 2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Warm compiler work and provider-visible bytes for historical and pending results."""

from types import SimpleNamespace

import orjson
import pytest

from lionagi.conversation._compile import compile_chat
from lionagi.libs.schema.minimal_yaml import MinimalDumper
from lionagi.protocols.messages import ActionResponse
from lionagi.session.branch import Branch


def _branch():
    return Branch(chat_model=lambda view: "an answer")


def _compile(branch, *, bound=None, cached=True, ins=None):
    """The request as bytes. With `cached=False` nothing that was rendered before is used, or kept."""
    ins = ins or branch.msgs.create_instruction(instruction="current instruction")
    kept = [(m, dict(m._render_cache)) for m in branch.messages]
    if not cached:
        for message, _ in kept:
            message._render_cache.clear()
    model = SimpleNamespace(tool_result_max_chars=bound)
    try:
        made = compile_chat(branch, ins, progression=None, blocks=(), model=model)
    finally:
        if not cached:
            for message, was in kept:
                message._render_cache.clear()
                message._render_cache.update(was)
    asked = [[turn.role, turn.content] for turn in (*made.history, *made.inputs)]
    return orjson.dumps(asked, default=str)


async def _history():
    branch = _branch()
    results = []
    for i in range(3):
        await branch.msgs.a_add_message(
            instruction=f"read item {i}", context=[{"known": [0, False]}]
        )
        await branch.msgs.a_add_message(assistant_response=f"reading item {i}")
        for j in range(2):
            result = ActionResponse(
                content={
                    "function": "reader",
                    "arguments": {"item": [i, j]},
                    "output": {"lines": [f"item {i}.{j}\n\n", {"value": "one"}]},
                }
            )
            await branch.msgs._a_add_built_response(result)
            results.append(result)
    return branch, results


@pytest.mark.asyncio
@pytest.mark.parametrize("bound", [None, 1024])
async def test_each_tool_result_is_rendered_once_across_compiles(monkeypatch, bound):
    branch, results = await _history()
    expected = _compile(branch, bound=bound, cached=False)
    renders = []
    original = MinimalDumper.represent_mapping

    def count(dumper, tag, mapping, *args, **kwargs):
        if isinstance(mapping, dict) and mapping.get("function") == "reader":
            renders.append(tuple(mapping["arguments"]["item"]))
        return original(dumper, tag, mapping, *args, **kwargs)

    monkeypatch.setattr(MinimalDumper, "represent_mapping", count)
    assert _compile(branch, bound=bound) == expected
    once = [tuple(result.arguments["item"]) for result in results]
    assert renders == once
    assert _compile(branch, bound=bound) == expected
    assert renders == once

    results[1].content.output["lines"][1]["value"] = "two"
    results[-1].content.arguments["item"][0] = 8
    changed = _compile(branch, bound=bound)
    assert renders == [*once, (0, 1), (8, 1)]
    assert changed != expected
    assert changed == _compile(branch, bound=bound, cached=False)


@pytest.mark.asyncio
async def test_a_changed_bound_retained_count_and_recovery_position_use_current_bytes():
    from lionagi.protocols.messages._result_projection import _ProjectionError

    branch, results = await _history()
    target = results[-1]
    target.content.output = "0123456789" * 600
    unbounded = _compile(branch)
    previous = None
    for bound, kept in [(1024, None), (2048, None), (2048, [350]), (1024, [282])]:
        if kept is not None:
            target.metadata["context_clip_kept"] = kept
        warm = _compile(branch, bound=bound)
        assert warm == _compile(branch, bound=bound, cached=False)
        assert warm != previous and warm != unbounded
        previous = warm
    old_index = len(branch.msgs.progression) - 1
    branch.msgs.messages.progression.order.remove(results[0].id)
    changed_position = _compile(branch, bound=1024)
    assert f"index={old_index - 1}".encode() in changed_position
    assert changed_position == _compile(branch, bound=1024, cached=False)
    target.metadata["context_clip_kept"] = [-1]
    with pytest.raises(_ProjectionError, match="nonnegative"):
        _compile(branch, bound=1024)


@pytest.mark.asyncio
async def test_untracked_result_and_ambiguous_context_use_the_full_current_values():
    branch, results = await _history()
    inner = {"label": "before"}
    results[-1].content.output = (inner,)
    current = branch.msgs.create_instruction(
        instruction="next",
        context=["__lionagi_tool_result_tail__", {"basis": [1, 0]}],
        tool_schemas=[{"name": "reader"}],
        images=["data:image/png;base64,YQ=="],
    )
    for label in ("before", "after"):
        inner["label"] = label
        warm = _compile(branch, ins=current)
        assert warm == _compile(branch, ins=current, cached=False)
        assert label.encode() in warm
        assert "tool_result_item" not in results[-1]._render_cache


@pytest.mark.asyncio
async def test_merged_result_sequence_ends_and_deduplication_match_the_whole_document():
    branch, results = await _history()
    for result in results[-2:]:
        result.content.output = {"label": "ends in real newlines\n\n"}
        result.content.arguments = {"item": 0}
    duplicate = {"function": "reader", "arguments": {"item": 0}, "output": results[-1].output}
    for trailing_tools in ([], [{"name": "reader"}]):
        for context in (
            [],
            [duplicate],
            ["__lionagi_tool_result_tail__"],
            ["before", "also before\n\n"],
        ):
            ins = branch.msgs.create_instruction(
                instruction="current\n\n", context=context, tool_schemas=trailing_tools
            )
            warm = _compile(branch, ins=ins)
            assert warm == _compile(branch, ins=ins, cached=False)
            assert b"ends in real newlines" in warm


@pytest.mark.asyncio
async def test_equal_ids_in_independent_branches_keep_separate_result_bytes():
    import copy
    import pickle

    branch, results = await _history()
    assert b"reading item" in _compile(branch)
    source = results[-1]
    for clone in (
        copy.deepcopy(source),
        pickle.loads(pickle.dumps(source)),
        ActionResponse.from_dict(source.to_dict()),
    ):
        assert clone.id == results[-1].id and not clone._render_cache
        clone.content.output = "independent-account-result"
        other = _branch()
        await other.msgs.a_add_message(instruction="account B")
        await other.msgs.a_add_message(assistant_response="reading")
        await other.msgs._a_add_built_response(clone)
        assert b"independent-account-result" in _compile(other)
        assert b"independent-account-result" not in _compile(branch)
        assert _compile(other) == _compile(other, cached=False)


@pytest.mark.asyncio
async def test_replacing_a_cached_nested_payload_preserves_deepcopy():
    import copy

    from lionagi.protocols.messages.action_response import ActionResponseContent

    branch, results = await _history()
    _compile(branch)
    source = results[-1]
    source.content = ActionResponseContent(function="reader", output="replacement")
    clone = copy.deepcopy(source)
    assert not clone._render_cache and clone.output == "replacement"


def test_a_result_edited_after_collection_cannot_publish_old_bytes_under_its_new_revision():
    from lionagi.protocols.messages._result_render import _ResultItem

    response = ActionResponse(content={"function": "reader", "output": "old output"})
    collected = _ResultItem.collect(response, None)
    response.content.output = "current output"
    assert "old output" in collected.render()
    assert "tool_result_item" not in response._render_cache
    assert "current output" in _ResultItem.collect(response, None).render()


def test_legacy_result_content_without_revision_tracking_stays_uncached():
    from lionagi.protocols.messages._result_render import _ResultItem

    legacy = SimpleNamespace(function="reader", arguments={}, output="legacy output")
    response = ActionResponse.model_construct(content=legacy)
    assert "legacy output" in _ResultItem.collect(response, None).render()
    assert not response._render_cache
