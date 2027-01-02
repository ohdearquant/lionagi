"""A Branch that begins with what another holds: its messages, a clone of it, or what was saved of it."""

import uuid

import pytest

from lionagi import Branch
from lionagi.conversation._messages import _instruction_of
from lionagi.conversation.message import ActionRequest, ActionResponse


def _said(branch, text):
    return branch.msgs.add(_instruction_of(instruction=text, sender="user", recipient=branch.id))


@pytest.mark.parametrize("given", [list, lambda messages: messages], ids=["list", "view"])
def test_a_branch_begins_with_the_messages_it_is_given(given):
    before = Branch(system="Be brief.")
    _said(before, "one")
    branch = Branch(messages=given(before.messages))
    assert [m.id for m in branch.messages] == [m.id for m in before.messages]
    assert branch.system is before.system
    _said(branch, "two")
    assert (len(branch.messages), len(before.messages)) == (3, 2)


def test_a_saved_branch_has_its_system_message_once():
    branch = Branch(system="Be brief.", user="ann")
    _said(branch, "one")
    restored = Branch.from_dict(branch.to_dict())
    assert [m.rendered for m in restored.messages] == [m.rendered for m in branch.messages]
    assert [m.role for m in restored.messages] == ["system", "user"]
    assert restored.system.id == branch.system.id


def test_a_clone_of_a_clone_maps_its_view_and_the_links_of_its_calls():
    source = Branch(system="Be brief.")
    call = {"function": "reader", "arguments": {"path": "a.py"}}
    request = source.msgs.add(ActionRequest(content=call))
    source.msgs.add(ActionResponse.answering(request, "original"))
    unlinked = source.msgs.add(ActionResponse(content={**call, "output": "clip"}))
    source.metadata["current_progression"] = [source.system.id, unlinked.id]
    before = source.to_dict()
    previous = source
    for _ in range(2):
        cloned = previous.clone()
        system, asked, answered, clip = cloned.msgs.messages
        assert cloned.system is system
        assert asked.content.action_response_id == str(answered.id)
        assert answered.content.action_request_id == str(asked.id)
        assert clip.content.action_request_id is None
        assert list(cloned.progression) == [system.id, clip.id]
        restored = Branch.from_dict(cloned.to_dict())
        assert list(restored.progression) == list(cloned.progression)
        previous = cloned
    assert source.to_dict() == before


def test_the_messages_of_a_clone_are_from_the_sender_named_which_has_to_be_an_id():
    branch = Branch(system="Be brief.")
    _said(branch, "one")
    with pytest.raises(ValueError, match="is not a valid sender"):
        branch.clone(sender="nobody")
    sender = str(uuid.uuid4())
    assert [str(m.sender) for m in branch.clone(sender=sender).messages] == [sender, sender]
