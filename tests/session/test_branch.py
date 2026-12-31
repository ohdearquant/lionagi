import pytest

from lionagi import Branch
from lionagi.conversation._messages import _instruction_of
from lionagi.protocols.messages import ActionRequest
from lionagi.protocols.messages.base import MessageRole


def test_branch_init_system_message():
    branch = Branch(system="System online!")
    assert branch.system is not None
    assert "System online!" in branch.system.rendered
    assert len(branch.messages) == 1
    assert branch.messages[0].role == MessageRole.SYSTEM


@pytest.mark.asyncio
async def test_a_clone_of_a_clone_maps_its_view_and_the_links_of_its_calls():
    from lionagi.protocols.messages import ActionResponse

    source = Branch(system="preserve this system at record index zero")
    request = source.msgs.add(
        ActionRequest(content={"function": "reader", "arguments": {"path": "a.py"}})
    )
    original = source.msgs.add(ActionResponse.answering(request, "original"))
    copy = ActionResponse(
        content={"function": "reader", "arguments": {"path": "a.py"}, "output": "clip"}
    )
    source.msgs.add(copy)
    source.metadata["current_progression"] = [source.system.id, copy.id]
    before = source.to_dict()
    previous = source
    for _ in range(2):
        cloned = previous.clone()
        assert len(cloned.msgs.progression) == len(source.msgs.progression) == 4
        system, cloned_request, cloned_original, cloned_copy = list(cloned.msgs.messages)
        assert cloned.system is system
        assert cloned_copy.content.action_request_id is None
        assert cloned_request.content.action_response_id == str(cloned_original.id)
        assert cloned_original.content.action_request_id == str(cloned_request.id)
        assert list(cloned.progression) == [system.id, cloned_copy.id]
        restored = Branch.from_dict(cloned.to_dict())
        assert list(restored.progression) == list(cloned.progression)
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
