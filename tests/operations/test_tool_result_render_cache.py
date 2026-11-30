# Copyright (c) 2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0

"""Warm compiler work and provider-visible bytes for historical and pending results."""

from types import SimpleNamespace

import orjson
import pytest

from lionagi.libs.schema.minimal_yaml import MinimalDumper
from lionagi.operations.chat._prepare import _prepare_run_kwargs
from lionagi.operations.types import ChatParam
from lionagi.protocols.messages import ActionResponse
from lionagi.service.connections.endpoint import Endpoint
from lionagi.service.imodel import iModel
from lionagi.session.branch import Branch


def _branch():
    # Compilation needs a real message manager, but never sends a model request.
    endpoint = Endpoint(
        config={"name": "render-cache", "provider": "test", "endpoint": "chat", "auth_type": "none"}
    )
    return Branch(chat_model=iModel(endpoint=endpoint))


def _compile(branch, places, *, bound=None, cached=True, **kwargs):
    model = SimpleNamespace(
        endpoint=SimpleNamespace(places_prompt_cache=places), tool_result_max_chars=bound
    )
    _, request, _ = _prepare_run_kwargs(
        branch, "current instruction", ChatParam(), imodel=model, _use_render_cache=cached, **kwargs
    )
    return orjson.dumps(request)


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
@pytest.mark.parametrize("places", [False, True], ids=["merged", "placed"])
@pytest.mark.parametrize("bound", [None, 1024])
async def test_each_tool_result_is_rendered_once_across_compiles(monkeypatch, places, bound):
    branch, results = await _history()
    expected = _compile(branch, places, bound=bound, cached=False)
    renders = []
    original = MinimalDumper.represent_mapping

    def count(dumper, tag, mapping, *args, **kwargs):
        if isinstance(mapping, dict) and mapping.get("function") == "reader":
            renders.append(tuple(mapping["arguments"]["item"]))
        return original(dumper, tag, mapping, *args, **kwargs)

    monkeypatch.setattr(MinimalDumper, "represent_mapping", count)
    assert _compile(branch, places, bound=bound) == expected
    once = [tuple(result.arguments["item"]) for result in results]
    assert renders == once
    assert _compile(branch, places, bound=bound) == expected
    assert renders == once

    results[1].content.output["lines"][1]["value"] = "two"
    results[-1].content.arguments["item"][0] = 8
    changed = _compile(branch, places, bound=bound)
    assert renders == [*once, (0, 1), (8, 1)]
    assert changed != expected
    assert changed == _compile(branch, places, bound=bound, cached=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("places", [False, True])
async def test_a_changed_bound_retained_count_and_recovery_position_use_current_bytes(places):
    from lionagi.protocols.messages._result_projection import _ProjectionError

    branch, results = await _history()
    target = results[-1]
    target.content.output = "0123456789" * 600
    unbounded = _compile(branch, places)
    previous = None
    for bound, kept in [(1024, None), (2048, None), (2048, [350]), (1024, [282])]:
        if kept is not None:
            target.metadata["context_clip_kept"] = kept
        warm = _compile(branch, places, bound=bound)
        assert warm == _compile(branch, places, bound=bound, cached=False)
        assert warm != previous and warm != unbounded
        previous = warm
    old_index = len(branch.msgs.progression) - 1
    branch.msgs.messages.progression.order.remove(results[0].id)
    changed_position = _compile(branch, places, bound=1024)
    assert f"index={old_index - 1}".encode() in changed_position
    assert changed_position == _compile(branch, places, bound=1024, cached=False)
    target.metadata["context_clip_kept"] = [-1]
    with pytest.raises(_ProjectionError, match="nonnegative"):
        _compile(branch, places, bound=1024)


@pytest.mark.asyncio
async def test_a_proxy_never_retains_another_original_or_uses_a_previous_authority():
    from lionagi.protocols.messages._result_projection import (
        _projection_authority,
        _ProjectionError,
        _ProjectionSession,
    )

    candidate, results = await _history()
    proxy = results[-1]
    source = ActionResponse(content={"function": "reader", "output": "one " * 2000})
    other = ActionResponse(id=source.id, content={"function": "reader", "output": "two " * 2000})
    proxy.metadata["clipped_from"] = str(source.id)
    branches = [_branch(), _branch()]
    for branch, original in zip(branches, (source, other)):
        # The real authorities must also resolve the candidate's other results.
        for result in results[:-1]:
            await branch.msgs._a_add_built_response(result)
        await branch.msgs._a_add_built_response(original)
    for branch, value in zip(branches, (b"one one", b"two two")):
        with _projection_authority(candidate, _ProjectionSession(branch, 1024)):
            for places in (False, True):
                warm = _compile(candidate, places, bound=1024)
                assert value in warm
                assert warm == _compile(candidate, places, bound=1024, cached=False)
                assert "tool_result_item" not in proxy._render_cache
    with pytest.raises(_ProjectionError, match="authoritative original index"):
        _compile(candidate, False, bound=1024)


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
        for places in (True, False):
            warm = _compile(branch, places, ins=current)
            assert warm == _compile(branch, places, ins=current, cached=False)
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
            for places in (False, True):
                warm = _compile(branch, places, ins=ins)
                assert warm == _compile(branch, places, ins=ins, cached=False)
                assert b"ends in real newlines" in warm


@pytest.mark.asyncio
async def test_equal_ids_in_independent_branches_keep_separate_result_bytes():
    import copy
    import pickle

    branch, results = await _history()
    assert b"reading item" in _compile(branch, True)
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
        for places in (False, True):
            assert b"independent-account-result" in _compile(other, places)
            assert b"independent-account-result" not in _compile(branch, places)
            assert _compile(other, places) == _compile(other, places, cached=False)


@pytest.mark.asyncio
async def test_replacing_a_cached_nested_payload_preserves_deepcopy():
    import copy

    from lionagi.protocols.messages.action_response import ActionResponseContent

    branch, results = await _history()
    _compile(branch, False)
    source = results[-1]
    source.content = ActionResponseContent(function="reader", output="replacement")
    clone = copy.deepcopy(source)
    assert not clone._render_cache and clone.output == "replacement"


@pytest.mark.asyncio
async def test_a_borrowed_projection_cannot_populate_an_ordinary_requests_cache():
    from lionagi.protocols.messages._result_projection import (
        _projection_authority,
        _ProjectionSession,
    )

    branch, results = await _history()
    target = results[-1]
    target.content.output = "one " * 2000
    authority = _ProjectionSession(branch, 1024)
    assert "one one" in authority.project(target).output
    target.content.output = "two " * 2000
    with _projection_authority(branch, authority):
        borrowed = _compile(branch, True, bound=1024)
        assert borrowed == _compile(branch, True, bound=1024, cached=False)
        assert b"one one" in borrowed
    current = _compile(branch, True, bound=1024)
    assert b"two two" in current and b"one one" not in current
    assert current == _compile(branch, True, bound=1024, cached=False)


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
