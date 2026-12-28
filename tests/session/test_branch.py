import pytest
from pydantic import BaseModel

from lionagi import Branch
from lionagi.conversation._messages import _instruction_of
from lionagi.protocols.generic.progression import Progression
from lionagi.protocols.messages import ActionRequest
from lionagi.protocols.messages.base import MessageRole


def test_branch_init_system_message():
    branch = Branch(system="System online!")
    assert branch.system is not None
    assert "System online!" in branch.system.rendered
    assert len(branch.messages) == 1
    assert branch.messages[0].role == MessageRole.SYSTEM


@pytest.mark.asyncio
async def test_clone_maps_delivery_and_clipped_original_links_across_two_clones():
    from lionagi.protocols.messages import ActionResponse

    source = Branch(system="preserve this system at record index zero")
    request = source.msgs.add(
        ActionRequest(content={"function": "reader", "arguments": {"path": "a.py"}})
    )
    original = source.msgs.add(ActionResponse.answering(request, "original"))
    copy = ActionResponse(
        content={"function": "reader", "arguments": {"path": "a.py"}, "output": "clip"},
        metadata={"clipped_from": str(original.id)},
    )
    source.msgs.add(copy)
    source.metadata["current_progression"] = Progression(order=[source.system.id, copy.id])
    source.metadata["context_delivered"] = [str(request.id), str(original.id)]
    before = source.to_dict()
    previous = source
    for _ in range(2):
        cloned = previous.clone()
        assert len(cloned.msgs.progression) == len(source.msgs.progression) == 4
        system, cloned_request, cloned_original, cloned_copy = list(cloned.msgs.messages)
        assert cloned.system is system
        assert cloned_copy.metadata["clipped_from"] == str(cloned_original.id)
        assert cloned_copy.content.action_request_id is None
        assert cloned_request.content.action_response_id == str(cloned_original.id)
        assert cloned_original.content.action_request_id == str(cloned_request.id)
        assert cloned.metadata["context_delivered"] == [
            str(cloned_request.id),
            str(cloned_original.id),
        ]
        assert list(cloned.progression) == [system.id, cloned_copy.id]
        restored = Branch.from_dict(cloned.to_dict())
        assert restored.metadata["context_delivered"] == cloned.metadata["context_delivered"]
        assert restored.msgs.get(cloned_copy.id).metadata["clipped_from"] == str(cloned_original.id)
        previous = cloned
    assert source.to_dict() == before


@pytest.mark.parametrize("given", [list, lambda pile: pile], ids=["list", "pile"])
def test_a_branch_begins_with_the_messages_it_is_given(given):
    before = Branch(system="Be brief.")
    before.msgs.add(_instruction_of(instruction="one", sender="user", recipient=before.id))
    branch = Branch(messages=given(before.messages))
    assert [m.id for m in branch.messages] == [m.id for m in before.messages]
    assert branch.system is before.system
    branch.msgs.add(_instruction_of(instruction="two", sender="user", recipient=branch.id))
    assert (len(branch.messages), len(before.messages)) == (3, 2)


# branch.run() — lines 1370-1391


async def _drain(gen) -> list:
    out = []
    async for item in gen:
        out.append(item)
    return out


# branch.ReActStream() — lines 1235-1340


async def test_react_stream_yields_results_from_inner_generator(monkeypatch):
    """branch.ReActStream() iterates the inner ReActStream and re-yields results."""
    branch = Branch()
    sentinel = object()

    async def fake_react_stream(*args, **kwargs):
        yield sentinel

    monkeypatch.setattr("lionagi.operations.ReAct.ReAct.ReActStream", fake_react_stream)

    results = await _drain(branch.ReActStream({"instruction": "test"}))
    assert results == [sentinel]


async def test_react_stream_verbose_false_yields_raw_result(monkeypatch):
    """With verbose=False (default), results are yielded as-is (line 1340)."""
    branch = Branch()
    payload = {"analysis": "done"}

    async def fake_react_stream(*args, **kwargs):
        yield payload

    monkeypatch.setattr("lionagi.operations.ReAct.ReAct.ReActStream", fake_react_stream)

    results = await _drain(branch.ReActStream({"instruction": "q"}, verbose=False))
    assert results == [payload]


async def test_react_stream_verbose_true_yields_analysis(monkeypatch):
    """With verbose=True, result is (analysis, str_) tuple; analysis is yielded (lines 1332-1338)."""
    branch = Branch()
    analysis_obj = {"result": 42}

    async def fake_react_stream(*args, **kwargs):
        yield (analysis_obj, "some text output")

    monkeypatch.setattr("lionagi.operations.ReAct.ReAct.ReActStream", fake_react_stream)
    # as_readable needs to exist; stub it out
    monkeypatch.setattr("lionagi.libs.schema.as_readable.as_readable", lambda *a, **kw: None)
    results = await _drain(branch.ReActStream({"instruction": "q"}, verbose=True))
    assert results == [analysis_obj]


async def test_react_stream_with_interpret_builds_interpret_param(monkeypatch):
    """interpret=True causes intp_param to be constructed (lines 1251-1259)."""
    branch = Branch()
    captured_kwargs: list = []

    async def fake_react_stream(*args, **kwargs):
        captured_kwargs.append(kwargs)
        yield object()

    monkeypatch.setattr("lionagi.operations.ReAct.ReAct.ReActStream", fake_react_stream)

    await _drain(
        branch.ReActStream(
            {"instruction": "q"},
            interpret=True,
            interpret_domain="coding",
        )
    )

    assert captured_kwargs
    assert captured_kwargs[0].get("intp_param") is not None


async def test_react_stream_with_tools_builds_action_param(monkeypatch):
    """Providing tools causes action_param to be constructed (lines 1279-1289)."""
    branch = Branch()
    captured_kwargs: list = []

    async def fake_react_stream(*args, **kwargs):
        captured_kwargs.append(kwargs)
        yield object()

    monkeypatch.setattr("lionagi.operations.ReAct.ReAct.ReActStream", fake_react_stream)

    await _drain(branch.ReActStream({"instruction": "q"}, tools=True))

    assert captured_kwargs[0].get("action_param") is not None


async def test_react_stream_with_response_format_sets_resp_ctx(monkeypatch):
    """response_format is added to resp_ctx when set (lines 1303-1306)."""

    class Out(BaseModel):
        value: int

    branch = Branch()
    captured_kwargs: list = []

    async def fake_react_stream(*args, **kwargs):
        captured_kwargs.append(kwargs)
        yield object()

    monkeypatch.setattr("lionagi.operations.ReAct.ReAct.ReActStream", fake_react_stream)

    await _drain(
        branch.ReActStream(
            {"instruction": "q"},
            response_format=Out,
        )
    )

    resp_ctx = captured_kwargs[0].get("resp_ctx", {})
    assert resp_ctx.get("response_format") is Out


async def test_react_stream_instruct_object_converted_to_dict(monkeypatch):
    """Instruct object is converted via to_dict() before use (lines 1246-1248)."""
    from lionagi.operations.fields import Instruct

    branch = Branch()
    captured_instruction: list = []

    async def fake_react_stream(*args, **kwargs):
        captured_instruction.append(kwargs.get("instruction"))
        yield object()

    monkeypatch.setattr("lionagi.operations.ReAct.ReAct.ReActStream", fake_react_stream)

    instruct_obj = Instruct(instruction="from_object", guidance="g")
    await _drain(branch.ReActStream(instruct_obj))

    assert captured_instruction[0] == "from_object"


def test_branch_clone_rejects_invalid_sender_and_rewrites_valid_sender():
    import uuid

    branch = Branch(system="hello", user="tester")
    branch.msgs.add(
        _instruction_of(
            instruction="test instruction", sender=branch.user or "user", recipient=branch.id
        )
    )

    with pytest.raises(ValueError, match="is not a valid sender"):
        branch.clone(sender="not-a-uuid")

    valid_sender_id = str(uuid.uuid4())
    clone = branch.clone(sender=valid_sender_id)
    assert clone is not branch
    for msg in clone.msgs.messages:
        assert str(msg.sender) == valid_sender_id


def test_branch_round_trips_without_duplicate_system_message():
    from lionagi.protocols.messages import System

    original = Branch(system="You are a helpful assistant.", user="tester")
    original.msgs.add(
        _instruction_of(instruction="hello", sender=original.user or "user", recipient=original.id)
    )

    original_msg_count = len(original.msgs.messages)
    original_system_count = sum(1 for m in original.msgs.messages if isinstance(m, System))

    data = original.to_dict()
    restored = Branch.from_dict(data)

    restored_system_count = sum(1 for m in restored.msgs.messages if isinstance(m, System))

    assert len(restored.msgs.messages) == original_msg_count
    assert restored_system_count == original_system_count
